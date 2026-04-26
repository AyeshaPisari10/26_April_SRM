"""
LangGraph orchestrator — routes user questions through a graph of specialized nodes.

Chat graph:
  START → classify → (branch)
    ├─ "structured"  → run_structured_query → synthesize → END
    ├─ "methodology" → methodology_qa       → END
    └─ "general"     → general_llm_answer   → END

Standalone synthesizer (called by REST endpoints):
  synthesize_alternate_narrative  — per-supplier recommendations + business impact
  synthesize_risk_narrative       — pillar-level portfolio narrative
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph

from analytics import azure_llm, metrics_api, rag_store, srm_store
from analytics.alternate_engine import heuristic_alternate_confidence_0_100
from analytics.nl_analytics import (
    _ambiguous_query_summary,
    apply_supplier_trend_date_params,
    extract_trend_anchor_date,
    merge_context_params,
    route_llm,
    route_rules,
    _format_summary,
)

logger = logging.getLogger(__name__)

# Bump when methodology JSON shape changes so long-lived processes rebuild the blob.
_METH_BLOB_GEN = 5
_meth_cache: str | None = None
_meth_cache_gen: int = -1


def _load_methodology_blob(srm_root: Path) -> str:
    global _meth_cache, _meth_cache_gen
    if _meth_cache is not None and _meth_cache_gen == _METH_BLOB_GEN:
        return _meth_cache
    cfg = srm_root / "analytics" / "config" / "po_analytics_rules.json"
    proxy = srm_root / "analytics" / "config" / "financial_proxy_map.json"
    import json as _json
    parts: dict = {}
    if cfg.exists():
        with open(cfg) as f:
            parts["rules"] = _json.load(f)
    if proxy.exists():
        with open(proxy) as f:
            parts["financial_proxy"] = _json.load(f)
    parts["chat_assistant_scope"] = {
        "dashboard_purpose": (
            "Supply-chain risk dashboard: refresh merged supplier overview, four pillars (operational/performance, "
            "financial, geopolitical live, dependency from PO), overall composite, AUTO alerts from rules, "
            "snapshots/trends, alternates per focal supplier, exports, and AI-assisted narratives where configured."
        ),
        "structured_queries": (
            "Open CRITICAL alert counts; portfolio summary; critical supplier lists by pillar; "
            "pillar level counts (how many LOW/MEDIUM/HIGH/CRITICAL per pillar); spend at risk; alternates; "
            "exports; snapshot trends when data exists."
        ),
        "methodology": (
            "Pillar calculations, formulas, expressions, weights, risk-level bands, and sub-KPI names: "
            "answered from the same JSON as the dashboard (rules.performance_score, rules.dependency_risk, "
            "rules.overall_risk, financial_proxy, geopolitical_risk, supplier_subscore_catalog)."
        ),
    }
    if isinstance(parts.get("rules"), dict):
        rules = parts["rules"]
        dr = rules.get("dependency_risk")
        if isinstance(dr, dict):
            parts["dependency_risk"] = {
                "summary": dr.get("description", ""),
                "weights_risk_levels_and_scales": dr,
                "composite": (
                    "dependency_risk_score = weighted sum of sub-scores (spend_concentration_risk, "
                    "material_single_source_risk, geographic_concentration_risk, spend_volatility_risk, "
                    "lead_time_risk) using weights in JSON; dependency_risk_level from risk_levels bands. "
                    "Sub-score formulas align with analytics/dependency_risk.py (PO + supplier_master inputs)."
                ),
            }
        ovr = rules.get("overall_risk")
        if isinstance(ovr, dict):
            parts["overall_risk_composite"] = {
                "summary": ovr.get("description", ""),
                "pillar_weights_and_levels": ovr,
            }
    try:
        from analytics import geopolitical_risk as _geo

        parts["geopolitical_risk"] = {
            "summary": (
                "100% live, per supplier country: Open-Meteo (7d weather), USGS earthquakes (30d), "
                "GDACS disaster alerts, Google News RSS (war/conflict/sanctions keyword scan). "
                "Each source yields a 0–100 sub-score; pillar score = weighted sum; pillar level from bands."
            ),
            "sub_kpis": {
                "news_sentiment_risk": "Headline/body keyword hits for war, conflict, sanctions, unrest. "
                "When RSS returns ~0, news_sentiment_risk is floored using the same structural country prior as the pillar blend "
                "(scaled caps) so sub-KPI bars are not flatlines; real keyword hits are left unchanged.",
                "disaster_alert_risk": "Active GDACS events intersecting supplier country footprint. "
                "When GDACS is ~0, disaster_alert_risk is floored from the structural prior the same way.",
                "earthquake_risk": "USGS seismicity near country bounding box.",
                "weather_severity_risk": "Forecast-based severe-weather disruption signal.",
            },
            "weights": dict(_geo.GEO_WEIGHTS),
            "level_bands_0_100": dict(_geo.GEO_RISK_LEVELS),
        }
    except Exception:
        parts["geopolitical_risk"] = {"error": "geopolitical_risk module unavailable"}

    ar_path = srm_root / "analytics" / "config" / "alternate_rank_weights.json"
    if ar_path.exists():
        with open(ar_path) as f:
            parts["alternate_rank_weights"] = _json.load(f)

    parts["risk_framework"] = {
        "pillars": {
            "operational": "Performance / operational pillar from PO and master data (delivery, quality, fill, rejection, etc.).",
            "financial": "Financial pillar from market/proxy signals and fin sub-KPIs (debt, liquidity, profitability, volatility, market trend, news) per financial_proxy_map and engine.",
            "geopolitical": "Live geo composite described under geopolitical_risk.",
            "dependency": "Spend concentration, single-source materials, geography, volatility, lead-time style dependency signals.",
            "overall": "Portfolio-facing composite of pillar scores per engine configuration (see overview row overall_* fields).",
        },
        "alerts": (
            "Critical Alerts KPI and structured chat use suppliers at **overall CRITICAL** on the composite model "
            "(one rail row per supplier; rule-based SQLite alert when present, else placeholder)."
        ),
    }
    parts["alternate_sourcing_pipeline"] = {
        "discovery_and_limits": (
            "Overlap candidates are gathered from a wide BOM-ranked pool (env SRM_ALT_DISCOVERY_POOL, default 250, hard cap 500). "
            "The API returns at most the client `limit` (dashboard alternates panel requests up to 200). "
            "SRM_ALT_MIN_COUNT (default 2) is only a floor: when overlap plus the normal overall-risk cap would return fewer rows, "
            "the engine adds relaxed portfolio supplements until that minimum — it is not a maximum."
        ),
        "batch_rank_score": (
            "0–1 score from alternate_rank_weights: blends inverted overall risk, shared material coverage vs peers, "
            "country diversification vs focal, inverted dependency and operational risk (see notes in JSON)."
        ),
        "pipeline_final_score": (
            "For top alternates (live cap): batch_weight * batch_rank_score + live_weight * (100 − live_overall_risk)/100. "
            "Remaining rows use batch rank only. Higher = stronger alternate candidate for ranking."
        ),
        "confidence_0_100": (
            "Heuristic 0–100 match quality for chat/UI: increases with pipeline score and shared material count, "
            "bonus when alternate overall risk is lower than focal; not a statistical confidence interval."
        ),
    }
    try:
        from analytics.metrics_api import SUBSCORE_KEYS as _subkeys

        parts["supplier_subscore_catalog"] = {g: sorted(keys) for g, keys in _subkeys.items()}
    except Exception:
        parts["supplier_subscore_catalog"] = {}

    _meth_cache = _json.dumps(parts, default=str, separators=(",", ":"))[:120000]
    _meth_cache_gen = _METH_BLOB_GEN
    return _meth_cache


class ChatState(TypedDict, total=False):
    message: str
    srm_root: str
    use_llm_fallback: bool
    route: str
    query: str | None
    params: dict[str, Any]
    source: str
    result: dict[str, Any] | None
    summary_text: str
    error: str | None
    get_overview: Callable[[], dict[str, Any]] | None


def classify_node(state: ChatState) -> ChatState:
    """Classify the user message into structured / methodology / general."""
    text = (state.get("message") or "").strip()
    if not text:
        return {**state, "route": "error", "error": "message is required"}

    use_llm = state.get("use_llm_fallback", True)
    lower = text.lower()

    q_rule, params_rule = route_rules(text)
    q_llm, params_llm = None, {}
    
    if use_llm:
        q_llm, params_llm = route_llm(text)

    if q_rule == "ambiguous_query":
        logger.info("Routing decision: ambiguous_query (rules clarification)")
        return {
            **state,
            "route": "clarify",
            "summary_text": _ambiguous_query_summary(params_rule),
            "source": "rules",
        }

    if q_rule:
        logger.info(f"Routing decision: {q_rule}, source: rules")
        p = merge_context_params(q_rule, params_rule, text)
        return {**state, "route": "structured", "query": q_rule, "params": p, "source": "rules"}
    if q_llm:
        logger.info(f"Routing decision: {q_llm}, source: llm")
        p = merge_context_params(q_llm, params_llm, text)
        return {**state, "route": "structured", "query": q_llm, "params": p, "source": "llm"}

    logger.warning("No structured route matched for: %s", text[:400])

    import re as _re
    meth_patterns = (
        r"how is .* (calculated|computed|scored|built|derived)",
        r"how does .* (work|calculate|compute)",
        r"how are .* (calculated|computed|scored)",
        r"how (is|are) (the )?(financial|operational|dependency|geopolitical|performance|overall) risk",
        r"what (factors|metrics|inputs|signals|drivers) .* (feed|drive|determine)",
        r"methodology",
        r"formula",
        r"explain .* (how|methodology|calculation|scoring)",
        r"(explain|describe) (the )?(financial|operational|dependency|geo|geopolitical|performance|overall) (pillar|risk|score)",
        r"what weights",
        r"what .* bands",
        r"what score ranges",
        r"describe .* (lifecycle|process|algorithm)",
        r"where .* (config|codebase|defined)",
        r"(what is|what does|describe) (this |the )?(supply.?chain )?(risk )?(dashboard|app|ui|tool|assistant)",
        r"what (can|should) (i|you) (ask|do) (here|in the chat)",
        r"geo-?political.*(calculated|computed|score|built|derived)",
        r"(what is|what's|explain).*pipeline\s*score",
        r"confidence\s*(score|\(0)",
        r"(meaning|definition|definitions).*(kpi|sub-?kpi|subkpi|metric)",
        r"(which|what) (risk )?pillars?",
        r"(risk )?level(s)?\s+(bands?|thresholds?)",
        r"dependency.*risk.*(calculated|caluculated|computed|built|derived)",
        r"what(\s+is)?\s+the\s+dashboard",
        r"what(\s+does)?\s+this\s+dashboard",
        r"what(\s+is)?\s+this\s+dashboard",
        r"dashboard\s+(work|works|do|does|for)\b",
        r"how\s+.*dashboard",
        r"(risk )?pillars?.*(calculat|formula|weight|equation|expression)",
        r"(formula|equations?|expression).*(risk|pillar|kpi|score|financial|operational|dependency|geo)",
        r"(how|what).*(weight|formula|expression).*(pillar|financial|operational|dependency|geo|overall)",
        r"(composite|weighted).*(score|risk|pillar)",
    )
    is_methodology = any(_re.search(pat, lower) for pat in meth_patterns)

    if is_methodology:
        logger.info("Routing decision: methodology (regex)")
        return {**state, "route": "methodology", "source": "methodology"}

    # With LLM fallback off, only keyword rules + methodology (above) are allowed — no free-form general chat.
    if not use_llm:
        logger.info("Routing decision: none (use_llm_fallback off)")
        return {**state, "route": "error", "error": "no_matching_query", "source": "none"}

    logger.info("Routing decision: general_llm")
    return {**state, "route": "general", "source": "llm_general"}


def structured_query_node(state: ChatState) -> ChatState:
    """Run an allow-listed metrics query."""
    q = state.get("query")
    params = state.get("params") or {}
    srm_root = Path(state.get("srm_root") or ".")
    get_overview = state.get("get_overview")

    if not q:
        return {**state, "error": "No query resolved"}

    try:
        msg = str(state.get("message") or "")
        if q == "supplier_risk_trend":
            params = apply_supplier_trend_date_params(q, dict(params), msg)
        else:
            d = extract_trend_anchor_date(msg)
            if d and q in ("snapshot_portfolio_trend", "supplier_snapshot_series", "supplier_trend_movers"):
                params = dict(params)
                params["on_date"] = d
        result = metrics_api.run_query(
            q, params, srm_root=srm_root, get_overview=get_overview or (lambda: {}),
        )
        if isinstance(result, dict) and result.get("note") == "no data" and not result.get("error"):
            return {**state, "result": result, "summary_text": "No data available for this query."}
        if isinstance(result, dict) and result.get("error"):
            logger.info(
                "Structured query soft error (%s) for %s — falling back to general LLM",
                result.get("error"),
                q,
            )
            return general_llm_node(state)
        summary = _format_summary(q, result, str(state.get("message") or ""))
        if q == "alternate_count_for_critical":
            nar = azure_llm.assistant_alternate_critical_narrative(
                user_message=str(state.get("message") or ""),
                critical_count=int(result.get("critical_supplier_count") or 0),
                supplier_ids=[str(x) for x in (result.get("supplier_ids") or [])],
            )
            if nar:
                summary = f"{nar}\n\n{summary}"
        return {**state, "result": result, "summary_text": summary}
    except Exception as e:
        logger.exception("Structured query failed: %s. Falling back to general LLM.", q)
        return general_llm_node(state)


def methodology_node(state: ChatState) -> ChatState:
    """Answer methodology questions using the LLM + optional RAG chunks."""
    text = state.get("message") or ""
    if not azure_llm.llm_configured():
        return {**state, "error": "Azure OpenAI not configured for methodology Q&A"}
    try:
        srm_root = Path(state.get("srm_root") or ".")
        meth_blob = _load_methodology_blob(srm_root)
        rag_meth: str | None = None
        if azure_llm.embeddings_configured() and rag_store.rag_chunk_count(srm_root) > 0:
            try:
                qemb = azure_llm.embed_texts([text[:1200]], batch_size=1)[0]
                hits = rag_store.rag_search(
                    srm_root,
                    qemb,
                    top_k=8,
                    sources=["methodology", "knowledge"],
                    min_cosine_similarity=0.18,
                )
                parts = [((h.get("body") or "")[:4500]) for h in hits[:8] if h.get("body")]
                rag_meth = "\n\n---\n\n".join(parts) if parts else None
            except Exception:
                logger.exception("methodology RAG retrieve failed")
                rag_meth = None
        answer_data = azure_llm.methodology_qa_agent(
            text,
            meth_blob,
            rag_methodology_chunks=rag_meth,
        )
        return {**state, "summary_text": answer_data.get("answer", "No answer.")}
    except Exception as e:
        logger.exception("Methodology QA failed")
        return {**state, "error": str(e)}


def general_llm_node(state: ChatState) -> ChatState:
    """Answer free-form questions using portfolio context + LLM."""
    text = state.get("message") or ""
    get_overview = state.get("get_overview")
    srm_root = Path(state.get("srm_root") or ".")

    if not azure_llm.llm_configured():
        return {
            **state,
            "error": "Azure OpenAI not configured. Free-form answers require LLM.",
        }

    context = _build_portfolio_context(get_overview, srm_root)
    system = (
        "You are a supply-chain risk analytics assistant. Answer the user's question using ONLY the portfolio "
        "and alert context below. Be specific, cite supplier IDs and scores.\n"
        "If the answer is not clearly supported by the context, reply exactly: "
        "\"I cannot determine this from the available data.\" "
        "Do not guess, extrapolate, or infer patterns not explicitly present.\n"
        "Alert policy: the shipped workflow aligns alert counts with **overall CRITICAL** suppliers. Do not invent "
        "'any severity' totals or AUTO/MANUAL splits; if alert counts are unclear from context, say to use structured "
        "analytics for alert_statistics.\n\n"
        f"--- CONTEXT ---\n{context}\n--- END ---"
    )
    try:
        answer = azure_llm.chat_completion(system, text[:4000])
        return {**state, "summary_text": answer}
    except Exception as e:
        logger.exception("General LLM answer failed")
        return {**state, "error": f"LLM error: {e}"}


def _build_portfolio_context(
    get_overview: Callable[[], dict[str, Any]] | None,
    srm_root: Path | None,
) -> str:
    if not get_overview:
        return "(no overview data)"
    try:
        ov = get_overview()
    except Exception:
        return "(overview error)"
    rows = ov.get("suppliers") or []
    if not rows:
        return "(empty portfolio)"

    n = len(rows)
    levels: dict[str, int] = {"LOW": 0, "MEDIUM": 0, "HIGH": 0, "CRITICAL": 0}
    score_sum, score_n = 0.0, 0
    top: list[tuple[float, str, str]] = []
    critical_rows: list[tuple[str, str, float | None]] = []

    for r in rows:
        lv = str(r.get("overall_risk_level") or "").upper()
        if lv in levels:
            levels[lv] += 1
        s = r.get("overall_risk_score")
        if s is not None:
            try:
                fv = float(s)
                if not math.isnan(fv):
                    score_sum += fv
                    score_n += 1
                    top.append((fv, str(r.get("supplier_id", "")), str(r.get("supplier_name", ""))))
            except (TypeError, ValueError):
                pass
        if lv == "CRITICAL":
            sid = str(r.get("supplier_id", ""))
            try:
                osv = float(s) if s is not None else None
            except (TypeError, ValueError):
                osv = None
            critical_rows.append((sid, str(r.get("supplier_name", "")), osv))

    avg = round(score_sum / score_n, 2) if score_n else None
    top.sort(key=lambda x: -x[0])
    critical_rows.sort(key=lambda x: -(x[2] or 0))

    lines = [
        f"Portfolio: {n} suppliers. Avg overall risk: {avg}. Level counts: {levels}.",
        "Highest overall risk (top 15):",
    ]
    for sc, sid, nm in top[:15]:
        lines.append(f"  {sid} ({nm}): overall={sc}")

    if critical_rows:
        lines.append(f"CRITICAL overall level ({len(critical_rows)} suppliers):")
        for sid, nm, sc in critical_rows[:40]:
            lines.append(f"  {sid} ({nm}): overall={sc}")

    pillar_keys = {
        "operational": "performance_risk_score",
        "financial": "financial_risk_score",
        "geopolitical": "geopolitical_risk_score",
        "dependency": "dependency_risk_score",
    }
    for label, k in pillar_keys.items():
        vals = []
        for r in rows:
            v = r.get(k)
            if v is not None:
                try:
                    fv = float(v)
                    if not math.isnan(fv):
                        vals.append(fv)
                except (TypeError, ValueError):
                    pass
        if vals:
            lines.append(f"{label} pillar avg: {round(sum(vals)/len(vals), 2)}")

    if srm_root:
        try:
            alerts = srm_store.list_alerts(
                srm_root,
                status="open",
                limit=200,
                severities=["critical"],
                exclude_alert_types=["MANUAL"],
            )
            lines.append(
                "Open CRITICAL rule-based alerts sample (supplier_id, not exhaustive): "
                + ", ".join(str(a.get("supplier_id") or "") for a in alerts if a.get("supplier_id"))[:3500]
            )
        except Exception:
            logger.debug("chat: list_alerts failed", exc_info=True)

    return "\n".join(lines)


def route_after_classify(state: ChatState) -> str:
    r = state.get("route", "general")
    if r == "error":
        return END
    if r == "clarify":
        return "clarify"
    return r


def clarify_node(state: ChatState) -> ChatState:
    """Passthrough: classify_node already set summary_text for clarification turns."""
    return state


def build_chat_graph() -> StateGraph:
    """Construct the LangGraph chat orchestrator."""
    g = StateGraph(ChatState)

    g.add_node("classify", classify_node)
    g.add_node("clarify", clarify_node)
    g.add_node("structured", structured_query_node)
    g.add_node("methodology", methodology_node)
    g.add_node("general", general_llm_node)

    g.set_entry_point("classify")

    g.add_conditional_edges(
        "classify",
        route_after_classify,
        {
            "structured": "structured",
            "clarify": "clarify",
            "methodology": "methodology",
            "general": "general",
            END: END,
        },
    )
    g.add_edge("clarify", END)
    g.add_edge("structured", END)
    g.add_edge("methodology", END)
    g.add_edge("general", END)

    return g


_compiled_graph = None


def get_chat_graph():
    global _compiled_graph
    if _compiled_graph is None:
        _compiled_graph = build_chat_graph().compile()
    return _compiled_graph


def run_chat(
    message: str,
    *,
    srm_root: Path,
    get_overview: Callable[[], dict[str, Any]],
    use_llm_fallback: bool = True,
) -> dict[str, Any]:
    """Run the LangGraph chat orchestrator and return the result dict."""
    graph = get_chat_graph()
    ov_cache: dict[str, Any] | None = None

    def get_overview_cached() -> dict[str, Any]:
        nonlocal ov_cache
        if ov_cache is None:
            ov_cache = get_overview()
        return ov_cache

    initial: ChatState = {
        "message": message,
        "srm_root": str(srm_root),
        "use_llm_fallback": use_llm_fallback,
        "get_overview": get_overview_cached,
    }
    result = graph.invoke(initial)
    out: dict[str, Any] = {}
    if result.get("error"):
        out["error"] = result["error"]
    if result.get("query"):
        out["query"] = result["query"]
        out["params"] = result.get("params", {})
    if result.get("result"):
        out["result"] = result["result"]
    if result.get("summary_text"):
        out["summary_text"] = result["summary_text"]
    out["source"] = result.get("source", "unknown")
    out["orchestrator"] = "langgraph"
    return out


# ---------------------------------------------------------------------------
# Response Synthesizer — reusable LLM agent for structured narratives
# ---------------------------------------------------------------------------

_SYNTH_SYSTEM_ALTERNATES = """\
You are a senior business strategist and Chief Procurement Advisor (Fortune-500 CPO office). Write like
an executive briefing: clear, specific, and grounded in the data — not generic platitudes.

