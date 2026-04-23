"""
When the ranked alternate list is short, add extra candidates from the same material-overlap
discovery pool, then from lowest-risk portfolio suppliers, so the UI still has rows to review.
Marked with alternate_inclusion_reason (plain language for tooltips).
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def _safe_float(x: Any) -> float | None:
    if x is None:
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _portfolio_supplement_reason(
    focal_id: str,
    alt_row: dict[str, Any],
    overview_by_id: dict[str, dict[str, Any]],
) -> str:
    """Human-readable reason for a discovery-pool supplement row (tooltip + audit)."""
    focal = str(focal_id).strip()
    focal_ov = overview_by_id.get(focal) or {}
    alt_id = str(alt_row.get("supplier_id") or "").strip()
    alt_ov = overview_by_id.get(alt_id) or {}
    fc = str(focal_ov.get("country") or "").strip() or "unknown region"
    ac = str(alt_ov.get("country") or "").strip() or "unknown region"
    shared = int(alt_row.get("shared_material_count") or 0)
    fsc = _safe_float(focal_ov.get("overall_risk_score"))
    asc = _safe_float(alt_ov.get("overall_risk_score"))

    parts: list[str] = []
    if shared > 0:
        parts.append(
            f"Shares {shared} material code(s) with the focal supplier in the PO-backed overlap pool"
        )
    else:
        parts.append(
            "From the wider discovery list with no material overlap in this extract—helps reach the minimum alternates count"
        )
    if ac.lower() != fc.lower() and ac != "unknown region":
        parts.append(f"Geographic diversification (alternate in {ac}, focal in {fc})")
    elif ac.lower() == fc.lower() and fc != "unknown region":
        parts.append(f"Same country as focal ({fc})—shown for coverage; compare scores before deciding")
    if fsc is not None and asc is not None:
        if asc < fsc - 0.05:
            parts.append(
                f"Lower batch overall risk than focal ({asc:.1f} vs {fsc:.1f}); better-fit alternates stay higher in the list"
            )
        elif asc > fsc + 0.05:
            parts.append(
                f"Higher batch overall risk than focal ({asc:.1f} vs {fsc:.1f})—treat as secondary until qualified"
            )
        else:
            parts.append(f"Similar batch overall risk to focal (~{asc:.1f})")
    return ". ".join(parts) + "."


def _portfolio_low_risk_fill(
    enriched: list[dict[str, Any]],
    overview_by_id: dict[str, dict[str, Any]],
    focal_id: str,
    *,
    min_display: int,
    max_extra: int,
) -> list[dict[str, Any]]:
    if len(enriched) >= min_display:
        return enriched
    focal = str(focal_id).strip()
    focal_ov = overview_by_id.get(focal) or {}
    f_country = str(focal_ov.get("country") or "").strip() or "unknown region"
    have = {str(x.get("supplier_id") or "").strip() for x in enriched if x.get("supplier_id")}
    have.add(focal)
    added = 0

    def score_key(aid: str) -> float:
        ov = overview_by_id.get(aid) or {}
        s = ov.get("overall_risk_score")
        if s is None:
            return 999.0
        try:
            return float(s)
        except (TypeError, ValueError):
            return 999.0

    candidates = [
        str(aid).strip()
        for aid in overview_by_id.keys()
        if str(aid).strip() and str(aid).strip() not in have
    ]
    candidates.sort(key=score_key)

    for aid in candidates:
        if len(enriched) >= min_display or added >= max_extra:
            break
        ov = overview_by_id.get(aid) or {}
        sk = score_key(aid)
        inv = max(0.0, min(1.0, (100.0 - sk) / 100.0)) if sk < 900 else 0.35
        ac = str(ov.get("country") or "").strip() or "unknown region"
        asc = _safe_float(ov.get("overall_risk_score"))
        risk_txt = f"Overall risk score ~{asc:.1f}" if asc is not None else "Overall risk from batch overview"
        region_txt = (
            f"Region {ac} (different from focal {f_country})" if ac.lower() != f_country.lower() else f"Same region as focal ({ac})"
        )
        reason = (
            f"Portfolio low-risk fallback: {risk_txt}, picked among the lowest-risk suppliers in the portfolio when "
            f"material-overlap alternates were not enough to reach {min_display} options. {region_txt}."
        )
        copy: dict[str, Any] = {
            "supplier_id": aid,
            "supplier_name": ov.get("supplier_name", ""),
            "country": ov.get("country", ""),
            "shared_material_count": 0,
            "rank_score": round(inv, 4),
            "alternate_inclusion_reason": reason,
            "pipeline_final_score": round(inv, 4),
            "pipeline_score_breakdown": {"portfolio_low_risk_fallback": True},
        }
        if ov.get("overall_risk_score") is not None:
            copy["batch_overall_risk_score"] = ov.get("overall_risk_score")
        enriched.append(copy)
        have.add(aid)
        added += 1

    enriched.sort(
        key=lambda x: (
            -float(x.get("pipeline_final_score") or 0),
            -(x.get("shared_material_count") or 0),
            str(x.get("supplier_id") or ""),
        )
    )
    return enriched


def supplement_pipeline_alternates(
    engine: Any,
    focal_id: str,
    material_code: str | None,
    enriched: list[dict[str, Any]],
    overview_by_id: dict[str, dict[str, Any]],
    *,
    min_display: int = 2,
    max_extra: int = 512,
) -> list[dict[str, Any]]:
    """Append non-duplicate rows from get_alternate_suppliers until min_display or cap."""
    if len(enriched) >= min_display:
        return enriched

    focal = str(focal_id).strip()
    have = {str(x.get("supplier_id") or "").strip() for x in enriched if x.get("supplier_id")}
    have.add(focal)

    try:
        raw = engine.get_alternate_suppliers_with_fallback(focal, material_code=material_code, limit=200)
    except Exception:
        logger.exception("alternate_fallback: discovery failed for %s", focal)
        raw = {"alternates": []}

    added = 0
    for a in raw.get("alternates") or []:
        if len(enriched) >= min_display or added >= max_extra:
            break
        aid = str(a.get("supplier_id") or "").strip()
        if not aid or aid in have:
            continue
        copy = dict(a)
        copy["alternate_inclusion_reason"] = _portfolio_supplement_reason(focal, copy, overview_by_id)
        copy["pipeline_final_score"] = float(copy.get("rank_score") or 0.0) * 0.85
        copy["pipeline_score_breakdown"] = {"portfolio_supplement": True}
        ov = overview_by_id.get(aid) or {}
        if ov.get("overall_risk_score") is not None:
            copy["batch_overall_risk_score"] = ov.get("overall_risk_score")
        enriched.append(copy)
        have.add(aid)
        added += 1

    enriched = _portfolio_low_risk_fill(
        enriched,
        overview_by_id,
        focal,
        min_display=min_display,
        max_extra=max_extra,
    )

    enriched.sort(
        key=lambda x: (
            -float(x.get("pipeline_final_score") or 0),
            -(x.get("shared_material_count") or 0),
            str(x.get("supplier_id") or ""),
        )
    )
    return enriched
