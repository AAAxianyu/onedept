"""侦探、基线、核查回报与假设校验的单测（mock；只证明流程与约束，不作材料）。"""
import json
from pathlib import Path

import pytest

from onedept.contracts.models import NightRecord
from onedept.contracts.validate import load_scene
from onedept.detective import stats as S
from onedept.detective.validate import check_proposals
from onedept.simulator.verify import DEFAULT_PHRASES, matching_root_cause, respond
from onedept.tasks import workflow as wf
from onedept.tasks.workflow import rule_verdict
from onedept.timeline import store

DEV = Path(__file__).resolve().parent.parent
SCENES = DEV / "scenes" / "dev"
UNTIL = "2027-01-06T00:00:00+08:00"


def _ticket(db, fac, eq="IM-01", when="2027-01-05T02:00:00+08:00"):
    return store.create_ticket(db, equipment=eq, component="robot", fault_category="pneumatic", symptom="取件掉了",
                               stopped=True, urgency="high", safety={"hit": False}, reported_at=when, reporter="OP05",
                               text="合成", clues=[], extraction={}, source="sim", synthetic=True, fac=fac)


# ---------------------------------------------------------------- 核查回报

def test_verify_phrases_parse_to_their_verdict():
    for verdict, pool in DEFAULT_PHRASES.items():
        for p in pool:
            assert rule_verdict(p) == verdict, p


def test_verify_noise_rates_follow_scene(fac):
    sc = load_scene(SCENES / "dev-001-night-air.json")
    hit = {"cause_type": "utility", "cause_key": "AC-01", "scope": {"equipment": ["IM-01"]}}
    miss = {"cause_type": "shift", "cause_key": "A", "scope": {"equipment": ["IM-01"]}}
    assert matching_root_cause(sc, hit, fac) == "rc1"
    assert matching_root_cause(sc, miss, fac) is None
    n = 400
    rh = [respond(sc, hit, night=i, fac=fac)["verdict"] for i in range(n)]
    rm = [respond(sc, miss, night=i, fac=fac)["verdict"] for i in range(n)]
    v = sc.verification
    inc = (rh.count("inconclusive") + rm.count("inconclusive")) / (2 * n)
    assert abs(inc - v.inconclusive_prob) < 0.05
    conf_hit = rh.count("confirmed") / n
    assert abs(conf_hit - (1 - v.inconclusive_prob) * v.detect_prob) < 0.07
    conf_miss = rm.count("confirmed") / n
    assert conf_miss < 0.12  # 误证实 ≈ (1 - 0.1) × 0.05
    # 同一输入可复现
    assert respond(sc, hit, night=3, fac=fac) == respond(sc, hit, night=3, fac=fac)


def test_verify_multi_value_never_counts_as_hit(fac):
    sc = load_scene(SCENES / "dev-001-night-air.json")
    stuffed = {"cause_type": "utility", "cause_key": "AC-01、AC-02、CH-01", "scope": {"equipment": ["IM-01"]}}
    assert matching_root_cause(sc, stuffed, fac) is None


# ---------------------------------------------------------------- 假设校验