Given a focal supplier and its ranked alternates (batch + live risk where provided), produce ONLY this JSON shape:

{
  "alternates": {
    "<supplier_id>": {
      "recommendation": "<string: 3–6 sentences. Explain WHY this alternate is a strong (or conditional) fit vs the focal: shared materials, risk scores (overall / financial / geo when present), rank, and country context. Say what trade-offs or caveats remain.>",
      "business_impact": "<string: 3–6 sentences. Cover service continuity, exposure shift if volume moves, how the risk delta vs focal affects planning, and what decisions this unlocks for procurement leadership. Use numbers from the payload when available.>",
      "production_impact": "<string: 4–8 sentences. Be concrete about operations if this source is selected: qualification and PPAP-style ramp, BOM / routing overlap from shared materials, lead-time and lot-size effects, dual-sourcing vs cutover, change-management on the shop floor, and what stays stable vs what must be revalidated. No investment advice; operational focus only.>",
      "suggested_actions": ["<3–5 items; each 1–2 sentences with owner-type (e.g. procurement, quality, planning) and a time horizon>"],
      "confidence_0_100": <integer 0-100 based on rank score, shared materials, live vs batch agreement>,
      "confidence_rationale": "<2–3 sentences: why this confidence level, what would raise or lower it>"
    }
  }
}

