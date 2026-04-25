"""
Natural-language analytics chat.

1. Rules attempt to match a structured query first.
2. Optional LLM-based query router maps to a structured query.
3. If neither matches, the LLM answers freely using a portfolio context summary.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from analytics import azure_llm, metrics_api

logger = logging.getLogger(__name__)


def _norm(s: str) -> str:
    t = (s or "").replace("-", " ")
    t = re.sub(r"\s+", " ", t.lower().strip())
    t = re.sub(r"\brsk\b", "risk", t)
    t = t.replace("spplier", "supplier")
    return t


def extract_trend_anchor_date(text: str, default_year: int = 2026) -> str | None:
    """Return YYYY-MM-DD if the user named a calendar day (e.g. '23 apr', 'apr 23', '24th april', '2026-04-23')."""
    raw = (text or "").strip()
    if not raw:
        return None
    for blob in (raw, _norm(raw)):
        iso = re.search(r"\b(20\d{2})-(\d{2})-(\d{2})\b", blob)
        if iso:
            return f"{iso.group(1)}-{iso.group(2)}-{iso.group(3)}"
        dmy = re.search(r"\b(\d{1,2})[/.](\d{1,2})[/.](20\d{2})\b", blob)
        if dmy:
            dd, mo, yy = int(dmy.group(1)), int(dmy.group(2)), int(dmy.group(3))
            if 1 <= mo <= 12 and 1 <= dd <= 31:
                return f"{yy}-{mo:02d}-{dd:02d}"
        mdy = re.search(r"\b(\d{1,2})[/.](\d{1,2})\b", blob)
        if mdy and re.search(r"\b20\d{2}\b", blob):
            continue
        low = blob.lower()
        months = (
            ("january", 1), ("february", 2), ("march", 3), ("april", 4), ("may", 5), ("june", 6),
            ("july", 7), ("august", 8), ("september", 9), ("october", 10), ("november", 11), ("december", 12),
            ("jan", 1), ("feb", 2), ("mar", 3), ("apr", 4), ("may", 5), ("jun", 6),
            ("jul", 7), ("aug", 8), ("sep", 9), ("oct", 10), ("nov", 11), ("dec", 12),
        )
        for name, num in months:
            if name not in low:
                continue
            dm = re.search(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+{re.escape(name)}\b", low)
            if not dm:
                dm = re.search(rf"\b{re.escape(name)}\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", low)
            if dm:
                d = int(dm.group(1))
                if 1 <= d <= 31:
                    return f"{default_year}-{num:02d}-{d:02d}"
        md = re.search(r"\b(\d{1,2})[/\-](\d{1,2})\b", low)
        if md and not re.search(r"\b20\d{2}\b", low):
            mo, dpart = int(md.group(1)), int(md.group(2))
            if 1 <= mo <= 12 and 1 <= dpart <= 31:
                return f"{default_year}-{mo:02d}-{dpart:02d}"
    return None


def route_rules(message: str) -> tuple[str | None, dict[str, Any]]:
    m = _norm(message)
    _country_q = ("country" in m) or ("countr" in m)
    if _country_q and "highest" in m and "lowest" in m and ("risk" in m or "overall" in m):
        return "country_facts", {"fact": "avg_overall_extremes"}
    if (
        _country_q
        and "highest" in m
        and "lowest" not in m
        and ("risk" in m or "overall" in m)
        and "supplier" not in m
        and "suppliers" not in m
    ):
        return "country_facts", {"fact": "avg_overall_max"}

    # Which suppliers have critical alerts → list names (before generic alert count)
    if re.search(r"\balerts?\b", m) and "critical" in m and any(
        p in m for p in ("which supplier", "which suppliers", "who ", "names", "name ")
    ):
        return "critical_supplier_list", {"pillar": "overall", "level": "CRITICAL"}

    # AUTO alert counts + critical alternate pool (before generic alert phrases)
    if "how many" in m and "alert" in m and any(
        x in m for x in ("alternate", "alternatives", "alternative", "substitute", "backup supplier")
    ):
        return "combined_auto_alerts_and_critical_alternates", {}

    # Workflow alerts: default to overall CRITICAL supplier count (dashboard-aligned). Broad match so "alerts" alone
    # does not fall through to the general LLM.
    if re.search(r"\balerts?\b", m) and not ("disaster" in m and "alert" in m):
        short = len(m.split()) <= 5
        asks = any(
            w in m
            for w in (
                "how many",
                "count",
                "number",
                "open",
                "what",
                "show",
                "tell",
                "list",
                "status",
                "about",
                "workflow",
                "critical",
                "rule",
                "auto",
            )
        )
        if asks or short:
            return "alert_statistics", {}

    if any(p in m for p in ("store health", "sqlite", "database path", "rag chunk")):
        return "store_health", {}

    # CSV / report download (before portfolio_summary)
    if any(p in m for p in ("download csv", "export csv", "csv export", "export risk", "download risk")) or (
        "download" in m and any(p in m for p in ("report", "csv", "export", "file", "spreadsheet"))
    ):
        if any(p in m for p in ("risk", "supplier", "portfolio", "score", "srm", "export", "csv", "report", "file")):
            return "risk_scores_export", {}

    # Operational / performance pillar breakdown (before dependency and short "average operational" portfolio_summary)
    if re.search(r"\boperat|opert|performance", m) and re.search(
        r"\bbreakdown\b|\bcomponents?\b|\bdrivers?\b|\bsub[\s-]?kpi|\bsub[\s-]?scores?\b",
        m,
    ):
        return "operational_risk_breakdown", {}

    # Dependency pillar detail (before generic "distribution" / portfolio_summary)
    if re.search(r"\bdependency\b", m) and re.search(
        r"\bbreakdown\b|\bcomponents?\b|\bdrivers?\b|\bsub[\s-]?kpi|\bsub[\s-]?scores?\b|\bexplain\b|\bwhat contributes\b",
        m,
    ):
        return "dependency_risk_breakdown", {}

    # Pillar level distribution (must be before portfolio_summary to avoid "how many" collision)
    if ("each pillar" in m or "for each" in m or "per pillar" in m or "all pillar" in m) and any(p in m for p in ("low", "medium", "high", "critical", "how many", "distribution")):
        return "pillar_level_distribution", {}

    # "How many LOW/HIGH/... on [pillar]" (e.g. geopolitical LOW count)
    if "how many" in m and not any(
        x in m
        for x in (
            "alternate",
            "alternates",
            "alternatives",
            "substitute",
            "backup supplier",
            "sourcing option",
        )
    ):
        lv_hit = next((lv for lv in ("critical", "high", "medium", "low") if lv in m), None)
        if lv_hit:
            lv_u = lv_hit.upper()
            has_geo = bool(re.search(r"\bgeo\b|\bgeopolitical\b", m))
            if has_geo:
                return "pillar_level_distribution", {"pillar": "geopolitical", "level": lv_u}
            if "financial" in m:
                return "pillar_level_distribution", {"pillar": "financial", "level": lv_u}
            if "operational" in m or "performance" in m:
                return "pillar_level_distribution", {"pillar": "operational", "level": lv_u}
            if "dependency" in m:
                return "pillar_level_distribution", {"pillar": "dependency", "level": lv_u}
            if "overall" in m:
                return "pillar_level_distribution", {"pillar": "overall", "level": lv_u}
            return "pillar_level_distribution", {"pillar": "overall", "level": lv_u}

    # Short ask for operational / performance pillar snapshot averages (typos like "opertional")
    if (
        len(m) < 60
        and "risk" in m
        and "supplier" not in m
        and "list" not in m
        and "trend" not in m
        and "how" not in m
        and "calculat" not in m
        and "formula" not in m
        and re.search(r"operat|opert|performance", m)
    ):
        return "portfolio_summary", {}

    if any(
        p in m
        for p in (
            "portfolio summary",
            "average risk",
            "supplier count",
            "average operational",
            "average financial",
            "average geopolitical",
            "average dependency",
            "risk score today",
            "today's risk",
            "risk today",
            "current portfolio",
            "current risk",
        )
    ) or bool(re.search(r"\bhow many suppliers\b", m)):
        return "portfolio_summary", {}

    # Geopolitical sub-scores (GDACS / weather / USGS / news)
    if ("disaster alert" in m or ("disaster" in m and "alert" in m)) and any(
        p in m for p in ("geopolitical", "geo", "pillar", "supplier", "which", "elevated")
    ):
        return "supplier_subscore_ranking", {
            "component_group": "geo_components",
            "component_key": "disaster_alert_risk",
            "limit": 15,
        }
    if "earthquake" in m and any(p in m for p in ("supplier", "which", "highest", "worst", "geo", "geopolitical")):
        return "supplier_subscore_ranking", {
            "component_group": "geo_components",
            "component_key": "earthquake_risk",
            "limit": 15,
        }
    if ("weather" in m or "weather severity" in m) and any(
        p in m for p in ("supplier", "which", "highest", "worst", "geo", "geopolitical")
    ):
        return "supplier_subscore_ranking", {
            "component_group": "geo_components",
            "component_key": "weather_severity_risk",
            "limit": 15,
        }
    if ("news sentiment" in m or re.search(r"\bwar\b", m)) and any(
        p in m for p in ("supplier", "which", "worst", "geo", "geopolitical")
    ):
        return "supplier_subscore_ranking", {
            "component_group": "geo_components",
            "component_key": "news_sentiment_risk",
            "limit": 15,
        }

    # Operational sub-scores
    if any(p in m for p in ("delivery delay", "delivery risk")) and "supplier" in m:
        return "supplier_subscore_ranking", {
            "component_group": "perf_components",
            "component_key": "delivery_risk",
            "limit": 15,
        }
    if "rejection" in m and "supplier" in m:
        return "supplier_subscore_ranking", {
            "component_group": "perf_components",
            "component_key": "rejection_risk",
            "limit": 15,
        }
    if "fill rate" in m and "supplier" in m:
        return "supplier_subscore_ranking", {
            "component_group": "perf_components",
            "component_key": "fill_rate_risk",
            "limit": 15,
        }

    # Financial sub-scores
    if "debt" in m and "supplier" in m and "risk" in m:
        return "supplier_subscore_ranking", {
            "component_group": "fin_components",
            "component_key": "debt_risk",
            "limit": 15,
        }
    if "liquidity" in m and "supplier" in m:
        return "supplier_subscore_ranking", {
            "component_group": "fin_components",
            "component_key": "liquidity_risk",
            "limit": 15,
        }

    # Dependency sub-scores
    if "lead time" in m and "supplier" in m:
        return "supplier_subscore_ranking", {
            "component_group": "dep_components",
            "component_key": "lead_time_risk",
            "limit": 15,
        }
    if "spend volatility" in m and "supplier" in m:
        return "supplier_subscore_ranking", {
            "component_group": "dep_components",
            "component_key": "spend_volatility_risk",
            "limit": 15,
        }

    # Top risk suppliers (detect pillar-specific "highest X risk" patterns)
    _WORD_NUMS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                  "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
                  "fifteen": 15, "twenty": 20}

    def _detect_pillar(txt: str) -> str:
        if "operational" in txt or "performance" in txt:
            return "operational"
        if "financial" in txt:
            return "financial"
        if "geo" in txt:
            return "geopolitical"
        if "dependency" in txt or "concentration" in txt:
            return "dependency"
        return "overall"

    def _parse_limit(txt: str, default: int = 10) -> int:
        lm = re.search(r"\b(\d{1,2})\b", txt)
        if lm and int(lm.group(1)) <= 50:
            return int(lm.group(1))
        for word, val in _WORD_NUMS.items():
            if word in txt:
                return val
        return default

    # "Summarize … riskiest …" is narrative (general LLM), not a request for the ranked top-risk table.
    if "summarize" not in m and "summarise" not in m:
        country_only = _country_q and "supplier" not in m and "suppliers" not in m
        if not country_only and any(
            p in m for p in ("top risk", "highest risk", "riskiest", "highest overall", "worst overall", "top ten")
        ):
            return "top_risk_suppliers", {"pillar": _detect_pillar(m), "limit": _parse_limit(m)}

        if not country_only and any(
            p in m
            for p in (
                "highest financial",
                "worst financial",
                "highest dependency",
                "worst dependency",
                "highest operational",
                "worst operational",
                "highest geopolitical",
                "worst geopolitical",
            )
        ):
            return "top_risk_suppliers", {"pillar": _detect_pillar(m), "limit": _parse_limit(m)}

    if _country_q and any(
        x in m
        for x in (
            "most supplier",
            "most suppliers",
            "highest number",
            "largest number",
            "how many supplier",
            "supplier count",
        )
    ):
        return "country_facts", {"fact": "most_suppliers"}

    # Country risk (full table)
    if _country_q and any(
        p in m
        for p in (
            "risk",
            "high",
            "critical",
            "which",
            "summary",
            "list",
            "average",
            "avg",
            "per country",
            "by country",
            "calculate",
        )
    ) and not (_country_q and "highest" in m and "lowest" in m and ("risk" in m or "overall" in m)):
        return "country_risk_summary", {}

    # Spend at risk (before critical_supplier_list to avoid "critical" collision)
    if "spend" in m and any(p in m for p in ("risk", "high", "critical", "share", "at risk")):
        return "spend_at_risk", {}

    # Alternate count (before critical_supplier_list); skip when user also asks alert counts in same message
    if "alternate" in m and any(p in m for p in ("how many", "count", "number", "critical", "surface", "model")):
        if not ("alert" in m and "how many" in m):
            return "alternate_count_for_critical", {}

    # Country + alternates without focal V### — explain model and list suppliers in that country
    if any(
        p in m
        for p in (
            "alternate",
            "alternates",
            "alternative",
            "substitute",
            "ranking",
            "ranked",
            "backup supplier",
        )
    ) and not re.search(r"\bV\d{3,}\b", m, re.I):
        cparam = None
        if "usa" in m or "united states" in m or "u.s." in m:
            cparam = "USA"
        elif "china" in m:
            cparam = "CHINA"
        elif "vietnam" in m:
            cparam = "VIETNAM"
        elif "india" in m:
            cparam = "INDIA"
        elif "japan" in m:
            cparam = "JAPAN"
        elif "korea" in m:
            cparam = "KOREA"
        elif "thailand" in m:
            cparam = "THAILAND"
        elif "taiwan" in m:
            cparam = "TAIWAN"
        elif "indonesia" in m:
            cparam = "INDONESIA"
        elif "brazil" in m:
            cparam = "BRAZIL"
        elif "uk" in m or "britain" in m or "united kingdom" in m:
            cparam = "UK"
        elif "sweden" in m:
            cparam = "SWEDEN"
        if cparam:
            return "alternate_ranking_help", {"country": cparam}

    # Ranked alternates for focal supplier V### (same engine as Alternates UI full_pipeline)
    sid_alt = re.search(r"\b(V\d{3,})\b", m, re.I)
    if sid_alt and any(
        p in m
        for p in (
            "alternate",
            "alternates",
            "backup supplier",
            "substitute",
            "replacement supplier",
            "who else supplies",
            "sourcing option",
        )
    ):
        lim = 20
        n_m = re.search(r"(?:top|first)\s*(\d{1,2})\b", m)
        if n_m:
            lim = min(int(n_m.group(1)), 40)
        return "ranked_alternates_for_supplier", {
            "supplier_id": sid_alt.group(1).upper(),
            "limit": lim,
            "full_pipeline": True,
        }

    # Multi-pillar critical (before single-pillar critical)
    if ("more than one" in m or "multi" in m or "multiple pillar" in m) and "critical" in m:
        return "multi_pillar_critical", {}

    # Portfolio pillar averages over time (snapshots) — geo / financial / etc. without a supplier id
    if ("trend" in m or "changing" in m or "trajectory" in m) and "supplier" not in m and not re.search(
        r"\bV\d{3,}\b", m, re.I
    ):
        if any(
            p in m
            for p in (
                "geopolitical",
                "geo political",
                "geo risk",
                "geopolitical risk",
                "financial risk",
                "dependency risk",
                "operational risk",
                "performance risk",
            )
        ):
            lim = 90
            mo = re.search(r"\b(\d{1,3})\s*(day|point|snapshot)", m)
            if mo:
                lim = min(int(mo.group(1)), 500)
            return "snapshot_portfolio_trend", {"limit_points": lim}

    # List suppliers at LOW/MEDIUM/HIGH/CRITICAL on a pillar (typo-tolerant "financ" for financial)
    if (
        any(
            p in m
            for p in (
                "list of supplier",
                "list supplier",
                "list suppliers",
                "suppliers under",
                "suppliers in",
                "which supplier",
                "which suppliers",
            )
        )
        or ("list" in m and "supplier" in m)
    ):
        lv_s = next((lv for lv in ("low", "medium", "high", "critical") if lv in m), None)
        if lv_s and (
            "financial" in m
            or "financ" in m
            or "operational" in m
            or "performance" in m
            or "geopolitical" in m
            or "geo political" in m
            or "dependency" in m
            or "overall" in m
        ):
            pillar = "overall"
            if "operational" in m or "performance" in m:
                pillar = "operational"
            elif "financial" in m or "financ" in m:
                pillar = "financial"
            elif "geopolitical" in m or "geo political" in m or ("geo" in m and "trend" not in m):
                pillar = "geopolitical"
            elif "dependency" in m:
                pillar = "dependency"
            return "critical_supplier_list", {"pillar": pillar, "level": lv_s.upper()}

    # Critical supplier list
    if any(p in m for p in ("critical supplier", "list critical")) or (re.search(r"how many.*critical", m)) or (re.search(r"which.*critical", m) and "countr" not in m):
        pillar = "overall"
        if "operational" in m or "performance" in m:
            pillar = "operational"
        elif "financial" in m:
            pillar = "financial"
        elif "geo" in m:
            pillar = "geopolitical"
        elif "dependency" in m:
            pillar = "dependency"
        return "critical_supplier_list", {"pillar": pillar}

    # Quality risk
    if ("quality" in m or "quality deviation" in m) and "supplier" in m:
        return "supplier_subscore_ranking", {
            "component_group": "perf_components",
            "component_key": "quality_risk",
            "limit": 15,
        }

    # Financial volatility
    if "volatil" in m and ("financial" in m or "supplier" in m):
        return "supplier_subscore_ranking", {
            "component_group": "fin_components",
            "component_key": "volatility_risk",
            "limit": 15,
        }

    # Profitability risk
    if "profitab" in m and "supplier" in m:
        return "supplier_subscore_ranking", {
            "component_group": "fin_components",
            "component_key": "profitability_risk",
            "limit": 15,
        }

    # Market trend risk
    if "market" in m and ("trend" in m or "risk" in m) and "supplier" in m:
        return "supplier_subscore_ranking", {
            "component_group": "fin_components",
            "component_key": "market_trend_risk",
            "limit": 15,
        }

    # Spend concentration
    if "spend concentration" in m and "supplier" in m:
        return "supplier_subscore_ranking", {
            "component_group": "dep_components",
            "component_key": "spend_concentration_risk",
            "limit": 15,
        }

    # Geographic concentration
    if ("geographic conc" in m or "geo conc" in m) and "supplier" in m:
        return "supplier_subscore_ranking", {
            "component_group": "dep_components",
            "component_key": "geographic_concentration_risk",
            "limit": 15,
        }

    # Single-source / material single source
    if ("single source" in m or "single sourced" in m) and any(p in m for p in ("material", "supplier", "which", "risk")):
        return "supplier_subscore_ranking", {
            "component_group": "dep_components",
            "component_key": "material_single_source_risk",
            "limit": 15,
        }

    # Operational worst
    if any(p in m for p in ("worst operational", "worst performance", "operational performance")) and "supplier" in m:
        return "top_risk_suppliers", {"pillar": "operational", "limit": 5}

    # Per-supplier snapshot / risk trend (must run BEFORE global improving/worsening list, or "V001 … worsening or improving?"
    # matches supplier_trend_movers by mistake).
    sid_m = re.search(r"\bsupplier[_\s-]?id\s*[:=]?\s*([A-Za-z0-9_-]+)", message, re.I)
    if not sid_m:
        sid_m = re.search(r"\b([Vv]\d{3,})\b", message)
    if sid_m and any(k in m for k in ("snapshot", "history", "trend", "series", "over time")):
        if any(
            p in m
            for p in (
                "risk change",
                "trend direction",
                "worsening",
                "improving",
                "delta",
                "risk trend",
            )
        ):
            return "supplier_risk_trend", {"supplier_id": sid_m.group(1).upper(), "limit_points": 30}
        return "supplier_snapshot_series", {"supplier_id": sid_m.group(1).upper(), "limit": 200}

    # Improving / worsening trend queries — compare latest two snapshots per supplier (portfolio-wide movers)
    if ("improving" in m or "worsening" in m or "getting better" in m or "getting worse" in m) and any(p in m for p in ("supplier", "trend", "risk")):
        direction = "improving" if ("improving" in m or "getting better" in m) else "worsening"
        return "supplier_trend_movers", {"direction": direction, "limit": 15}

    if "daily rollup" in m or "daily trend" in m or "snapshot daily" in m:
        lim = 365
        mo = re.search(r"\b(\d{1,4})\s*day", m)
        if mo:
            lim = min(int(mo.group(1)), 2000)
        return "snapshot_daily_trend", {"limit_days": lim}

    if ("portfolio" in m and ("trend" in m or "snapshot" in m)) or ("risk trend" in m and "supplier" not in m) or ("trend over" in m):
        lim = 90
        mo = re.search(r"\b(\d{1,3})\s*(day|point|snapshot)", m)
        if mo:
            lim = min(int(mo.group(1)), 500)
        return "snapshot_portfolio_trend", {"limit_points": lim}

    return None, {}


def route_llm(message: str) -> tuple[str | None, dict[str, Any]]:
    if not azure_llm.llm_configured():
        return None, {}
    allowed = ", ".join(sorted(metrics_api.ALLOWED_QUERIES))
    sk = metrics_api.SUBSCORE_KEYS
    sk_catalog = (
        "supplier_subscore_ranking component_key MUST be one of: "
        f"fin_components: {sorted(sk['fin_components'])}; "
        f"geo_components: {sorted(sk['geo_components'])}; "
        f"perf_components: {sorted(sk['perf_components'])}; "
        f"dep_components: {sorted(sk['dep_components'])}. "
        "Invalid examples to NEVER emit: financial_risk, finance_risk, geopolitical_risk, geo_political_risk, operational_risk. "
    )
    system = (
        "Map the user message to one analytics query. Allowed query names exactly: "
        f"{allowed}. "
        "Respond with JSON only: {\"query\": <name or null>, \"params\": { ... }}. "
        "params for snapshot_portfolio_trend may include limit_points (int) and optional on_date (YYYY-MM-DD) "
        "when the user names a calendar day. "
        "params for supplier_snapshot_series must include supplier_id when relevant. "
        "params for supplier_risk_trend must include supplier_id; optional limit_points (int). "
        "combined_auto_alerts_and_critical_alternates takes no params (open AUTO alert counts + critical alternate pool). "
        "alternate_ranking_help: params country (e.g. USA, CHINA) when user asks about alternates by region without a focal V###. "
        "params for supplier_subscore_ranking: component_group (geo_components|perf_components|fin_components|dep_components), "
        "component_key (exact key from catalog below), optional limit (int, default 15). "
        f"{sk_catalog}"
        "critical_supplier_list may include pillar (overall|operational|financial|geopolitical|dependency) and optional "
        "level (LOW|MEDIUM|HIGH|CRITICAL), default CRITICAL. "
        "Never map summarize/summary/themes/narrative/executive overview/portfolio story questions to top_risk_suppliers "
        "or other ranked lists — those need open-ended chat, not a metrics query. "
        "If the message is not answerable with these queries, use {\"query\": null, \"params\": {}}."
    )
    try:
        out = azure_llm.classify_intent_json(system, message.strip()[:2000])
    except Exception:
        logger.exception("nl_analytics route_llm failed")
        return None, {}
    q = out.get("query")
    if q is None or (isinstance(q, str) and not q.strip()):
        return None, {}
    q = str(q).strip()
    if q not in metrics_api.ALLOWED_QUERIES:
        return None, {}
    params = out.get("params")
    if not isinstance(params, dict):
        params = {}
    return q, params


def run_nl_analytics(
    message: str,
    *,
    srm_root: Path,
    get_overview: Callable[[], dict[str, Any]],
    use_llm_fallback: bool = True,
) -> dict[str, Any]:
    text = message.strip()
    if not text:
        return {"error": "message is required"}

    q, params = route_rules(text)
    source = "rules"
    if q is None and use_llm_fallback:
        q, params = route_llm(text)
        source = "llm" if q else "none"

    if q is None:
        return _answer_with_llm_general(text, get_overview)

    try:
        if q == "snapshot_portfolio_trend":
            d = extract_trend_anchor_date(text)
            if d:
                params = dict(params)
                params["on_date"] = d
        result = metrics_api.run_query(q, params, srm_root=srm_root, get_overview=get_overview)
    except ValueError as e:
        return {"error": str(e), "query": q, "params": params, "source": source}
    except Exception as e:
        logger.exception("nl analytics run_query failed")
        return {"error": str(e), "query": q, "params": params, "source": source}

    summary = _format_summary(q, result, text)
    return {
        "query": q,
        "params": params,
        "result": result,
        "summary_text": summary,
        "source": source,
    }


def _format_summary(query: str, result: dict[str, Any], user_message: str | None = None) -> str:
    try:
        if query == "alert_statistics":
            n = int(result.get("overall_critical_supplier_count") or 0)
            um = (user_message or "").lower()
            want_names = any(
                w in um for w in ("which", "who", "name", "list", "show me")
            )
            lines = [
                f"**Critical suppliers:** {n} (overall CRITICAL band — same basis as the dashboard critical-alerts rail).",
            ]
            if want_names or n <= 40:
                sups = result.get("critical_suppliers") or []
                if sups:
                    lines.append("")
                    lines.append("**Suppliers (name · id · country):**")
                    for s in sups[:40]:
                        sid = s.get("supplier_id", "")
                        sn = (s.get("supplier_name") or "").strip()
                        co = (s.get("country") or "").strip()
                        sc = s.get("overall_risk_score")
                        try:
                            sc_s = f" — overall {float(sc):.1f}" if sc is not None else ""
                        except (TypeError, ValueError):
                            sc_s = ""
                        lines.append(f"  • **{sn or sid}** (`{sid}`){(' · ' + co) if co else ''}{sc_s}")
                    if len(sups) > 40:
                        lines.append(f"  … and {len(sups) - 40} more")
                else:
                    lines.append("No supplier rows in the latest overview match overall CRITICAL.")
            else:
                lines.append("Ask **which suppliers have critical alerts** to list names.")
            return "\n".join(lines)

        if query == "combined_auto_alerts_and_critical_alternates":
            pool = result.get("critical_alternate_pool") or {}
            cnt = int(pool.get("critical_supplier_count") or 0)
            ids = ", ".join(str(x) for x in (pool.get("supplier_ids") or [])[:20])
            return f"**Critical suppliers:** {cnt}. IDs: {ids or '—'}"

        if query == "alternate_ranking_help":
            cc = result.get("country_filter") or "—"
            n = int(result.get("supplier_count") or 0)
            note = result.get("note") or ""
            sups = result.get("suppliers") or []
            lines = [
                f"**Alternate ranking** is **per focal supplier** (e.g. V001), not for a country alone. "
                f"Portfolio suppliers in **{cc}** right now: **{n}**.",
                "",
                note,
                "",
                "**Examples in this country (pick one as focal):**",
            ]
            for s in sups[:15]:
                sid = s.get("supplier_id", "")
                sn = (s.get("supplier_name") or "")[:44]
                co = s.get("country") or ""
                lines.append(f"  • {sid} — {sn} ({co})")
            if n > 15:
                lines.append(f"  … and {n - 15} more")
            return "\n".join(lines)[:4500]

        if query == "portfolio_summary":
            n = result.get("supplier_count", 0)
            avgs = result.get("averages") or {}
            levels = result.get("level_counts_overall") or {}
            meta = result.get("meta") or {}
            gen = meta.get("overview_generated_at")
            lines = [f"**Portfolio Summary** — {n} suppliers monitored"]
            if gen:
                lines.append(f"Snapshot time (latest overview): {gen}")
            sm0 = result.get("summary") or {}
            lf = sm0.get("suppliers_loaded_from_master_file")
            rm = sm0.get("suppliers_removed_for_data_quality")
            if lf is not None and rm is not None:
                lines.append(
                    f"Master file → monitored: **{int(lf)}** loaded → **{n}** in overview; **{int(rm)}** removed for data quality "
                    f"(UNKNOWN country / bad vendor_mco)."
                )
            lines.append(f"Average overall risk: {avgs.get('overall_risk_score', '—')} (simple mean across suppliers, not spend-weighted)")
            lines.append(f"Operational avg: {avgs.get('performance_risk_score', '—')}, Financial avg: {avgs.get('financial_risk_score', '—')}")
            lines.append(f"Geopolitical avg: {avgs.get('geopolitical_risk_score', '—')}, Dependency avg: {avgs.get('dependency_risk_score', '—')}")
            if levels:
                lines.append(f"Risk distribution: {levels.get('CRITICAL', 0)} CRITICAL, {levels.get('HIGH', 0)} HIGH, {levels.get('MEDIUM', 0)} MEDIUM, {levels.get('LOW', 0)} LOW")
            lines.append("Export all scores: ask for **download CSV** or use Assistant → CSV button.")
            return "\n".join(lines)

        if query == "store_health":
            return f"SQLite: {result.get('sqlite_path')}. RAG chunks: {result.get('rag_chunks')}."

        if query == "snapshot_portfolio_trend":
            pts = result.get("points") or []
            note = result.get("note")
            on_d = result.get("on_date")
            if not pts:
                return note or "No snapshot data available for that filter."
            if on_d and len(pts) == 1:
                p0 = pts[0]
                def _r4(x: Any) -> str:
                    if x is None:
                        return "—"
                    try:
                        return f"{float(x):.4f}"
                    except (TypeError, ValueError):
                        return str(x)
                n = p0.get("supplier_count")
                lines = [
                    f"**Portfolio trend for {on_d}** (aligned with Analysis tab daily-average logic).",
                    str(note) if note else "",
                    "",
                    "**Day-level averages** (mean of all snapshot batches that ran this UTC calendar day):",
                    f"- **Overall:** {_r4(p0.get('avg_overall'))}/100",
                    f"- **Operational:** {_r4(p0.get('avg_performance'))}/100",
                    f"- **Financial:** {_r4(p0.get('avg_financial'))}/100",
                    f"- **Geopolitical:** {_r4(p0.get('avg_geo'))}/100",
                    f"- **Dependency:** {_r4(p0.get('avg_dependency'))}/100",
                    f"- **Suppliers in each batch:** {n if n is not None else '—'}",
                    "",
                    "Ask for the full time series without a date to see every batch timestamp.",
                ]
                return "\n".join(x for x in lines if x != "")
            lines = [
                f"**Portfolio snapshot trend** — {len(pts)} batch row(s)"
                + (f" (filtered to **{on_d}**)" if on_d else "") + ".",
            ]
            if note:
                lines.append(str(note))
            for p in pts[:15]:
                ts = p.get("batch_ts") or p.get("captured_at") or "—"
                avg_ov = p.get("avg_overall")
                avg_perf = p.get("avg_performance")
                avg_geo = p.get("avg_geo")
                avg_fin = p.get("avg_financial")
                avg_dep = p.get("avg_dependency")
                count = p.get("supplier_count")
                line = (
                    f"  {ts}: overall={avg_ov}, operational={avg_perf}, financial={avg_fin}, "
                    f"geo={avg_geo}, dependency={avg_dep}"
                )
                if count:
                    line += f", n={count}"
                lines.append(line)
            if len(pts) > 15:
                lines.append(f"  … ({len(pts) - 15} more not shown)")
            if on_d:
                lines.append(f"_Tip: for **{on_d}** only, the assistant returns the **single day-average row** above when the date is detected in your question._")
            return "\n".join(lines)

        if query == "snapshot_daily_trend":
            pts = result.get("points") or []
            if not pts:
                return "No daily rollup data yet. Daily rollups are written when snapshots are stored; run a refresh or wait for the scheduler."
            lines = [f"**Daily Risk Trend** — {len(pts)} day(s) on record"]
            for p in pts[:15]:
                day = p.get("rollup_date") or p.get("day") or "—"
                src = p.get("source") or ""
                avg_ov = p.get("avg_overall")
                n = p.get("supplier_count")
                extra = f", suppliers={n}" if n is not None else ""
                src_s = f" [{src}]" if src else ""
                lines.append(f"  {day}{src_s}: avg overall={avg_ov}{extra}")
            return "\n".join(lines)

        if query == "risk_scores_export":
            path = result.get("export_path") or "/api/export/risk-scores.csv"
            return (
                "**Supplier risk scores (CSV)**\n\n"
                f"Download all current supplier risk scores from: `{path}`\n"
                "(Use the Assistant toolbar **CSV** button while the app is open, or paste the path after your site URL. "
                "Vite dev server proxies `/api` to the backend.)\n\n"
                "The file is generated from the latest merged overview (same scores as the dashboard)."
            )

        if query == "supplier_snapshot_series":
            pts = result.get("points") or []
            sid = result.get("supplier_id")
            if not pts:
                return f"No snapshot history for {sid}."
            lines = [f"**Snapshot History for {sid}** — {len(pts)} points"]
            for p in pts[:8]:
                ts = p.get("captured_at") or "—"
                ov = p.get("overall_score")
                lines.append(f"  {ts}: overall={ov}, perf={p.get('performance_score')}, fin={p.get('financial_score')}, geo={p.get('geo_score')}, dep={p.get('dependency_score')}")
            return "\n".join(lines)

        if query == "supplier_risk_trend":
            sid = result.get("supplier_id")
            direction = result.get("trend_direction", "stable")
            change = result.get("risk_change")
            arrow = result.get("trend_arrow", "")
            return f"**{sid} Risk Trend**: {arrow} {direction} (change: {change})"

        if query == "supplier_subscore_ranking":
            sups = result.get("suppliers") or []
            k = result.get("component_key", "")
            label = k.replace("_", " ").title()
            lines = [f"**{label} Ranking** — Top {len(sups)} suppliers (highest risk first)"]
            for i, s in enumerate(sups[:20], 1):
                sid = s.get("supplier_id")
                sn = (s.get("supplier_name") or "").strip()
                sub = s.get("subscore")
                pv = s.get("pillar_score")
                name_part = f" ({sn})" if sn else ""
                lines.append(f"  {i}. {sid}{name_part} — {label}: {sub}, Pillar score: {pv}")
            return "\n".join(lines)

        if query == "top_risk_suppliers":
            sups = result.get("suppliers") or []
            pillar = result.get("pillar", "overall")
            um = (user_message or "").lower()
            ask_one = bool(
                re.search(r"\bwhich supplier\b", um)
                or re.search(r"\bwhat supplier\b", um)
                or (
                    "which " in um
                    and "supplier" in um
                    and "highest" in um
                    and not any(x in um for x in ("top 10", "top ten", "list all", "show all", "all supplier"))
                )
            )
            if ask_one and sups:
                s = sups[0]
                sid = s.get("supplier_id")
                sn = (s.get("supplier_name") or "").strip()
                country = s.get("country") or ""
                score = s.get("score")
                level = s.get("level") or ""
                name_part = f" ({sn})" if sn else ""
                return (
                    f"**Highest-risk supplier** ({pillar.title()}): **{sid}**{name_part} — **{country}** — "
                    f"score **{score}** [{level}]."
                )
            lines = [f"**Top {len(sups)} Riskiest Suppliers** ({pillar.title()} risk)"]
            for i, s in enumerate(sups, 1):
                sid = s.get("supplier_id")
                sn = s.get("supplier_name") or ""
                country = s.get("country") or ""
                score = s.get("score")
                level = s.get("level") or ""
                lines.append(f"  {i}. {sid} ({sn}) — {country} — Score: {score} [{level}]")
            return "\n".join(lines)

        if query == "country_facts":
            fact = result.get("fact")
            meta = result.get("meta") or {}
            gen = meta.get("overview_generated_at")
            head = "**Country facts** (from current overview rows)"
            if gen:
                head += f" — data as of `{gen}`."
            lines = [head, ""]
            if fact == "most_suppliers":
                L = result.get("leader")
                if not L:
                    return lines[0] + "\n\nNo country data."
                lines.append(
                    f"**Most suppliers in one country:** **{L.get('country')}** — **{L.get('supplier_count')}** suppliers "
                    f"(avg overall risk **{L.get('avg_overall_risk')}**/100, HIGH+CRITICAL count **{L.get('high_critical_count')}**)."
                )
                return "\n".join(lines)
            if fact == "avg_overall_extremes":
                hi = result.get("highest")
                lo = result.get("lowest")
                if not hi or not lo:
                    return lines[0] + "\n\nInsufficient country averages."
                lines.append(
                    f"**Highest average overall risk:** **{hi.get('country')}** ({hi.get('avg_overall_risk')}/100, n={hi.get('supplier_count')})."
                )
                lines.append(
                    f"**Lowest average overall risk:** **{lo.get('country')}** ({lo.get('avg_overall_risk')}/100, n={lo.get('supplier_count')})."
                )
                return "\n".join(lines)
            if fact == "avg_overall_max":
                hi = result.get("highest")
                if not hi:
                    return lines[0] + "\n\nInsufficient country averages."
                lines.append(
                    f"**Highest average overall risk (country):** **{hi.get('country')}** — **{hi.get('avg_overall_risk')}**/100 "
                    f"({hi.get('supplier_count')} suppliers)."
                )
                return "\n".join(lines)
            return lines[0]

        if query == "country_risk_summary":
            countries = result.get("countries") or []
            lines = ["**Country Risk Summary** — Ranked by HIGH+CRITICAL supplier count"]
            for c in countries[:15]:
                name = c.get("country")
                cnt = c.get("supplier_count")
                avg = c.get("avg_overall_risk")
                hc = c.get("high_critical_count")
                levels = c.get("levels", {})
                lines.append(f"  {name}: {cnt} suppliers, avg risk={avg}, HIGH/CRITICAL={hc} (C:{levels.get('CRITICAL',0)} H:{levels.get('HIGH',0)} M:{levels.get('MEDIUM',0)} L:{levels.get('LOW',0)})")
            return "\n".join(lines)

        if query == "operational_risk_breakdown":
            total = result.get("total_suppliers", 0)
            avgp = result.get("avg_performance_risk_score")
            levels = result.get("level_distribution") or {}
            subs = result.get("sub_kpi_averages") or {}
            lines = [
                f"**Operational (performance) risk breakdown** ({total} suppliers in current overview)",
                f"**Average operational score:** {avgp if avgp is not None else '—'}/100",
                "**Level distribution:** "
                f"CRITICAL={levels.get('CRITICAL', 0)}, HIGH={levels.get('HIGH', 0)}, "
                f"MEDIUM={levels.get('MEDIUM', 0)}, LOW={levels.get('LOW', 0)}",
                "**Sub-KPI averages** (from stored performance components):",
            ]
            labels = {
                "delivery_risk": "Delivery risk",
                "quality_risk": "Quality risk",
                "fill_rate_risk": "Fill rate risk",
                "rejection_risk": "Rejection risk",
            }
            for k, lab in labels.items():
                v = subs.get(k)
                lines.append(f"  • {lab}: {v if v is not None else '—'}")
            return "\n".join(lines)

        if query == "dependency_risk_breakdown":
            total = result.get("total_suppliers", 0)
            avgd = result.get("avg_dependency_risk_score")
            levels = result.get("level_distribution") or {}
            subs = result.get("sub_kpi_averages") or {}
            lines = [
                f"**Dependency risk breakdown** ({total} suppliers in current overview)",
                f"**Average dependency score:** {avgd if avgd is not None else '—'}/100",
                "**Level distribution:** "
                f"CRITICAL={levels.get('CRITICAL', 0)}, HIGH={levels.get('HIGH', 0)}, "
                f"MEDIUM={levels.get('MEDIUM', 0)}, LOW={levels.get('LOW', 0)}",
                "**Sub-KPI averages** (from stored dependency components):",
            ]
            labels = {
                "spend_concentration_risk": "Spend concentration",
                "material_single_source_risk": "Single-source materials",
                "geographic_concentration_risk": "Geographic concentration",
                "spend_volatility_risk": "Spend volatility",
                "lead_time_risk": "Lead time",
            }
            for k, lab in labels.items():
                v = subs.get(k)
                lines.append(f"  • {lab}: {v if v is not None else '—'}")
            return "\n".join(lines)

        if query == "pillar_level_distribution":
            filt = result.get("filtered")
            if isinstance(filt, dict) and filt.get("pillar") and filt.get("level") is not None:
                total = result.get("total_suppliers", 0)
                pl = str(filt.get("pillar", "")).title()
                lv = str(filt.get("level", "")).upper()
                cnt = int(filt.get("count", 0))
                return (
                    f"**{lv}** suppliers on the **{pl}** pillar: **{cnt}** "
                    f"(of **{total}** monitored in the latest overview)."
                )
            total = result.get("total_suppliers", 0)
            dist = result.get("distributions") or {}
            lines = [f"**Risk Level Distribution** across {total} suppliers"]
            for pillar, levels in dist.items():
                lines.append(f"  {pillar.title()}: CRITICAL={levels.get('CRITICAL',0)}, HIGH={levels.get('HIGH',0)}, MEDIUM={levels.get('MEDIUM',0)}, LOW={levels.get('LOW',0)}")
            return "\n".join(lines)

        if query == "critical_supplier_list":
            pillar = result.get("pillar", "overall")
            lv = str(result.get("level") or "CRITICAL").upper()
            sups = result.get("suppliers") or []
            count = result.get("count", 0)
            lines = [f"**{lv}** suppliers ({pillar.title()} pillar) — {count} total (showing up to 50)"]
            for s in sups[:50]:
                sid = s.get("supplier_id")
                sn = s.get("supplier_name") or ""
                country = s.get("country") or ""
                score = s.get("score")
                lines.append(f"  {sid} ({sn}) — {country} — Score: {score}")
            return "\n".join(lines)

        if query == "multi_pillar_critical":
            sups = result.get("suppliers") or []
            count = result.get("count", 0)
            if count == 0:
                return "No suppliers are CRITICAL on more than one pillar."
            lines = [f"**{count} Suppliers CRITICAL on Multiple Pillars**"]
            for s in sups:
                sid = s.get("supplier_id")
                sn = s.get("supplier_name") or ""
                pillars = ", ".join(s.get("critical_pillars", []))
                score = s.get("overall_score")
                lines.append(f"  {sid} ({sn}) — CRITICAL on: {pillars} — Overall: {score}")
            return "\n".join(lines)

        if query == "alternate_count_for_critical":
            count = result.get("critical_supplier_count", 0)
            ids = result.get("supplier_ids") or []
            id_line = ", ".join(str(x) for x in ids[:20]) if ids else "—"
            return f"**{count}** overall-CRITICAL suppliers (alternate sourcing pool).\n**Supplier IDs:** {id_line}"

        if query == "ranked_alternates_for_supplier":
            focal = result.get("focal_supplier_id", "—")
            mode = result.get("ranking_mode", "")
            alts = result.get("alternates") or []
            lines = [
                f"**Ranked alternates** for focal **{focal}** (mode: {mode or 'full_pipeline'})",
                f"Returned **{len(alts)}** row(s).",
            ]
            for a in alts[:25]:
                sid = a.get("supplier_id", "")
                sn = (a.get("supplier_name") or "")[:48]
                ri = a.get("rank_index")
                sm = a.get("shared_material_count")
                pfs = a.get("pipeline_final_score")
                rs = a.get("rank_score")
                conf = a.get("confidence_0_100")
                conf_s = str(conf) if conf is not None else "—"
                lines.append(
                    f"  #{ri or '?'} {sid} — {sn} | shared mats={sm} | "
                    f"pipeline={pfs if pfs is not None else '—'} rank={rs if rs is not None else '—'} | "
                    f"confidence={conf_s}/100"
                )
            lines.append(
                "**Pipeline score** (`pipeline_final_score`): blend of batch rank (material overlap + risk terms) "
                "and, for the live-enriched head of the list, live overall risk — higher means a stronger ranked alternate."
            )
            lines.append(
                "**Confidence (0–100):** heuristic fit vs focal (shared materials, pipeline strength, risk delta); "
                "same scale as the Alternates UI — not a statistical confidence interval."
            )
            return "\n".join(lines)[:4500]

        if query == "spend_at_risk":
            total = result.get("total_spend", 0)
            at_risk = result.get("spend_at_risk", 0)
            pct = result.get("pct_at_risk")
            if pct is not None:
                return f"**Spend at Risk**: {pct}% of total spend is with HIGH or CRITICAL suppliers ({at_risk:,.0f} of {total:,.0f})"
            return "Spend data not available in the current dataset."

        if query == "supplier_trend_movers":
            direction = result.get("direction", "worsening")
            movers = result.get("suppliers") or []
            note = result.get("note")
            if note:
                return note
            if not movers:
                return f"No suppliers show a clear {direction} risk trend between the latest two snapshots."
            label = "Improving" if direction == "improving" else "Worsening"
            lines = [f"**{label} Risk Trend** — {len(movers)} suppliers"]
            for s in movers:
                delta_str = f"{s['delta']:+.2f}"
                lines.append(f"  {s['supplier_id']} ({s.get('supplier_name','')}) — {s['previous_score']:.1f} → {s['current_score']:.1f} ({delta_str}) [{s.get('current_level','')}]")
            return "\n".join(lines)

        return json.dumps(result, default=str)[:4000]
    except Exception:
        return str(result)[:2000]


# ── LLM general-answer fallback (no allow-list restriction) ──────────

def _build_context_summary(get_overview: Callable[[], dict[str, Any]]) -> str:
    """Build a compact text summary of the portfolio for the LLM context window."""
    try:
        ov = get_overview()
    except Exception:
        return "(overview not available)"
    rows = ov.get("suppliers") or []
    if not rows:
        return "(no supplier data loaded)"

    n = len(rows)
    levels: dict[str, int] = {"LOW": 0, "MEDIUM": 0, "HIGH": 0, "CRITICAL": 0}
    score_sum = 0.0
    score_n = 0
    countries: dict[str, int] = {}
    top_by_risk: list[tuple[float, str, str]] = []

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
                    sid = str(r.get("supplier_id") or "")
                    sn = str(r.get("supplier_name") or "")
                    top_by_risk.append((fv, sid, sn))
            except (TypeError, ValueError):
                pass
        c = str(r.get("country") or "").strip()
        if c:
            countries[c] = countries.get(c, 0) + 1

    avg = round(score_sum / score_n, 2) if score_n else None
    top_by_risk.sort(key=lambda x: -x[0])

    lines = [
        f"Portfolio: {n} suppliers. Average overall risk: {avg}.",
        f"Levels: {levels}.",
        f"Countries: {dict(sorted(countries.items(), key=lambda x: -x[1])[:12])}.",
        "Top 10 riskiest suppliers:",
    ]
    for score, sid, name in top_by_risk[:10]:
        lines.append(f"  {sid} ({name}): {score}")

    pillar_avgs: dict[str, list[float]] = {
        "operational": [], "financial": [], "geopolitical": [], "dependency": [],
    }
    pkey = {
        "operational": "performance_risk_score",
        "financial": "financial_risk_score",
        "geopolitical": "geopolitical_risk_score",
        "dependency": "dependency_risk_score",
    }
    for r in rows:
        for label, k in pkey.items():
            v = r.get(k)
            if v is not None:
                try:
                    fv = float(v)
                    if not math.isnan(fv):
                        pillar_avgs[label].append(fv)
                except (TypeError, ValueError):
                    pass
    pa_lines = []
    for label, vals in pillar_avgs.items():
        if vals:
            pa_lines.append(f"  {label}: avg={round(sum(vals)/len(vals), 2)}")
    if pa_lines:
        lines.append("Pillar averages:")
        lines.extend(pa_lines)

    critical_sups = [r for r in rows if str(r.get("overall_risk_level") or "").upper() == "CRITICAL"]
    if critical_sups:
        lines.append(f"CRITICAL suppliers ({len(critical_sups)}):")
        for r in critical_sups[:8]:
            sid = r.get("supplier_id")
            sn = r.get("supplier_name")
            sc = r.get("overall_risk_score")
            lines.append(f"  {sid} ({sn}): {sc}")

    return "\n".join(lines)


def _answer_with_llm_general(
    message: str,
    get_overview: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Answer any question using the LLM with portfolio context — no allow-list."""
    if not azure_llm.llm_configured():
        return {
            "error": "no_matching_query",
            "hint": (
                "Azure OpenAI is not configured. Without LLM, the assistant can only answer "
                "structured queries (alerts, portfolio summary, trends, sub-score rankings). "
                "Configure AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_API_KEY in .env to enable free-form answers."
            ),
            "allowed_queries": sorted(metrics_api.ALLOWED_QUERIES),
        }

    context = _build_context_summary(get_overview)
    system = (
        "You are a supply-chain risk analytics assistant. Answer the user's question using ONLY the portfolio "
        "data below. Be specific, cite supplier IDs and scores. If the data doesn't contain the answer, say so.\n\n"
        f"--- PORTFOLIO DATA ---\n{context}\n--- END ---"
    )
    try:
        answer = azure_llm.chat_completion(system, message.strip()[:3000])
        return {
            "query": "llm_general",
            "params": {},
            "summary_text": answer,
            "source": "llm_general",
        }
    except Exception as e:
        logger.exception("LLM general answer failed")
        return {"error": f"LLM error: {e}", "source": "llm_general"}