def test_check_proposals_rules(db, fac):
    t1 = _ticket(db, fac)["id"]
    t2 = _ticket(db, fac, eq="IM-02")["id"]
    late = _ticket(db, fac, when="2027-01-07T02:00:00+08:00")["id"]  # 当晚之后，不可见
    stats = {"S01": {"scope": ["IM-01", "IM-02"], "p_adj": 0.2, "dim": "shift"},
             "S02": {"scope": ["IM-01"], "p_adj": 0.0001, "dim": "after_alarm_30"}}
    props = [
        {"cause_type": "utility", "cause_key": "1号空压机", "scope": {"equipment": ["L1"]}, "evidence_stats": ["S02"],
         "evidence_events": [t1, "T9999", late], "confidence": "high", "recommend_check": True},
        {"cause_type": "operator", "cause_key": "OP01、OP03、OP05", "evidence_stats": ["S01"], "evidence_events": [t1],
         "confidence": "high", "recommend_check": True},
        {"cause_type": "shift", "cause_key": "夜班", "evidence_stats": ["S01"], "evidence_events": [],
         "confidence": "high", "recommend_check": True},
        {"cause_type": "other", "cause_key": "无依据的猜测", "evidence_stats": ["S99"], "evidence_events": [t2],
         "confidence": "low", "recommend_check": False},
        {"cause_type": "environment", "cause_key": "温度", "evidence_stats": ["S01"], "confidence": "low",
         "recommend_check": False},
        {"cause_type": "changeover", "cause_key": "换模", "evidence_stats": ["S01"], "confidence": "low",
         "recommend_check": False},
    ]
    out = check_proposals(props, db=db, until=UNTIL, fac=fac, stats=stats, known_lots=[], refuted=set(),
                          gate_by_stats=True)
    # 原始引用：4 / 2 / 1 / 2 / 1 / 1 = 11，其中有效 2 / 2 / 1 / 1 / 1 / 1 = 8（超限那条的引用也计入原始数）
    assert out.raw_citations == 11 and out.raw_citations_valid == 8
    reasons = [d["reason"] for d in out.drops]
    assert "multi_value" in reasons and "unsupported" in reasons and "over_limit" in reasons
    assert len(out.hypotheses) == 3
    h0 = out.hypotheses[0]
    assert h0["cause_key"] == "AC-01" and h0["evidence_events"] == [t1] and h0["scope"]["equipment"][0] == "IM-01"
    assert h0["confidence"] == "high" and h0["recommend_check"] is True
    h1 = out.hypotheses[1]  # 夜班 → C；p_adj 0.2：降为 low、不建议派核查
    assert h1["cause_key"] == "C" and h1["confidence"] == "low" and h1["recommend_check"] is False
    assert h1["scope"]["equipment"] == ["IM-01", "IM-02"]  # 范围缺省取引用统计的范围


def test_check_proposals_skips_refuted(db, fac):
    t1 = _ticket(db, fac)["id"]
    stats = {"S01": {"scope": ["IM-01"], "p_adj": 0.001, "dim": "shift"}}
    props = [{"cause_type": "shift", "cause_key": "C", "evidence_stats": ["S01"], "evidence_events": [t1],
              "confidence": "medium", "recommend_check": True}]
    out = check_proposals(props, db=db, until=UNTIL, fac=fac, stats=stats, known_lots=[],
                          refuted={("shift", "c")}, gate_by_stats=True)
    assert not out.hypotheses and out.drops[0]["reason"] == "refuted_before"


# ---------------------------------------------------------------- 统计

def test_tarone_counts_only_testable():
    assert S.tarone_m([1.0] * 500 + [1e-6] * 3) <= 10
    assert S.tarone_m([1e-9] * 50) == 50


def test_binom_sf():
    assert S.binom_sf(0, 10, 0.3) == 1.0
    assert abs(S.binom_sf(10, 10, 0.5) - 0.5 ** 10) < 1e-12
    assert abs(S.binom_sf(1, 1, 0.2) - 0.2) < 1e-12


def _client(tmp_path):
    from fastapi.testclient import TestClient

    from onedept.providers.base import get_provider
    from onedept.web.app import create_app
    return TestClient(create_app(str(tmp_path / "n.db"), provider=get_provider("mock", run_id="t")))