Rules:
- CRITICAL: The at-risk supplier is only focal_supplier_id in the payload. Each object in alternates[] is a candidate backup — never label a candidate as "the focal supplier" or swap candidate vs focal roles in prose.
- When alternate_discovery_tier or similar_material_code_count is present on a candidate, state if fit is by material class or geography (not necessarily identical SKUs) before recommending action.
- Use ONLY facts from the provided JSON. Never invent supplier IDs, scores, or countries.
- If focal_alerts is non-empty, you may reference severity/titles briefly inside per-alternate rationale where relevant — do not invent alert bodies.
- Quantify risk deltas when scores are present (e.g. "~12–13 points lower overall risk").
- confidence_0_100: higher when more shared materials, lower alternate overall risk vs focal, and live/batch scores align.
- Do not include an "overview" field; per-alternate detail carries the narrative.
"""

_SYNTH_SYSTEM_RISK = """\
You are a supply-chain risk analytics narrator for a CPO dashboard.
Given portfolio statistics for a risk pillar, produce a JSON response:

{
  "executive_summary": "<2-3 sentence summary of the pillar risk posture>",
  "key_findings": ["<finding 1>", "<finding 2>", "<finding 3>"],
  "recommendations": ["<recommendation 1>", "<recommendation 2>", "<recommendation 3>"],
  "risk_outlook": "<1 sentence forward-looking assessment>"
}

