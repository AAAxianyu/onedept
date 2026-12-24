import datetime as dt

from fastapi.testclient import TestClient

from onedept.web.app import create_app


def client(tmp_path, mock_provider):
    return TestClient(create_app(str(tmp_path / "api.db"), provider=mock_provider))


def test_report_followup_close_flow(tmp_path, mock_provider):
    c = client(tmp_path, mock_provider)
    assert c.get("/api/health").json()["provider"] == "mock"
    r = c.post("/api/reports", json={"text": "机械手夹不住了", "reporter": "OP05",
                                     "reported_at": "2027-01-05T02:30:00+08:00", "synthetic": True}).json()
    assert r["status"] == "need_followup"
    r2 = c.post(f"/api/reports/{r['draft_id']}/answer", json={"answer": "一号注塑机"}).json()
    tid = r2["ticket"]["id"]
    assert r2["ticket"]["equipment"] == "IM-01"
    t = c.post(f"/api/tickets/{tid}/close", json={"ended_at": "2027-01-05T03:10:00+08:00", "repairer": "MT03",
                                                  "actor": "MT03"}).json()
    assert t["downtime_min"] == 40.0 and t["status"] == "closed"
    assert c.post(f"/api/tickets/{tid}/close", json={"ended_at": "2027-01-05T03:10:00+08:00", "actor": "MT03"}).status_code == 422


def test_validation_errors_are_422(tmp_path, mock_provider):
    c = client(tmp_path, mock_provider)
    assert c.post("/api/events", json={"kind": "bogus", "ts": "2027-01-05T02:30:00+08:00", "label": "x"}).status_code == 422
    assert c.post("/api/events", json={"kind": "utility_alarm", "asset": "XX", "ts": "2027-01-05T02:30:00+08:00",
                                       "label": "x"}).status_code == 422
    assert c.post("/api/exposure", json={"rows": [{"date": "2027-01-05", "shift": "C", "equipment": "IM-01",
                                                   "run_hours": 9}]}).status_code == 422
    assert c.post("/api/reports", json={"text": ""}).status_code == 422
    ok = c.post("/api/events", json={"kind": "utility_alarm", "asset": "AC-01", "ts": "2027-01-05T02:30:00+08:00",
                                     "label": "供气压力低报警", "synthetic": True})
    assert ok.status_code == 200 and ok.json()["id"] == "V0001"


def test_calls_panel_has_no_text(tmp_path, mock_provider):
    c = client(tmp_path, mock_provider)
    c.post("/api/reports", json={"text": "三号注塑机液压漏油，停了", "reporter": "OP06",
                                 "reported_at": "2027-01-05T02:30:00+08:00"})
    calls = c.get("/api/calls/recent").json()
    assert calls and all("漏油" not in str(x) for x in calls)
    assert {"model", "request_id", "cost_cny", "latency_ms"} <= set(calls[-1])


def test_settings_price(tmp_path, mock_provider):
    c = client(tmp_path, mock_provider)
    assert c.post("/api/settings", json={"price_per_downtime_hour": 800}).json()["price_per_downtime_hour"] == 800
