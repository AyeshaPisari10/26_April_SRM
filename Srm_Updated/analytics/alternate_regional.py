"""
Proximity fallbacks when supplier_material has no exact overlap with other suppliers:

1. Similar material (same material_class as focal’s materials, from material_master).
2. Regional / MCO tiers: same country → same vendor_mco → same macro-region (when not OTHER).

Used only after material-only discovery returns an empty alternate list.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import pandas as pd

# Broad buckets for “near region” when country differs (extend as master data grows).
MACRO_REGION_BY_COUNTRY: dict[str, str] = {
    "INDONESIA": "SEA",
    "VIETNAM": "SEA",
    "THAILAND": "SEA",
    "MALAYSIA": "SEA",
    "PHILIPPINES": "SEA",
    "MYANMAR": "SEA",
    "CAMBODIA": "SEA",
    "LAOS": "SEA",
    "SINGAPORE": "SEA",
    "BRUNEI": "SEA",
    "CHINA": "E_ASIA",
    "TAIWAN": "E_ASIA",
    "JAPAN": "E_ASIA",
    "KOREA": "E_ASIA",
    "HONG KONG": "E_ASIA",
    "INDIA": "S_ASIA",
    "PAKISTAN": "S_ASIA",
    "BANGLADESH": "S_ASIA",
    "SRI LANKA": "S_ASIA",
    "USA": "NA",
    "CANADA": "NA",
    "MEXICO": "NA",
    "UK": "EUROPE",
    "SWEDEN": "EUROPE",
    "GERMANY": "EUROPE",
    "FRANCE": "EUROPE",
    "ITALY": "EUROPE",
    "SPAIN": "EUROPE",
    "NETHERLANDS": "EUROPE",
    "POLAND": "EUROPE",
    "BRAZIL": "LATAM",
    "ARGENTINA": "LATAM",
    "AUSTRALIA": "OCEANIA",
    "NEW ZEALAND": "OCEANIA",
    "TURKEY": "MENA",
}


def _norm_country(c: Any) -> str:
    return str(c or "").strip().upper()


def macro_region_for_country(country: str) -> str:
    c = _norm_country(country)
    if not c or c == "UNKNOWN":
        return "OTHER"
    return MACRO_REGION_BY_COUNTRY.get(c, "OTHER")


def build_similar_class_alternates(
    supplier_material: pd.DataFrame,
    material_master: pd.DataFrame,
    focal_supplier_id: str,
    focal_material_codes: list[str],
    *,
    pool_cap: int,
    response_limit: int,
) -> tuple[list[dict[str, Any]], str]:
    """
    Suppliers that carry materials in the same material_class as the focal’s materials (not exact code match).
    """
    sid = str(focal_supplier_id).strip()
    codes = [str(c).strip() for c in (focal_material_codes or []) if str(c).strip()]
    if not codes:
        return [], ""

    mm = material_master.copy()
    mm["material_code"] = mm["material_code"].astype(str).str.strip()
    focal_rows = mm[mm["material_code"].isin(codes)]
    focal_classes = (
        focal_rows["material_class"].dropna().astype(str).str.strip()
    )
    class_set = {c for c in focal_classes.unique().tolist() if c and str(c).upper() not in ("NAN", "NONE")}
    if not class_set:
        return [], ""

    class_codes = mm[mm["material_class"].astype(str).str.strip().isin(class_set)]["material_code"].astype(str).unique().tolist()
    sm = supplier_material
    alt_df = sm[sm["material_code"].astype(str).str.strip().isin(class_codes)]
    alt_df = alt_df[alt_df["supplier_id"].astype(str).str.strip() != sid]
    if alt_df.empty:
        return [], ""

    focal_code_set = set(codes)
    share: dict[str, set[str]] = defaultdict(set)
    meta: dict[str, dict[str, str]] = {}
    for _, r in alt_df.iterrows():
        oid = str(r["supplier_id"]).strip()
        mc = str(r["material_code"]).strip()
        share[oid].add(mc)
        if oid not in meta:
            meta[oid] = {
                "supplier_name": str(r.get("supplier_name", "")),
                "country": str(r.get("country", "")),
            }

    def sort_key(item: tuple[str, set[str]]) -> tuple[int, int, str]:
        oid, mset = item
        exact = len(focal_code_set & mset)
        return (-len(mset), -exact, oid)

    sorted_pairs = sorted(share.items(), key=sort_key)
    pool = sorted_pairs[:pool_cap]
    take = pool[: min(response_limit, len(pool))]
    rows: list[dict[str, Any]] = []
    for oid, mset in take:
        m = meta.get(oid, {})
        exact = focal_code_set & mset
        rows.append(
            {
                "supplier_id": oid,
                "supplier_name": m.get("supplier_name", ""),
                "country": m.get("country", ""),
                "shared_material_count": len(exact),
                "shared_material_codes": sorted(exact)[:30],
                "similar_material_code_count": len(mset),
                "alternate_discovery_tier": "similar_material_class",
            }
        )
    preview = ", ".join(sorted(class_set)[:4])
    note = (
        f"Similar material category (class: {preview}). "
        "SKUs differ from the focal — validate specifications before sourcing."
    )
    return rows, note


def merge_proximity_fallback_rows(
    similar_rows: list[dict[str, Any]],
    regional_rows: list[dict[str, Any]],
    *,
    response_limit: int,
) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for row in similar_rows + regional_rows:
        sid = str(row.get("supplier_id") or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        out.append(dict(row))
        if len(out) >= response_limit:
            break
    return out


def build_regional_alternates(
    supplier_master: pd.DataFrame,
    focal_supplier_id: str,
    *,
    pool_cap: int,
    response_limit: int,
) -> tuple[list[dict[str, Any]], str]:
    """
    Return alternate rows with shared_material_count=0 and alternate_discovery_tier set.
    """
    sid = str(focal_supplier_id).strip()
    sm = supplier_master
    row = sm[sm["supplier_id"].astype(str).str.strip() == sid]
    if row.empty:
        return [], "Regional fallback skipped: focal supplier not in supplier master."

    r0 = row.iloc[0]
    fc = _norm_country(r0.get("country"))
    fmco = str(r0.get("vendor_mco") or "").strip().upper()
    bad_mco = fmco in {"", "UNK", "0", "NAN"}
    fregion = macro_region_for_country(fc)

    seen: set[str] = {sid}
    out_rows: list[dict[str, Any]] = []

    def append_from_mask(tier: str, mask: pd.Series) -> None:
        if len(out_rows) >= pool_cap:
            return
        sub = sm.loc[mask].copy()
        for _, rr in sub.sort_values("supplier_id").iterrows():
            if len(out_rows) >= pool_cap:
                return
            oid = str(rr["supplier_id"]).strip()
            if not oid or oid in seen:
                continue
            seen.add(oid)
            out_rows.append(
                {
                    "supplier_id": oid,
                    "supplier_name": str(rr.get("supplier_name", "")),
                    "country": str(rr.get("country", "")),
                    "shared_material_count": 0,
                    "shared_material_codes": [],
                    "alternate_discovery_tier": tier,
                }
            )

    id_ne_focal = sm["supplier_id"].astype(str).str.strip().ne(sid)
    if fc and fc != "UNKNOWN":
        append_from_mask("same_country", id_ne_focal & (sm["country"].map(_norm_country) == fc))

    if not bad_mco:
        append_from_mask(
            "same_vendor_mco",
            id_ne_focal
            & sm["vendor_mco"].astype(str).str.strip().str.upper().eq(fmco)
            & ~sm["supplier_id"].astype(str).str.strip().isin(seen),
        )

    if fregion != "OTHER":
        reg_series = sm["country"].map(macro_region_for_country)
        append_from_mask(
            "same_macro_region",
            id_ne_focal & (reg_series == fregion) & ~sm["supplier_id"].astype(str).str.strip().isin(seen),
        )

    take = min(response_limit, len(out_rows))
    sliced = out_rows[:take]

    if not sliced:
        note = (
            "No material overlap in supplier_material for this request, and no other suppliers matched "
            f"same-country / MCO / macro-region proximity (focal country: {fc or 'unknown'})."
        )
    else:
        tiers_used = sorted({str(r.get("alternate_discovery_tier") or "") for r in sliced})
        note = (
            "Regional / vendor_mco proximity candidates "
            f"({', '.join(tiers_used)}). Verify logistics fit before sourcing."
        )
    return sliced, note
