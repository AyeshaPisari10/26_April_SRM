from __future__ import annotations


def test_warehouse_status(client):
    r = client.get("/api/warehouse/status")
    assert r.status_code == 200
    j = r.get_json()
    assert "configured" in j
    assert "scheme" in j


def test_chat_analytics_alert_counts(client):
    r = client.post(
        "/api/chat/analytics",
        json={"message": "How many alerts by status?", "use_llm_fallback": False},
    )
    assert r.status_code == 200
    j = r.get_json()
    assert j.get("query") == "alert_statistics"
    assert "result" in j
    assert j.get("source") == "rules"
    res = j.get("result") or {}
    assert "open_auto_count" in res
    assert "open_critical_count" in res


def test_chat_analytics_alternate_ranking_usa_without_focal(client):
    r = client.post(
        "/api/chat/analytics",
        json={"message": "alternate supplier ranking for USA supplier", "use_llm_fallback": False},
    )
    assert r.status_code == 200
    j = r.get_json()
    assert j.get("query") == "alternate_ranking_help"
    assert (j.get("result") or {}).get("country_filter") == "USA"


def test_chat_analytics_alerts_and_alternates_combined(client):
    r = client.post(
        "/api/chat/analytics",
        json={
            "message": "How many auto alerts and what alternatives exist for those?",
            "use_llm_fallback": False,
        },
    )
    assert r.status_code == 200
    j = r.get_json()
    assert j.get("query") == "combined_auto_alerts_and_critical_alternates"
    body = j.get("summary_text") or ""
    res = j.get("result") or {}
    assert "Critical suppliers" in body
    pool = res.get("critical_alternate_pool") or {}
    assert int(pool.get("critical_supplier_count") or 0) >= 0
    alerts = res.get("alerts") or {}
    assert "overall_critical_supplier_count" in alerts
    assert int(alerts.get("overall_critical_supplier_count") or 0) == int(pool.get("critical_supplier_count") or 0)


def test_chat_analytics_disaster_alert_geo_subscore(client):
    r = client.post(
        "/api/chat/analytics",
        json={
            "message": (
                "Which suppliers are associated with elevated disaster-alert risk "
                "in the geopolitical pillar?"
            ),
            "use_llm_fallback": False,
        },
    )
    assert r.status_code == 200
    j = r.get_json()
    assert j.get("query") == "supplier_subscore_ranking"
    assert j.get("source") == "rules"
    res = j.get("result") or {}
    assert res.get("component_key") == "disaster_alert_risk"
    assert res.get("component_group") == "geo_components"
    assert isinstance(res.get("suppliers"), list)


def test_chat_analytics_unknown(client):
    r = client.post(
        "/api/chat/analytics",
        json={"message": "drop table users;", "use_llm_fallback": False},
    )
    assert r.status_code == 400
    j = r.get_json()
    assert j.get("error") == "no_matching_query"


def test_alert_decision_returns_extras(client):
    r = client.post("/api/alerts", json={"title": "d1", "alert_type": "MANUAL"})
    assert r.status_code == 201
    aid = r.get_json()["id"]
    r2 = client.post(
        f"/api/alerts/{aid}/decision",
        json={"decision": "accepted", "outcome": "mitigated"},
    )
    assert r2.status_code == 200
    j = r2.get_json()
    assert j.get("ok") is True
    assert "decision" in j
    assert "rag_memo" in j
    assert "warehouse_mirror" in j
