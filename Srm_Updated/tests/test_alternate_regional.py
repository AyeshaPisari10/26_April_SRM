from __future__ import annotations

import pandas as pd

from analytics.alternate_regional import (
    build_regional_alternates,
    build_similar_class_alternates,
    macro_region_for_country,
    merge_proximity_fallback_rows,
)


def test_macro_region_for_country():
    assert macro_region_for_country("INDONESIA") == "SEA"
    assert macro_region_for_country("korea") == "E_ASIA"
    assert macro_region_for_country("") == "OTHER"


def test_build_regional_alternates_tiers():
    sm = pd.DataFrame(
        [
            {"supplier_id": "V001", "supplier_name": "Focal", "country": "INDONESIA", "vendor_mco": "ID"},
            {"supplier_id": "V002", "supplier_name": "Peer ID", "country": "INDONESIA", "vendor_mco": "ID"},
            {"supplier_id": "V003", "supplier_name": "China", "country": "CHINA", "vendor_mco": "CN"},
            {"supplier_id": "V004", "supplier_name": "Viet peer", "country": "VIETNAM", "vendor_mco": "VN"},
        ]
    )
    rows, note = build_regional_alternates(sm, "V001", pool_cap=50, response_limit=10)
    assert len(rows) >= 2
    ids = {r["supplier_id"] for r in rows}
    assert "V002" in ids
    assert "V004" in ids
    assert all(r["shared_material_count"] == 0 for r in rows)
    assert "same_country" in note or "same_macro_region" in note


def test_build_regional_missing_focal():
    sm = pd.DataFrame([{"supplier_id": "X", "supplier_name": "A", "country": "USA", "vendor_mco": "US"}])
    rows, note = build_regional_alternates(sm, "MISSING", pool_cap=10, response_limit=5)
    assert rows == []
    assert "not in supplier master" in note.lower()


def test_build_similar_class_and_merge():
    mm = pd.DataFrame(
        [
            {"material_code": "M1", "material_class": "Textiles", "material_subclass": "A"},
            {"material_code": "M2", "material_class": "Textiles", "material_subclass": "B"},
            {"material_code": "M9", "material_class": "Metal", "material_subclass": "X"},
        ]
    )
    br = pd.DataFrame(
        [
            {"supplier_id": "F", "material_code": "M1", "supplier_name": "Focal", "country": "INDONESIA"},
            {"supplier_id": "A", "material_code": "M2", "supplier_name": "Alt", "country": "CHINA"},
            {"supplier_id": "B", "material_code": "M9", "supplier_name": "Wrong", "country": "USA"},
        ]
    )
    sim, _ = build_similar_class_alternates(br, mm, "F", ["M1"], pool_cap=20, response_limit=10)
    ids = {r["supplier_id"] for r in sim}
    assert "A" in ids
    assert "B" not in ids
    reg, _ = build_regional_alternates(
        pd.DataFrame(
            [
                {"supplier_id": "F", "supplier_name": "Focal", "country": "INDONESIA", "vendor_mco": "ID"},
                {"supplier_id": "C", "supplier_name": "Same ctry", "country": "INDONESIA", "vendor_mco": "ID"},
            ]
        ),
        "F",
        pool_cap=20,
        response_limit=10,
    )
    merged = merge_proximity_fallback_rows(sim, reg, response_limit=10)
    assert {m["supplier_id"] for m in merged} >= {"A", "C"}