def _seed_reports(c, n_days=10):
    import datetime as dt
    base = dt.datetime(2027, 1, 4, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    for d in range(n_days):
        day = (base + dt.timedelta(days=d)).date().isoformat()
        rows = [{"date": day, "shift": s, "equipment": e, "run_hours": 7.0, "operator": None}
                for s in ("A", "B", "C") for e in ("IM-01", "IM-02", "PR-01")]
        assert c.post("/api/exposure", json={"rows": rows, "source": "sim", "synthetic": True}).status_code == 200
        for h in (2, 3):  # 夜班气动故障集中
            t = (base + dt.timedelta(days=d, hours=h)).isoformat()
            r = c.post("/api/reports", json={"text": "1号注塑机机械手夹不住，掉件了，机器停了", "reporter": "OP05",
                                             "reported_at": t, "source": "sim", "synthetic": True})
            assert r.status_code == 200


def test_nightly_endpoint_all_systems(tmp_path):
    c = _client(tmp_path)
    _seed_reports(c)
    for s in ("detective", "b1", "b2", "b3"):
        r = c.post("/api/nightly/run", json={"system": s, "night_date": "2027-01-13", "scene_id": "x", "night": 9})
        assert r.status_code == 200, r.text
        rec = NightRecord.model_validate(r.json()["record"])
        assert len(rec.hypotheses) <= 3
        for h in rec.hypotheses:
            for rid in h.evidence_events:
                t = c.get(f"/api/tickets/{rid}") if rid.startswith("T") else None
                assert t is None or (t.status_code == 200 and t.json()["reported_at"] < "2027-01-14T00:00:00+08:00")
    # 同一晚同一系统再跑：超出每晚 3 条的上限就被拒（代码强制）
    hs = c.get("/api/hypotheses", params={"system": "b1", "night_date": "2027-01-13"}).json()
    if len(hs) == 3:
        r = c.post("/api/nightly/run", json={"system": "b1", "night_date": "2027-01-13"})
        assert r.status_code == 422
    cand = c.get("/api/nightly/candidates", params={"night_date": "2027-01-13"}).json()
    assert cand["n_tests"] >= 1 and isinstance(cand["candidates"], list)


def test_detective_moves_on_after_refutation(tmp_path):
    c = _client(tmp_path)
    _seed_reports(c)
    r1 = c.post("/api/nightly/run", json={"system": "detective", "night_date": "2027-01-12"}).json()["record"]
    if not r1["hypotheses"]:
        pytest.skip("开发数据未产生假设")
    top = r1["hypotheses"][0]
    k = c.post(f"/api/hypotheses/{top['hyp_id']}/tasks", json={"what": "现场核查", "actor": "detective"}).json()
    c.post(f"/api/tasks/{k['id']}/assign", json={"assignee": "MT01", "actor": "EQ01"})
    c.post(f"/api/tasks/{k['id']}/result", json={"result_text": "查过了，没发现问题，一切正常。", "result_by": "MT01"})
    v = c.post(f"/api/tasks/{k['id']}/verdict", json={"verdict": "refuted", "actor": "EQ01"}).json()
    assert v["verdict"] == "refuted"
    r2 = c.post("/api/nightly/run", json={"system": "detective", "night_date": "2027-01-13"}).json()["record"]
    keys2 = {(h["cause_type"], h["cause_key"]) for h in r2["hypotheses"]}
    assert (top["cause_type"], top["cause_key"]) not in keys2
    # b3 不受侦探的核查结论影响（各系统分开记录）
    r3 = c.post("/api/nightly/run", json={"system": "b3", "night_date": "2027-01-13"}).json()["record"]
    assert all(h["hyp_id"] for h in r3["hypotheses"])


# ---------------------------------------------------------------- D-011：cause_key 单一取值、证伪后重新提出

def test_devices_in_key_move_to_scope(db, fac):
    from onedept.detective.validate import split_devices
    assert split_devices("other", "IM-03 定位销磨损", fac) == ("定位销磨损", ["IM-03"])
    assert split_devices("shift", "C班 3号注塑机", fac) == ("C班", ["IM-03"])
    assert split_devices("utility", "AC-01、AC-02", fac) == ("AC-01、AC-02", [])  # 公用设施本身是取值，不挪
    assert split_devices("other", "IM-03", fac) == ("IM-03", [])  # 挪完为空就不挪
    assert split_devices("other", "L1 线 IM10 异常", fac)[1] == ["IM-01", "IM-02", "IM-03", "IM-04"]  # IM10 不是 IM-01
    t1 = _ticket(db, fac)["id"]
    stats = {"S01": {"scope": ["IM-01"], "p_adj": 0.001, "dim": "shift"}}
    props = [
        {"cause_type": "shift", "cause_key": "C班 IM-03", "scope": {"equipment": ["IM-01"]}, "evidence_stats": ["S01"],
         "evidence_events": [t1], "confidence": "medium", "recommend_check": True},
        {"cause_type": "utility", "cause_key": "AC-01、AC-02", "evidence_stats": ["S01"], "evidence_events": [t1],
         "confidence": "medium", "recommend_check": True},
        {"cause_type": "other", "cause_key": "3号注塑机定位销磨损", "evidence_stats": ["S01"], "evidence_events": [t1],
         "confidence": "low", "recommend_check": False},
    ]
    out = check_proposals(props, db=db, until=UNTIL, fac=fac, stats=stats, known_lots=[], refuted=set(),
                          gate_by_stats=True)
    h = {x["cause_type"]: x for x in out.hypotheses}
    assert h["shift"]["cause_key"] == "C" and h["shift"]["scope"]["equipment"] == ["IM-01", "IM-03"]
    assert h["other"]["cause_key"] == "定位销磨损" and h["other"]["scope"]["equipment"] == ["IM-03"]
    reasons = [(d["reason"], d.get("kept", False)) for d in out.drops]
    assert ("multi_value", False) in reasons  # 两个公用设施挪不了，照旧丢弃
    assert reasons.count(("key_devices_moved_to_scope", True)) == 2


def test_reopenable_conditions():
    """D-012：只看证伪之后的新数据——校正后 p ≤ 0.05、新增支持单 ≥ 3、率比不低于证伪时，三条同时满足。"""
    from types import SimpleNamespace as NS

    from onedept.detective.engine import reopenable

    class Snap:
        fails = [NS(tid=f"T{i:04d}", reported_t=i * 100) for i in range(1, 11)]
        t_end = 2000

        def minutes(self, iso):
            return int(iso)

    snap = Snap()
    key = ("shift", "c")
    seen = []

    def prior(n=1, p=1e-3, rr=3.0, ts="450"):
        return {"refuted_info": {key: {"n": n, "last_ts": ts, "p_adj": p, "rr": rr}}}

    def nd(p_adj, tickets, rr=3.5):
        def f(s, t_ref):
            seen.append(t_ref)
            return [NS(sid="S01", cause_type="shift", cause_key="C", p_adj=p_adj, tickets=tickets, rr=rr)], 5
        return f

    after3 = ["T0005", "T0006", "T0007"]  # 证伪时刻 450 之后报修的 3 张
    r = reopenable(prior(), snap, nd(0.01, after3))
    assert key in r and r[key]["new_tickets"] == 3 and r[key]["p_adj_new"] == 0.01 and seen[-1] == 450
    assert key in reopenable(prior(), snap, nd(0.05, after3))                    # 恰好 0.05 也算
    assert key not in reopenable(prior(), snap, nd(0.06, after3))                # 新数据不显著
    assert key not in reopenable(prior(), snap, nd(0.01, ["T0004", "T0005", "T0006"]))  # 新增只有 2 张
    assert key not in reopenable(prior(), snap, nd(0.01, after3, rr=2.9))        # 率比低于证伪时
    assert key in reopenable(prior(), snap, nd(1e-9, after3, rr=3.0))            # 率比持平可以
    assert key not in reopenable(prior(rr=float("inf")), snap, nd(1e-9, after3, rr=50))  # 证伪时对照为 0（无穷大）
    assert key not in reopenable(prior(n=2), snap, nd(1e-9, after3))             # 第二次证伪后不再提出
    assert key not in reopenable(prior(p=None, rr=None), snap, nd(1e-9, after3))  # 证伪时没有统计可比
    assert key not in reopenable(prior(ts="2000"), snap, nd(1e-9, after3))       # 证伪之后还没有新数据


def test_new_data_candidates_only_use_post_refutation(tmp_path):
    """重新检验只用证伪时刻之后的故障与运行小时。"""
    from onedept.detective import stats as S
    from onedept.detective.engine import new_data_candidates
    c = _client(tmp_path)
    _seed_reports(c, n_days=14)
    from onedept.timeline.db import DB
    db = DB(str(tmp_path / "n.db"))
    snap = S.Snapshot(db, "2027-01-14T23:30:00+08:00")
    t_ref = snap.minutes("2027-01-10T10:05:00+08:00")
    seen = {}
    orig = S.compute_candidates

    def spy(s2, include_clues=True):
        seen["t_lo"], seen["fails"] = s2.t_lo, [f.t for f in s2.win_fails]
        return orig(s2, include_clues)

    S.compute_candidates = spy
    try:
        new_data_candidates(snap, t_ref)
    finally:
        S.compute_candidates = orig
    assert seen["t_lo"] == t_ref and seen["fails"] and min(seen["fails"]) >= t_ref
    assert snap.t_lo != t_ref and len(snap.win_fails) > len(seen["fails"])  # 原快照不受影响
    db.close()


def test_reopen_after_refutation_end_to_end(tmp_path):
    from onedept.detective.engine import REOPEN_LABEL
    c = _client(tmp_path)
    _seed_reports(c, n_days=14)

    def night(d):
        return c.post("/api/nightly/run", json={"system": "detective", "night_date": d}).json()["record"]

    def refute(h, day):
        k = c.post(f"/api/hypotheses/{h['hyp_id']}/tasks", json={"what": "现场核查", "actor": "detective"}).json()
        c.post(f"/api/tasks/{k['id']}/assign", json={"assignee": "MT01", "actor": "EQ01"})
        c.post(f"/api/tasks/{k['id']}/result", json={"result_text": "查过了，没发现问题，一切正常。", "result_by": "MT01",
                                                     "ts": f"{day}T10:00:00+08:00"})
        v = c.post(f"/api/tasks/{k['id']}/verdict", json={"verdict": "refuted", "actor": "EQ01",
                                                          "ts": f"{day}T10:05:00+08:00"}).json()
        assert v["verdict"] == "refuted"

    r1 = night("2027-01-07")  # 4 天数据
    if not r1["hypotheses"]:
        pytest.skip("开发数据未产生假设")
    top = r1["hypotheses"][0]
    key = (top["cause_type"], top["cause_key"])
    refute(top, "2027-01-08")
    assert key not in {(h["cause_type"], h["cause_key"]) for h in night("2027-01-08")["hypotheses"]}
    # 证据明显增强之后可重新提出一次，带标记
    again = None
    for d in ("2027-01-10", "2027-01-11", "2027-01-12", "2027-01-13"):
        hs = {(h["cause_type"], h["cause_key"]): h for h in night(d)["hypotheses"]}
        if key in hs:
            again = hs[key]
            break
    assert again is not None and again["statement"].startswith(REOPEN_LABEL)
    row = next(h for h in c.get("/api/hypotheses", params={"system": "detective"}).json() if h["id"] == again["hyp_id"])
    detail = row["detail"]
    rp = detail["reopened"]
    assert rp["new_tickets"] >= 3 and rp["p_adj_new"] <= 0.05
    assert rp["rr_new"] is None or rp["rr_at_refute"] is None or rp["rr_new"] >= rp["rr_at_refute"]
    # 第二次证伪后不再提出
    refute(again, "2027-01-14")
    for d in ("2027-01-15", "2027-01-16"):
        assert key not in {(h["cause_type"], h["cause_key"]) for h in night(d)["hypotheses"]}