Rules:
- Ground every claim in the numbers provided.
- Be specific: cite supplier counts, score averages, level distributions.
- Recommendations should be actionable for procurement teams.
"""


def _payload_alternate_row(a: dict[str, Any]) -> dict[str, Any]:
    sid = str(a.get("supplier_id") or "")
    lr = a.get("live_risk") if isinstance(a.get("live_risk"), dict) else {}
    fin_n = lr.get("financial") if isinstance(lr.get("financial"), dict) else {}
    geo_n = lr.get("geopolitical") if isinstance(lr.get("geopolitical"), dict) else {}
    return {
        "supplier_id": sid,
        "supplier_name": a.get("supplier_name", ""),
        "pipeline_final_score": a.get("pipeline_final_score"),
        "rank_score": a.get("rank_score"),
        "shared_materials": a.get("shared_material_count"),
        "similar_material_code_count": a.get("similar_material_code_count"),
        "alternate_discovery_tier": a.get("alternate_discovery_tier"),
        "batch_overall_risk": a.get("batch_overall_risk_score"),
        "batch_financial_risk": a.get("financial_risk_score"),
        "batch_geopolitical_risk": a.get("geopolitical_risk_score"),
        "live_overall_risk": lr.get("overall_risk_score"),
        "live_financial_risk": fin_n.get("financial_risk_score"),
        "live_geopolitical_risk": geo_n.get("geopolitical_risk_score"),
        "country": a.get("country", ""),
    }


def _merge_llm_narrative(
    heuristic: dict[str, Any],
    v: dict[str, Any],
    alt_row: dict[str, Any],
    focal_score: Any,
) -> dict[str, Any]:
    """Prefer non-empty LLM strings/lists; keep heuristic for missing LLM fields."""
    out = dict(heuristic)
    rec = str(v.get("recommendation") or "").strip()
    if len(rec) >= 24:
        out["recommendation"] = rec[:2200]
    biz = str(v.get("business_impact") or "").strip()
    if len(biz) >= 24:
        out["business_impact"] = biz[:2200]
    prod = str(v.get("production_impact") or "").strip()
    if len(prod) >= 24:
        out["production_impact"] = prod[:2800]
    sa_raw = v.get("suggested_actions") or []
    if isinstance(sa_raw, list):
        sa = [str(x).strip() for x in sa_raw if str(x).strip()][:5]
        if len(sa) >= 2:
            out["suggested_actions"] = [s[:400] for s in sa]
    cr = str(v.get("confidence_rationale") or "").strip()
    if len(cr) >= 12:
        out["confidence_rationale"] = cr[:500]
    conf_llm = v.get("confidence_0_100")
    try:
        if conf_llm is not None:
            conf_i = int(conf_llm)
        else:
            conf_i = int(out["confidence_0_100"])
    except (TypeError, ValueError):
        conf_i = heuristic_alternate_confidence_0_100(focal_score, alt_row)
    out["confidence_0_100"] = max(0, min(100, conf_i))
    return out


def _alternate_narrative_entry_heuristic(
    focal_id: str,
    focal_data: dict[str, Any],
    a: dict[str, Any],
    focal_alerts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """One alternate: all four narrative blocks (used as baseline and when LLM is off)."""
    sid = str(a.get("supplier_id") or "")
    shared = int(a.get("shared_material_count") or 0)
    tier = str(a.get("alternate_discovery_tier") or "").strip()
    sim_n = a.get("similar_material_code_count")
    focal_score = focal_data.get("overall_risk_score")
    alt_score = (a.get("live_risk") or {}).get("overall_risk_score") if isinstance(a.get("live_risk"), dict) else None
    if alt_score is None:
        alt_score = a.get("batch_overall_risk_score")

    d_val: float | None = None
    if focal_score is not None and alt_score is not None:
        d_val = float(focal_score) - float(alt_score)
    delta_text = ""
    if d_val is not None:
        delta_text = (
            f"Versus focal {focal_id}, this alternate {'lowers' if d_val > 0 else 'raises'} overall risk by "
            f"about {abs(d_val):.1f} points"
        )
        if d_val > 0:
            delta_text += " — a meaningful shift for portfolio resilience if the relationship is qualified."

    fit_line = ""
    if tier == "similar_material_class":
        fit_line = (
            f"Suggested as a same–material-class candidate (related codes in data: {sim_n if sim_n is not None else 'several'}) — "
            "not automatically the same SKU as the focal; validate specifications."
        )
    elif tier in ("same_country", "same_vendor_mco", "same_macro_region"):
        fit_line = (
            f"Surfaced by proximity ({tier.replace('_', ' ')}) with limited or no exact material-code overlap in this extract — "
            "treat as geographic or commercial discovery until technical fit is proven."
        )
    elif shared > 0:
        fit_line = f"Shares {shared} material code(s) with focal {focal_id} in the supplier–material bridge."
    else:
        fit_line = (
            "No exact shared material codes in the current dataset for this pair; still listed from pipeline rules — "
            "confirm BOM overlap before relying on the match."
        )

    actions: list[str] = []
    if tier == "similar_material_class":
        actions.append(
            "Engineering & quality: compare material datasheets and approved vendor lists for the same class; "
            "run equivalence studies where grades differ (30–60 days)."
        )
    if shared >= 2:
        actions.append(
            f"Procurement & quality: run a joint qualification plan on all {shared} shared materials within 45 days, "
            "including sample lots and dimensional/layout checks against current approved specs."
        )
    else:
        actions.append(
            "Procurement & engineering: confirm material-grade equivalence and document any process differences "
            "before committing volume; schedule a pilot lot with clear acceptance criteria within 30 days."
        )
    actions.append(
        "Supply chain & planning: align master data (lead times, MOQ, shelf life) and run a constrained plan "
        "simulation so MRP reflects realistic ramp and safety stock during dual sourcing."
    )
    actions.append(
        "Commercial: negotiate a framework that preserves flexibility (volume bands, exit clauses) while the "
        "alternate proves repeatability over two to three replenishment cycles."
    )
    if focal_alerts:
        actions.append(
            "Risk & leadership: align with open focal alerts (severity/title in dashboard) before shifting volume; "
            "document decision rationale for audit."
        )

    if tier in ("same_country", "same_vendor_mco", "same_macro_region") and shared == 0:
        prod = (
            f"If {sid} is selected, assume a longer qualification path than a pure material twin: validate logistics lanes, "
            "import/regulatory fit, and whether tooling and quality systems can meet your routings. "
            "Use buffer stock on critical SKUs during parallel qualification; avoid hard cutover until PPAP-style evidence exists."
        )
    else:
        prod = (
            f"If {sid} is selected after qualification, production planning should expect a controlled ramp rather than "
            f"an immediate full cutover. Shared materials ({shared} code overlap where applicable) typically "
            "shorten technical risk because routings and incoming inspection can often mirror the incumbent, but "
            "tooling offsets, batch release discipline, and first-article approval still apply. "
            "Until qualification closes, assume buffer inventory or split releases on critical SKUs to avoid a single "
            "point of failure. After approval, dual-sourcing can smooth shock absorption; a hard switch increases "
            "execution risk unless capacity and quality cadence are proven in parallel."
        )

    conf = heuristic_alternate_confidence_0_100(focal_score, a)

    rec = (
        f"Why consider {sid} vs focal {focal_id}: {fit_line} "
        f"{delta_text or 'Risk comparison uses batch or live overall scores when available.'} "
        "Treat as a structured candidate for qualification — not an automatic substitute until evidence matches your gates."
    )
    biz = (
        f"Business impact: diversifying away from sole reliance on {focal_id} improves continuity and can strengthen "
        f"negotiating position if {sid} is qualified. {delta_text + ' ' if delta_text else ''}"
        "Trade-offs include qualification cost and time versus reduced concentration and option value on volume."
    )

    return {
        "recommendation": rec,
        "business_impact": biz,
        "production_impact": prod,
        "suggested_actions": actions[:5],
        "confidence_0_100": conf,
        "confidence_rationale": (
            "Baseline narrative from structured rules (shared materials, discovery tier, pipeline scores). "
            "When the alternates API runs successfully, Azure OpenAI can replace or refine this text per supplier. "
            f"{'Alerts on file for focal — review before action.' if focal_alerts else ''}"
        ).strip(),
    }


def synthesize_alternate_narrative(
    focal_id: str,
    focal_data: dict[str, Any],
    alternates: list[dict[str, Any]],
    focal_alerts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Full narratives for every alternate: heuristic baseline, then LLM merge in batches (when configured)."""
    cleaned: dict[str, dict[str, Any]] = {}
    for a in alternates:
        sid = str(a.get("supplier_id") or "").strip()
        if not sid:
            continue
        cleaned[sid] = _alternate_narrative_entry_heuristic(focal_id, focal_data, a, focal_alerts)

    if not azure_llm.llm_configured():
        return {"overview": "", "alternates": cleaned, "source": "deterministic"}

    focal_score = focal_data.get("overall_risk_score")
    chunk_size = 8
    source = "deterministic"
    for i in range(0, len(alternates), chunk_size):
        chunk = alternates[i : i + chunk_size]
        payload: dict[str, Any] = {
            "focal_supplier_id": focal_id,
            "focal_overall_risk": focal_data.get("overall_risk_score"),
            "focal_risk_level": focal_data.get("overall_risk_level"),
            "focal_country": focal_data.get("country"),
            "focal_financial_risk_score": focal_data.get("financial_risk_score"),
            "focal_geopolitical_risk_score": focal_data.get("geopolitical_risk_score"),
            "focal_alerts": focal_alerts or [],
            "alternates": [_payload_alternate_row(a) for a in chunk],
        }
        try:
            result = azure_llm._chat_json(
                [
                    {"role": "system", "content": _SYNTH_SYSTEM_ALTERNATES},
                    {"role": "user", "content": json.dumps(payload, default=str)[:12000]},
                ],
                temperature=0.3,
            )
            alt_narratives = result.get("alternates", {})
            if not isinstance(alt_narratives, dict):
                continue
            source = "llm_enriched"
            for k, v in alt_narratives.items():
                if not isinstance(v, dict):
                    continue
                sid_key = str(k).strip()
                if not sid_key or sid_key not in cleaned:
                    continue
                alt_row = next((x for x in alternates if str(x.get("supplier_id")) == sid_key), {})
                cleaned[sid_key] = _merge_llm_narrative(cleaned[sid_key], v, alt_row, focal_score)
        except Exception:
            logger.exception("Alternate narrative synthesis failed for chunk starting at %s", i)

    return {"overview": "", "alternates": cleaned, "source": source}


