"""D-011 §2、§4 要求的三条通用测试：

1. 每种事件流在 logged = false 时都不进入产品库，任何系统的输出也引用不到；
2. E1 条目不写上报人时能正常跑完；
3. 模拟器「金样」回归：固定开发场景与种子，对生成的上报、事件、暴露量算摘要并断言（模拟器生成代码已冻结）。
"""
import hashlib
import json
from dataclasses import asdict
import sqlite3
from pathlib import Path

import pytest

from onedept.evals import e1, e2

DEV = Path(__file__).resolve().parent.parent
SCENES = DEV / "scenes" / "dev"
LOT = "ZZ-UNLOGGED-77"


def _scene(logged: bool) -> dict:
    """覆盖全部会被记录的流：四类事件流、来料批次、环境读数、排班（当班操作人）、维修人。合成、无根因。"""
    return {
        "schema_version": "scene/1", "scene_id": f"gen-logged-{str(logged).lower()}",
        "title": "通用测试（合成）：记录开关", "synthetic": True, "factory": "demo-yc-autoparts-v1",
        "start_date": "2027-01-04", "days": 14, "seed": 4242, "signal_strength": "none", "tags": ["合成", "测试"],
        "streams": [
            {"stream_id": "s-alarm", "kind": "utility_alarm", "assets": ["AC-01"], "label": "供气压力低报警",
             "days": [0, 13], "rate": {"per_hour": {"A": 0.3, "B": 0.3, "C": 0.3}}, "logged": logged},
            {"stream_id": "s-co", "kind": "changeover", "assets": ["L1"], "label": "换模", "days": [0, 13],
             "rate": {"per_hour": {"A": 0.2, "B": 0.2, "C": 0.2}}, "logged": logged},
            {"stream_id": "s-param", "kind": "param_change", "assets": ["IM-02"], "label": "工艺参数调整",
             "days": [0, 13], "schedule": [{"day": 2, "shift": "A", "minute": 60, "attrs": {"from": "6.5s", "to": "4.8s"}}],
             "component": "IM.hold_time", "logged": logged},
            {"stream_id": "s-pm", "kind": "pm_service", "assets": ["L2"], "label": "润滑保养", "days": [0, 13],
             "interval_days": 3, "component": "lube", "logged": logged},
        ],
        "materials": [{"lot": LOT, "material": "PA66 粒料", "equipment": ["IM-01", "IM-02", "IM-03", "IM-04"],
                       "days": [[0, 6], [7, 13]], "logged": logged}],
        "ambient": [{"variable": "humidity", "start": 60, "trend_per_day": 0.2, "shift_offsets": {"A": 0, "B": 0, "C": 5},
                     "noise": 2, "logged": logged}],
        "roster": {"logged": logged, "repairer_logged": logged},
    }


