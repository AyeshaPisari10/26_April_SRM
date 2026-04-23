"""
Regional ordering + minimum alternate count when BOM overlap is thin or risk cap removes everyone.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Macro regions for “nearest region” ordering (not geography-precise; good enough for UI ranking).
REGION_BY_COUNTRY: dict[str, str] = {
    "CHINA": "GREATER_CHINA",
    "TAIWAN": "GREATER_CHINA",
    "VIETNAM": "ASEAN",
    "THAILAND": "ASEAN",
    "INDONESIA": "ASEAN",
    "MALAYSIA": "ASEAN",
    "PHILIPPINES": "ASEAN",
    "KOREA": "NORTHEAST_ASIA",
    "JAPAN": "NORTHEAST_ASIA",
    "TR1": "NORTHEAST_ASIA",
    "INDIA": "SOUTH_ASIA",
    "USA": "AMERICAS",
    "BRAZIL": "AMERICAS",
    "MEXICO": "AMERICAS",
    "UK": "EUROPE",
    "SWEDEN": "EUROPE",
}

# Pairs of regions considered “adjacent” for tie-break ordering after same-region.
REGION_NEIGHBORS: set[tuple[str, str]] = {
    ("ASEAN", "GREATER_CHINA"),
    ("ASEAN", "SOUTH_ASIA"),
    ("GREATER_CHINA", "NORTHEAST_ASIA"),
    ("NORTHEAST_ASIA", "AMERICAS"),
    ("EUROPE", "AMERICAS"),
    ("EUROPE", "SOUTH_ASIA"),
    ("SOUTH_ASIA", "ASEAN"),
}


def _norm_country(c: str) -> str:
    return str(c or "").strip().upper()


def country_region(country: str) -> str:
    c = _norm_country(country)
    if not c or c == "UNKNOWN":
        return "OTHER"
    if c in REGION_BY_COUNTRY:
        return REGION_BY_COUNTRY[c]
    # Light heuristics for messy labels
    if "CHINA" in c or c in ("CN", "PRC"):
        return "GREATER_CHINA"
    if "VIET" in c or c in ("VN",):
        return "ASEAN"
    if "INDONES" in c or c in ("ID",):
        return "ASEAN"
    if "KOREA" in c or "JAPAN" in c or c in ("JP", "KR"):
        return "NORTHEAST_ASIA"
    if "INDIA" in c or c == "IN":
        return "SOUTH_ASIA"
    if "USA" in c or "UNITED STATES" in c or c in ("US", "U.S."):
        return "AMERICAS"
    if "BRAZIL" in c or c == "BR":
        return "AMERICAS"
    if "UK" in c or "BRITAIN" in c or "UNITED KINGDOM" in c:
        return "EUROPE"
    if "SWEDEN" in c or c == "SE":
        return "EUROPE"
    return "OTHER"


def region_distance(focal_region: str, alt_region: str) -> int:
    if focal_region == alt_region:
        return 0
    if focal_region == "OTHER" or alt_region == "OTHER":
        return 2
    a, b = focal_region, alt_region
    if (a, b) in REGION_NEIGHBORS or (b, a) in REGION_NEIGHBORS:
        return 1
    return 2


def _ov(row: dict[str, Any] | None) -> float:
    if not row:
        return 999.0
    v = row.get("overall_risk_score")
    try:
        return float(v) if v is not None else 999.0
    except (TypeError, ValueError):
        return 999.0


def supplement_alternates_min_count(
    *,
    focal_supplier_id: str,
    focal_country: str,
    materials: list[str],
    raw_alternates: list[dict[str, Any]],
    filtered_in_cap: list[dict[str, Any]],
    overview_by_id: dict[str, dict[str, Any]],
    max_overall: float,
    min_count: int,
    dropped_ids: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Returns (merged_filtered, supplement_meta_rows) where supplement_meta_rows describes added rows.
    Each supplemented dict may include alternate_match_type and risk_cap_relaxed.
    """
    sid = str(focal_supplier_id).strip()
    if min_count <= 0:
        return list(filtered_in_cap), []
    out = [dict(x) for x in filtered_in_cap]
    have = {str(x.get("supplier_id") or "").strip() for x in out}
    focal_reg = country_region(focal_country)
    meta: list[dict[str, Any]] = []

    def sort_key(row: dict[str, Any]) -> tuple[int, int, float, str]:
        aid = str(row.get("supplier_id") or "").strip()
        alt_c = str((overview_by_id.get(aid) or {}).get("country") or row.get("country") or "")
        d = region_distance(focal_reg, country_region(alt_c))
        shared = -int(row.get("shared_material_count") or 0)
        ov = _ov(overview_by_id.get(aid))
        return (d, shared, ov, aid)

    # 1) Re-admit same-material alternates that were dropped only for risk cap (prefer nearer region, lower risk).
    if len(out) < min_count and raw_alternates:
        candidates = [dict(x) for x in raw_alternates if str(x.get("supplier_id") or "").strip() not in have]
        candidates.sort(key=sort_key)
        for row in candidates:
            aid = str(row.get("supplier_id") or "").strip()
            if not aid or aid == sid:
                continue
            ov = _ov(overview_by_id.get(aid))
            if ov <= max_overall:
                continue
            if len(out) >= min_count:
                break
            copy = dict(row)
            copy["alternate_match_type"] = "material_overlap_relaxed_risk"
            copy["risk_cap_relaxed"] = True
            copy["batch_overall_risk_score"] = ov if ov < 900 else None
            out.append(copy)
            have.add(aid)
            meta.append({"supplier_id": aid, "reason": "relaxed_risk_cap", "overall_risk_score": ov})

    # 2) Portfolio fallbacks: no shared material in row — still show diversification options.
    if len(out) < min_count:
        pool: list[dict[str, Any]] = []
        for aid, row in overview_by_id.items():
            a = str(aid).strip()
            if not a or a == sid or a in have:
                continue
            ov = _ov(row)
            pool.append(
                {
                    "supplier_id": a,
                    "supplier_name": str(row.get("supplier_name") or ""),
                    "country": str(row.get("country") or ""),
                    "shared_material_count": 0,
                    "shared_material_codes": [],
                    "alternate_match_type": "portfolio_supplement",
                    "alternate_inclusion_reason": (
                        "No shared materials with this focal supplier. Shown as a diversification option: suppliers are "
                        "ordered by macro-region proximity to the focal, then by overall risk, to fill the minimum "
                        "alternate list when BOM overlap is thin."
                    ),
                    "risk_cap_relaxed": ov > max_overall,
                    "batch_overall_risk_score": ov if ov < 900 else None,
                }
            )
        pool.sort(key=sort_key)
        for row in pool:
            if len(out) >= min_count:
                break
            aid = str(row.get("supplier_id") or "").strip()
            if aid in have:
                continue
            out.append(dict(row))
            have.add(aid)
            meta.append({"supplier_id": aid, "reason": "portfolio_supplement"})

    if len(out) < min_count:
        logger.warning(
            "alternate min_count=%s still short for focal=%s (have=%s dropped_sample=%s)",
            min_count,
            sid,
            len(out),
            list(dropped_ids)[:8],
        )
    return out, meta
