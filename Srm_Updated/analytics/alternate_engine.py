"""
Full alternate-supplier pipeline: material overlap → risk ceiling → batch rank → live enrich (capped) → blended score.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from analytics import alternate_fallback, alternate_ranking, srm_store
from analytics.risk_api import RiskEngine

logger = logging.getLogger(__name__)


def _f(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _inv_overall(score: float | None) -> float:
    if score is None:
        return 0.35
    s = max(0.0, min(100.0, float(score)))
    return (100.0 - s) / 100.0


def heuristic_alternate_confidence_0_100(focal_score: Any, alt_row: dict[str, Any]) -> int:
    """0–100 fit/confidence for an alternate vs focal (rank blend, shared materials, risk delta)."""
    try:
        fs = float(focal_score) if focal_score is not None else 50.0
    except (TypeError, ValueError):
        fs = 50.0
    rank = float(alt_row.get("pipeline_final_score") or alt_row.get("rank_score") or 0.0)
    shared = int(alt_row.get("shared_material_count") or 0)
    live = (alt_row.get("live_risk") or {}) if isinstance(alt_row.get("live_risk"), dict) else {}
    try:
        alt_ov = float(live.get("overall_risk_score")) if live.get("overall_risk_score") is not None else None
    except (TypeError, ValueError):
        alt_ov = None
    if alt_ov is None:
        try:
            alt_ov = (
                float(alt_row.get("batch_overall_risk_score"))
                if alt_row.get("batch_overall_risk_score") is not None
                else None
            )
        except (TypeError, ValueError):
            alt_ov = None
    base = int(round(40 + 55 * min(1.0, max(0.0, rank)) + min(15, shared * 2)))
    if alt_ov is not None and fs > alt_ov:
        base = min(100, base + 8)
    return max(0, min(100, base))


def evaluate_alternates_full_pipeline(
    engine: RiskEngine,
    srm_root: Path,
    focal_supplier_id: str,
    *,
    material_code: str | None,
    limit: int,
    overview_by_id: dict[str, dict[str, Any]],
    overall_risk_max: float | None = None,
    live_cap: int | None = None,
    batch_weight: float | None = None,
) -> dict[str, Any]:
    """
    Steps: same materials → drop high overall (batch) → rank → live pull top N → blend scores.
    """
    sid = str(focal_supplier_id).strip()
    max_overall = overall_risk_max
    if max_overall is None:
        try:
            max_overall = float(os.environ.get("SRM_ALT_OVERALL_MAX", "72") or 72)
        except ValueError:
            max_overall = 72.0
    mode = (os.environ.get("SRM_ALTERNATE_LIVE_MODE", "TOP_N") or "TOP_N").strip().upper()
    if mode not in ("ALL", "TOP_N"):
        mode = "TOP_N"
    live_scope = live_cap
    if live_scope is None:
        try:
            live_scope = int(os.environ.get("SRM_ALT_LIVE_CAP", "12") or 12)
        except ValueError:
            live_scope = 12
    # 0 = skip live get_all_risks pulls (used for fast counts); else clamp 1..25
    live_scope = max(0, min(int(live_scope), 25))
    bw = batch_weight
    if bw is None:
        try:
            bw = float(os.environ.get("SRM_ALT_LIVE_BLEND_BATCH", "0.42") or 0.42)
        except ValueError:
            bw = 0.42
    bw = max(0.0, min(1.0, bw))
    lw = 1.0 - bw

    try:
        min_count = int(os.environ.get("SRM_ALT_MIN_COUNT", "2") or 2)
    except ValueError:
        min_count = 2
    min_count = max(1, min_count)
    fetch_lim = max(int(limit), min_count)

    raw = engine.get_alternate_suppliers_with_fallback(sid, material_code=material_code, limit=fetch_lim)
    alts: list[dict[str, Any]] = list(raw.get("alternates") or [])
    materials_considered = list(raw.get("materials_considered") or [])
    discovery_note = raw.get("note")
    focal_row = overview_by_id.get(sid)

    filtered: list[dict[str, Any]] = []
    dropped_risk: list[str] = []
    for a in alts:
        aid = str(a.get("supplier_id") or "").strip()
        row = overview_by_id.get(aid)
        ov = _f((row or {}).get("overall_risk_score"))
        if ov is not None and ov > max_overall:
            dropped_risk.append(aid)
            continue
        filtered.append(dict(a))

    preferred = srm_store.preferred_alternate_ids_for_focal(
        srm_root, sid, limit=80, material_code=material_code
    )
    ranked = alternate_ranking.rank_alternates(
        srm_root, sid, focal_row, filtered, overview_by_id, user_preferred_alternate_ids=preferred
    )

    live_n = len(ranked) if mode == "ALL" else min(live_scope, len(ranked))
    head, tail = ranked[:live_n], ranked[live_n:]

    enriched: list[dict[str, Any]] = []
    for item in head:
        aid = str(item.get("supplier_id") or "").strip()
        copy = dict(item)
        live: dict[str, Any] | None = None
        try:
            live = engine.get_all_risks(aid)
        except Exception:
            logger.exception("alternate live fetch failed for %s", aid)
            copy["live_risk"] = {"error": "fetch_failed"}
        else:
            copy["live_risk"] = live
        batch_rank = float(copy.get("rank_score") or 0.0)
        live_ov = _f((live or {}).get("overall_risk_score")) if live else None
        live_term = _inv_overall(live_ov)
        final = round(bw * batch_rank + lw * live_term, 4)
        copy["pipeline_final_score"] = final
        copy["pipeline_score_breakdown"] = {
            "batch_rank_score": batch_rank,
            "live_inverse_overall": round(live_term, 4),
            "batch_weight": bw,
            "live_weight": lw,
        }
        enriched.append(copy)

    for item in tail:
        copy = dict(item)
        copy["pipeline_final_score"] = float(copy.get("rank_score") or 0.0)
        copy["pipeline_score_breakdown"] = {"batch_only": True}
        enriched.append(copy)

    enriched.sort(
        key=lambda x: (
            -float(x.get("pipeline_final_score") or 0),
            -(x.get("shared_material_count") or 0),
            str(x.get("supplier_id") or ""),
        )
    )
    enriched = alternate_fallback.supplement_pipeline_alternates(
        engine,
        sid,
        material_code,
        enriched,
        overview_by_id,
        min_display=min_count,
        max_extra=512,
    )
    response_cap = max(int(limit), min_count)
    enriched = enriched[:response_cap]
    for i, row in enumerate(enriched):
        row["pipeline_rank_index"] = i + 1

    return {
        "focal_supplier_id": sid,
        "material_code": material_code,
        "materials_considered": materials_considered,
        "discovery_note": discovery_note,
        "params": {
            "overall_risk_max": max_overall,
            "live_cap": live_scope,
            "live_mode": mode,
            "batch_weight": bw,
            "live_weight": lw,
            "min_alternates_floor": min_count,
            "response_cap": response_cap,
        },
        "counts": {
            "raw_alternates": len(alts),
            "after_risk_filter": len(filtered),
            "dropped_high_risk": len(dropped_risk),
        },
        "dropped_supplier_ids_sample": dropped_risk[:30],
        "alternates": enriched,
    }


def _comparison_payload(rows: list[dict[str, Any]], overview_by_id: dict[str, dict[str, Any]]) -> dict[str, Any]:
    comp: dict[str, Any] = {}
    for r in rows:
        sid = str(r.get("supplier_id") or "").strip()
        if not sid:
            continue
        ov = overview_by_id.get(sid) or {}
        comp[sid] = {
            "pipeline_final_score": r.get("pipeline_final_score"),
            "pipeline_rank_index": r.get("pipeline_rank_index"),
            "rank_score": r.get("rank_score"),
            "shared_material_count": r.get("shared_material_count"),
            "pipeline_score_breakdown": r.get("pipeline_score_breakdown"),
            "batch_overall_risk_score": ov.get("overall_risk_score"),
            "batch_overall_risk_level": ov.get("overall_risk_level"),
            "live_overall_risk_score": (r.get("live_risk") or {}).get("overall_risk_score")
            if isinstance(r.get("live_risk"), dict)
            else None,
        }
    return comp


def explain_alternates_agent(
    top_rows: list[dict[str, Any]],
    focal_id: str,
    *,
    overview_by_id: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """LLM narrative grounded in structured per-supplier comparison only."""
    from analytics import azure_llm

    if not azure_llm.llm_configured() or not top_rows:
        return None
    has_pipeline = any(r.get("pipeline_final_score") is not None for r in top_rows)
    if has_pipeline:
        sorted_rows = sorted(
            top_rows,
            key=lambda x: (-float(x.get("pipeline_final_score") or 0), str(x.get("supplier_id") or "")),
        )
    else:
        sorted_rows = sorted(
            top_rows,
            key=lambda x: (-float(x.get("rank_score") or 0), str(x.get("supplier_id") or "")),
        )
    selected = str(sorted_rows[0].get("supplier_id") or "").strip()
    if not selected:
        return None
    take = sorted_rows[:6]
    ob = overview_by_id or {}
    comparison = _comparison_payload(take, ob)
    try:
        return azure_llm.alternates_reasoning_agent(focal_id, selected, comparison)
    except Exception:
        logger.exception("explain_alternates_agent failed")
        return None