def _fallback_alternate_narrative(
    focal_id: str,
    focal_data: dict[str, Any],
    alternates: list[dict[str, Any]],
    focal_alerts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Deterministic only (no LLM) — full list."""
    cleaned: dict[str, dict[str, Any]] = {}
    for a in alternates:
        sid = str(a.get("supplier_id") or "").strip()
        if not sid:
            continue
        cleaned[sid] = _alternate_narrative_entry_heuristic(focal_id, focal_data, a, focal_alerts)
    return {"overview": "", "alternates": cleaned, "source": "deterministic"}


def synthesize_risk_narrative(
    pillar: str,
    stats: dict[str, Any],
) -> dict[str, Any]:
    """Generate a rich narrative for a risk pillar using the LLM synthesizer."""
    if not azure_llm.llm_configured():
        return _fallback_risk_narrative(pillar, stats)

    payload = {"pillar": pillar, **stats}
    try:
        result = azure_llm._chat_json(
            [
                {"role": "system", "content": _SYNTH_SYSTEM_RISK},
                {"role": "user", "content": json.dumps(payload, default=str)[:8000]},
            ],
            temperature=0.3,
        )
        return {
            "executive_summary": str(result.get("executive_summary", ""))[:800],
            "key_findings": [str(f)[:200] for f in (result.get("key_findings") or [])[:5]],
            "recommendations": [str(r)[:200] for r in (result.get("recommendations") or [])[:5]],
            "risk_outlook": str(result.get("risk_outlook", ""))[:300],
            "source": "llm_synthesizer",
        }
    except Exception:
        logger.exception("Risk narrative synthesis failed for pillar=%s", pillar)
        return _fallback_risk_narrative(pillar, stats)


def _fallback_risk_narrative(pillar: str, stats: dict[str, Any]) -> dict[str, Any]:
    avg = stats.get("avg_score")
    total = stats.get("supplier_count", 0)
    levels = stats.get("levels", {})
    critical = levels.get("CRITICAL", 0)
    high = levels.get("HIGH", 0)

    summary = f"{pillar.title()} risk across {total} suppliers"
    if avg is not None:
        summary += f" averages {avg:.1f}/100."
    else:
        summary += "."
    if critical > 0:
        summary += f" {critical} supplier(s) are CRITICAL — immediate action required."

    findings = []
    if avg is not None:
        findings.append(f"Portfolio average {pillar} score: {avg:.1f}/100")
    if critical:
        findings.append(f"{critical} suppliers at CRITICAL level")
    if high:
        findings.append(f"{high} suppliers at HIGH level")

    recs = [
        f"Review {critical + high} HIGH/CRITICAL suppliers for mitigation plans" if (critical + high) else "Continue monitoring",
        "Schedule quarterly risk reviews",
        "Update contingency plans for top risk suppliers",
    ]

    return {
        "executive_summary": summary,
        "key_findings": findings,
        "recommendations": recs,
        "risk_outlook": f"{'Elevated' if (avg or 0) > 35 else 'Moderate' if (avg or 0) > 20 else 'Stable'} outlook — monitor trends.",
        "source": "deterministic",
    }