@pytest.fixture(scope="module")
def logged_runs(tmp_path_factory):
    import os
    base = tmp_path_factory.mktemp("logged")
    os.environ["OPC_DATA_DIR"] = str(base / "data")
    out = {}
    for flag in (True, False):
        sc = base / f"sc-{flag}"
        sc.mkdir()
        d = _scene(flag)
        (sc / f"{d['scene_id']}.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        run = base / f"run-{flag}"
        meta = e2.run(str(sc), "mock", str(run), systems=["detective", "b1", "b2", "b3"], policy="observe")
        assert meta["status"] == "ok"
        out[flag] = run / d["scene_id"]
    return out


def _db(sdir: Path):
    con = sqlite3.connect(sdir / "timeline.db")
    con.row_factory = sqlite3.Row
    return con


def test_logged_streams_reach_product_db(logged_runs):
    """对照组：logged = true 时每种流都进得了产品库（保证下面的「进不去」不是空断言）。"""
    con = _db(logged_runs[True])
    kinds = {r["kind"] for r in con.execute("SELECT DISTINCT kind FROM events")}
    assert {"utility_alarm", "changeover", "param_change", "pm_service", "material_change", "ambient_reading"} <= kinds
    assert con.execute("SELECT COUNT(*) FROM exposure WHERE operator IS NOT NULL").fetchone()[0] > 0
    assert con.execute("SELECT COUNT(*) FROM tickets WHERE repairer IS NOT NULL").fetchone()[0] > 0
    con.close()


def test_unlogged_streams_never_reach_product_db_or_outputs(logged_runs):
    sdir = logged_runs[False]
    con = _db(sdir)
    assert con.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM exposure WHERE operator IS NOT NULL").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] > 0
    assert con.execute("SELECT COUNT(*) FROM tickets WHERE repairer IS NOT NULL").fetchone()[0] == 0
    dump = "\n".join(con.iterdump())
    con.close()
    assert LOT not in dump and "供气压力低报警" not in dump and "润滑保养" not in dump
    for s in ("detective", "b1", "b2", "b3"):
        for ln in (sdir / s / "nights.jsonl").read_text(encoding="utf-8").splitlines():
            rec = json.loads(ln)
            for h in rec["hypotheses"]:
                assert all(not x.startswith("V") for x in h["evidence_events"]), (s, h)
                assert LOT not in json.dumps(h, ensure_ascii=False)
                assert h["cause_type"] not in ("material_lot",) or h["cause_key"] != LOT


def test_e1_item_without_reporter_runs(tmp_path):
    import os
    os.environ["OPC_DATA_DIR"] = str(tmp_path / "data")
    items = tmp_path / "items.jsonl"
    rows = [
        {"schema_version": "e1item/1", "item_id": "gen-noreporter-1", "kind": "report", "synthetic": True,
         "input": {"text": "三号注塑机液压站漏油，地上一滩，停了", "reported_at": "2027-01-05T02:30:00+08:00"},
         "expected": {"equipment": "IM-03", "component": "hydraulic", "fault_category": "hydraulic", "stopped": True,
                      "urgency": "high", "safety": False, "needs_followup": False}, "tags": ["合成", "无上报人"]},
        {"schema_version": "e1item/1", "item_id": "gen-noreporter-2", "kind": "report", "synthetic": True,
         "input": {"text": "冲床那边有点响，停了", "reporter": None, "reported_at": "2027-01-05T03:30:00+08:00",
                   "followup_answer": "2号冲床"},
         "expected": {"equipment": "PR-02", "stopped": True, "safety": False, "needs_followup": True,
                      "followup_field": "equipment"}, "tags": ["合成", "无上报人"]},
    ]
    items.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    meta = e1.run(str(items), "mock", str(tmp_path / "run"))
    assert meta.get("errors", 0) == 0
    rep = e1.judge(str(items), str(tmp_path / "run"))
    assert rep["counts"]["items"] == 2 and rep["counts"]["errors"] == 0


# ---------------------------------------------------------------- 模拟器金样
# 摘要在 engine.py 4bbd1d8e…、text.py c64db9b3…（D-011 §4 登记的冻结版本）上生成。
# 这里不符说明模拟器的生成结果变了：先写 Q、等思考对话在封存场景上复核，不要改这里的数字来「修好」测试。
GOLDEN = {  # 6 个开发场景覆盖：公用设施报警与换模、来料批次（未记录、口语）、排班轮换、维修人（未记录）、保养周期、参数变更与环境读数
    "dev-001-night-air.json": {"n_reports": 309, "n_events": 162, "n_exposure": 1890, "reports": "84c0568a6dbc0742",
                               "events": "f146ea47bccaf263", "exposure": "86ed96f2c982073b"},
    "dev-002-lot-spoken.json": {"n_reports": 187, "n_events": 8, "n_exposure": 1890, "reports": "e08c9f797737ff51",
                                "events": "e15163b0e3e676c6", "exposure": "d00770ca2ab60590"},
    "dev-004-operator-press.json": {"n_reports": 176, "n_events": 35, "n_exposure": 1890, "reports": "f639c6b6c2f521b9",
                                    "events": "2603aaad5f09d765", "exposure": "930359e1886ba605"},
    "dev-005-repair-spoken.json": {"n_reports": 175, "n_events": 0, "n_exposure": 1890, "reports": "cef4aa8af4bbeb05",
                                   "events": "4f53cda18c2baa0c", "exposure": "a55ab9726a2845d6"},
    "dev-008-pm-overdue.json": {"n_reports": 204, "n_events": 13, "n_exposure": 1890, "reports": "8e3e0ba6cbd3e899",
                                "events": "5cb25ff1cf88db52", "exposure": "dc24674008692280"},
    "dev-009-dual.json": {"n_reports": 237, "n_events": 254, "n_exposure": 1890, "reports": "1c0f97535e5cf9e5",
                          "events": "ce81fe4ff9e076a0", "exposure": "799e6e4992a1e327"},
}
SIM_FROZEN = {"engine.py": "4bbd1d8e5d1a0079ce913e3073e36e046e5359ee1c959c46b481fd1a41ca5dd8",
              "text.py": "c64db9b32ae087a0ea4970e1f6a6a3918b95f96d57e64ff8375c3a4617db001b"}


def test_simulator_source_frozen():
    """D-011 §4：engine.py 与 text.py 冻结。改动须先写 Q、经思考对话在封存场景上复核后才能合入并更新此处。"""
    got = e2.simulator_hashes()
    assert {k: got[k] for k in SIM_FROZEN} == SIM_FROZEN


def sim_digest(path: Path) -> dict:
    from onedept.contracts.validate import validate_scene_file
    from onedept.simulator.engine import simulate
    sc, errs = validate_scene_file(path)
    assert not errs
    sim = simulate(sc)
    rep = [asdict(f) for f in sim.failures]  # 上报（含文本、上报人、归因、线索、追问答句）
    ev = [asdict(e) for e in sim.events]
    ex = [asdict(x) for x in sim.exposure]

    def h(x):
        return hashlib.sha256(json.dumps(x, ensure_ascii=False, default=str).encode()).hexdigest()[:16]

    return {"n_reports": len(rep), "n_events": len(ev), "n_exposure": len(ex),
            "reports": h(rep), "events": h(ev), "exposure": h(ex)}


@pytest.mark.parametrize("name", sorted(GOLDEN))
def test_simulator_golden(name):
    got = sim_digest(SCENES / name)
    assert got == GOLDEN[name], f"{name} 模拟结果与金样不符：{got}"


def test_e1_run_aborts_on_budget_cap(tmp_path, monkeypatch):
    """花费上限（402）时 E1 整次运行中止并记 status，不再逐条撞上限（运行手册第 4.1 步）。"""
    from onedept.evals import e1 as e1mod
    from onedept.providers import base
    real = base.get_provider

    def capped(name, **kw):
        p = real("mock", **kw)
        n = {"calls": 0}
        orig = p.chat_json

        def chat_json(*a, **k):
            n["calls"] += 1
            if n["calls"] > 1:
                raise base.BudgetExceeded("本次运行预计花费将超过 5 元（测试）")
            return orig(*a, **k)
        p.chat_json = chat_json
        return p
    monkeypatch.setattr(base, "get_provider", capped)
    items = tmp_path / "items.jsonl"
    rows = [{"schema_version": "e1item/1", "item_id": f"cap-{i}", "kind": "report", "synthetic": True,
             "input": {"text": f"{i + 1}号注塑机液压站漏油，停了", "reported_at": "2027-01-05T02:30:00+08:00"},
             "expected": {"equipment": f"IM-0{i + 1}", "stopped": True}, "tags": ["合成"]} for i in range(3)]
    items.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    meta = e1mod.run(str(items), "mock", str(tmp_path / "run"))
    assert meta["status"].startswith("aborted: ") and "5 元" in meta["status"]
    assert meta["items_done"] == 2
    preds = [json.loads(l) for l in (tmp_path / "run" / "predictions.jsonl").read_text(encoding="utf-8").splitlines() if l]
    assert preds[0].get("error") is None and preds[1]["error"] == "http_402"
