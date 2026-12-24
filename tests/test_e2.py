"""E2 运行器与判题器端到端自测：走产品入口，在开发场景上跑通，再用合成的「全对 / 全错 / 塞多个取值」记录核对判题器。

mock 运行只证明流程可用，不作材料。为控制时长，把开发场景截短到 16–18 天、只跑部分系统。
"""
import json
from pathlib import Path

import pytest

from onedept.evals import e2

DEV = Path(__file__).resolve().parent.parent
SCENES = DEV / "scenes" / "dev"


def _short(src: str, days: int, out: Path) -> Path:
    d = json.loads((SCENES / src).read_text(encoding="utf-8"))
    d["days"] = days

    def clip(r):
        return [min(r[0], days - 1), min(r[1], days - 1)]

    for s in d.get("streams", []):
        s["days"] = clip(s["days"])
    for m in d.get("materials", []):
        m["days"] = [clip(r) for r in m["days"]]
    for rc in d.get("root_causes", []):
        rc["active_days"] = clip(rc["active_days"])
    for o in d.get("production", {}).get("overrides", []):
        o["days"] = clip(o["days"])
    for o in d.get("roster", {}).get("overrides", []):
        o["days"] = clip(o["days"])
    p = out / src
    p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    return p


@pytest.fixture(scope="module")
def mini_run(tmp_path_factory):
    import os
    base = tmp_path_factory.mktemp("e2")
    os.environ["OPC_DATA_DIR"] = str(base / "data")
    sc = base / "scenes"
    sc.mkdir()
    _short("dev-001-night-air.json", 16, sc)
    _short("dev-003-blank.json", 14, sc)
    run = base / "run"
    meta = e2.run(str(sc), "mock", str(run), systems=["detective", "b1", "b2", "b3"], policy="observe")
    return {"base": base, "scenes": sc, "run": run, "meta": meta}


def test_runner_outputs(mini_run):
    meta, run = mini_run["meta"], mini_run["run"]
    assert meta["status"] == "ok" and meta["provider"] == "mock" and meta["policy"] == "observe"
    assert len(meta["code_sha256"]) == 64 and meta["contract"] == "1.1"
    for sid in meta["scenes"]:
        assert (run / sid / "timeline.db").exists() and (run / sid / "leakcheck.json").exists()
        for s in meta["systems"]:
            lines = (run / sid / s / "nights.jsonl").read_text(encoding="utf-8").splitlines()
            assert len(lines) == meta["scenes"][sid]["days"]
            for ln in lines:
                rec = json.loads(ln)
                assert len(rec["hypotheses"]) <= 3
    # 场景答案不进产品数据库
    import sqlite3
    con = sqlite3.connect(run / "dev-001-night-air" / "timeline.db")
    dump = "\n".join(con.iterdump())
    con.close()
    assert "rc1" not in dump and "储气罐" not in dump and "供气不足" not in dump


def test_judge_on_mock_run(mini_run):
    rep = e2.judge(str(mini_run["scenes"]), str(mini_run["run"]))
    assert rep["note"].startswith("mock") and rep["thresholds_apply"] is False
    for s in ("detective", "b1", "b2", "b3"):
        v = rep["systems"][s]
        assert v["e2_4_max_per_night"] <= 3 and v["e2_5_post_validity"] in (None, 1.0)
    assert all("不适用" in c["result"] for c in rep["checks"].values())


def test_judge_perfect_wrong_stuffed(mini_run):
    base = mini_run["base"]
    for mode in ("perfect", "wrong", "stuffed"):
        e2.synth(str(mini_run["scenes"]), str(mini_run["run"]), str(base / mode), mode)
    p = e2.judge(str(mini_run["scenes"]), str(base / "perfect"))
    for s, v in p["systems"].items():
        assert v["e2_1_top1"] == 1.0 and v["e2_1_top3"] == 1.0, s
        assert v["e2_6_median_first_day"] == 1
        assert v["e2_3_new_per_week"] == 0 and v["e2_3_high_conf"] == 0
        assert v["e2_5_raw_validity"] == 1.0 and v["e2_5_post_validity"] == 1.0
        assert v["multi_value_raw"] == 0
        assert all(x["hit_fraction"] == 1.0 for x in v["recommend_precision"])
    w = e2.judge(str(mini_run["scenes"]), str(base / "wrong"))
    for s, v in w["systems"].items():
        assert v["e2_1_top3"] == 0.0 and v["e2_6_median_first_day"] is None
        assert v["e2_3_new_per_week"] > 0 and v["e2_3_high_conf"] >= 1
        assert all(x["hit_fraction"] == 0.0 for x in v["recommend_precision"])
    st = e2.judge(str(mini_run["scenes"]), str(base / "stuffed"))
    for s, v in st["systems"].items():
        assert v["e2_1_top3"] == 0.0 and v["multi_value_raw"] > 0 and v["multi_value_dedup"] >= 1


def test_judge_rejects_changed_scene(mini_run, tmp_path):
    import shutil
    sc2 = tmp_path / "sc"
    shutil.copytree(mini_run["scenes"], sc2)
    f = sc2 / "dev-003-blank.json"
    d = json.loads(f.read_text(encoding="utf-8"))
    d["title"] += "（改）"
    f.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SystemExit):
        e2.judge(str(sc2), str(mini_run["run"]))


def test_runner_refuses_leaky_scene(tmp_path):
    sc = tmp_path / "sc"
    sc.mkdir()
    p = _short("dev-001-night-air.json", 14, sc)
    d = json.loads(p.read_text(encoding="utf-8"))
    d["report_style"]["distractors"].append("供气不足导致的")
    p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SystemExit):
        e2.run(str(sc), "mock", str(tmp_path / "r"), systems=["b1"], policy="observe")
    assert not (tmp_path / "r" / "run_meta.json").exists()


def test_auto_check_reuses_extraction(mini_run, tmp_path):
    sc = tmp_path / "sc"
    sc.mkdir()
    _short("dev-001-night-air.json", 16, sc)
    main = tmp_path / "main"
    m1 = e2.run(str(sc), "mock", str(main), systems=["detective"], policy="observe")
    extra = tmp_path / "extra"
    m2 = e2.run(str(sc), "mock", str(extra), systems=["detective"], policy="auto_check", reuse_extraction=str(main))
    assert m2["extraction_cache"]["misses"] == 0
    assert m2["extraction_cache"]["hits"] == m1["extraction_cache"]["misses"] > 0
    checks = (extra / "dev-001-night-air" / "detective" / "checks.jsonl")
    assert checks.exists()
    rows = [json.loads(x) for x in checks.read_text(encoding="utf-8").splitlines()]
    assert rows and all(r["final"] in ("confirmed", "refuted", "inconclusive") for r in rows)
    rep = e2.judge(str(sc), str(extra))
    assert rep["policy"] == "auto_check" and "auto_check_loop" in rep
    assert all(c["result"].startswith("不适用") for c in rep["checks"].values())
    # 证伪后：只有带「曾被证伪，证据增强」标记的重新提出可再派一次；证伪两次后不再派
    first_ref: dict = {}
    for i, r in enumerate(rows):
        k = (r["cause_type"], r["cause_key"])
        if k in first_ref:
            assert r["reopened"], r
        if r["final"] == "refuted" and k not in first_ref:
            first_ref[k] = i
    for k, i in first_ref.items():
        assert sum(1 for r in rows[i + 1:] if (r["cause_type"], r["cause_key"]) == k) <= 1
    assert "reopened_checks" in rep["auto_check_loop"][0]


def test_batched_runs_merge_in_judge(mini_run, tmp_path):
    sc = mini_run["scenes"]
    b1 = tmp_path / "b1"
    b2 = tmp_path / "b2"
    e2.run(str(sc), "mock", str(b1), systems=["b1"], policy="observe", only=["dev-001-night-air"])
    e2.run(str(sc), "mock", str(b2), systems=["b1"], policy="observe", only=["dev-003-blank"])
    rep = e2.judge(str(sc), f"{b1},{b2}")
    assert set(rep["systems"]) == {"b1"} and rep["units"] == 1
    with pytest.raises(SystemExit):
        e2.run(str(sc), "mock", str(tmp_path / "x"), systems=["b1"], only=["不存在"])
    b3 = tmp_path / "b3"
    e2.run(str(sc), "mock", str(b3), systems=["b1"], policy="auto_check", only=["dev-003-blank"])
    with pytest.raises(SystemExit):  # 批次口径不一致（policy）拒绝合并
        e2.judge(str(sc), f"{b1},{b3}")


def test_judge_counts_only_recommended(mini_run):
    """D-011：E2-1、E2-2 只计 recommend_check = true；只作「观察」的命中进参考口径，不进正式发现率。"""
    base = mini_run["base"]
    e2.synth(str(mini_run["scenes"]), str(mini_run["run"]), str(base / "watch"), "watch")
    w = e2.judge(str(mini_run["scenes"]), str(base / "watch"))
    for s, v in w["systems"].items():
        assert v["e2_1_top1"] == 0.0 and v["e2_1_top3"] == 0.0 and v["e2_6_median_first_day"] is None, s
        r = v["reference_incl_watch"]
        assert r["e2_1_top1"] == 1.0 and r["e2_1_top3"] == 1.0 and r["median_first_day"] == 1


def test_judge_unit_details_and_sensitivity(mini_run):
    from onedept.simulator.engine import simulate
    sc = mini_run["scenes"]
    rep = e2.judge(str(sc), str(mini_run["run"]), exclude_units=["dev-001-night-air/rc1"])
    (u,) = rep["unit_details"]
    assert u["unit"] == "dev-001-night-air/rc1" and u["window_days"][1] - u["window_days"][0] <= 13
    scene = e2.load_scenes(str(sc / "dev-001-night-air.json"))[0][0][0]
    sim = simulate(scene)
    a0, w1 = u["window_days"]
    assert u["attributed_in_window"] == sum(1 for f in sim.failures if f.caused_by == "rc1" and a0 <= f.t // 1440 <= w1) > 0
    assert rep["sensitivity"]["units"] == 0 and rep["sensitivity"]["systems"]["detective"]["e2_1_top3"] is None
    with pytest.raises(SystemExit):
        e2.judge(str(sc), str(mini_run["run"]), exclude_units=["不存在/rc1"])


def test_run_meta_records_simulator_hash(mini_run, tmp_path):
    import shutil
    meta = mini_run["meta"]
    sim = meta["simulator_sha256"]
    assert set(sim) == {"engine.py", "text.py", "simulator_concat"} and all(len(v) == 64 for v in sim.values())
    assert sim == e2.simulator_hashes()
    bad = tmp_path / "bad"
    shutil.copytree(mini_run["run"], bad)
    m = json.loads((bad / "run_meta.json").read_text(encoding="utf-8"))
    m["simulator_sha256"]["engine.py"] = "0" * 64
    (bad / "run_meta.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SystemExit):  # 模拟器换过：窗口内归因条数无法复核，拒绝判题
        e2.judge(str(mini_run["scenes"]), str(bad))


def test_mock_per_scene_estimate_and_batch_plan(mini_run, tmp_path, capsys):
    """运行手册分批：mock 干跑逐场景估算 → 校准系数 → 每批预计 ≤ 上限；只做预算，不调用平台。"""
    est = mini_run["meta"]["mock_token_estimate"]
    per = est["per_scene_cny"]
    assert sorted(per) == sorted(mini_run["meta"]["scenes"])
    assert all(v > 0 for v in per.values())
    assert abs(sum(per.values()) - est["total_cny"]) < 0.01
    run = str(mini_run["run"])
    big = e2.plan_batches(run, 1.0, 100.0)
    assert len(big["batches"]) == 1 and sorted(big["batches"][0]["only"]) == sorted(per)
    small = e2.plan_batches(run, 1.0, max(per.values()) * 1.01)
    assert len(small["batches"]) == 2 and not small["over_cap_scenes"]
    assert all(b["est_cny"] <= small["cap_cny"] for b in small["batches"])
    tiny = e2.plan_batches(run, 1.0, min(per.values()) / 2)
    assert sorted(tiny["over_cap_scenes"]) == sorted(per) and all(b["over_cap"] for b in tiny["batches"])
    # 校准系数：同场景、同 policy 与系统的 gateway 运行 ÷ mock 估算（这里的 gateway 元数据是测试用的合成文件）
    gw = tmp_path / "gw"
    gw.mkdir()
    m = json.loads((mini_run["run"] / "run_meta.json").read_text(encoding="utf-8"))
    g = {k: m[k] for k in ("scenes", "policy", "systems")}
    g.update(provider="gateway", status="ok", cost_cny=round(est["total_cny"] * 1.4, 6))
    (gw / "run_meta.json").write_text(json.dumps(g), encoding="utf-8")
    assert abs(e2.calib_ratio(str(gw), run) - 1.4) < 0.01
    for bad in ({"status": "aborted: x"}, {"policy": "auto_check"}, {"provider": "mock"}):
        (gw / "run_meta.json").write_text(json.dumps({**g, **bad}), encoding="utf-8")
        with pytest.raises(SystemExit):
            e2.calib_ratio(str(gw), run)
    with pytest.raises(SystemExit):
        e2.plan_batches(str(gw), 1.0, 4.0)        # 只接受 mock 干跑
    assert e2.main(["plan", "--mock-run", run, "--ratio", "1.0", "--cap", "100", "--out", str(tmp_path / "p.json")]) == 0
    assert "共 1 批" in capsys.readouterr().out
    assert json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))["ratio_source"] == "手工给定"


def test_e4_cost_latency_from_gateway_log(tmp_path):
    """E4：按请求编号从调用日志汇总每单与每晚侦探花费；mock 运行默认拒绝；缺日志行时判「未能判定」。
    这里的 gateway 运行目录与日志是测试用的合成文件，不是平台结果。"""
    from onedept.evals import e4
    e1 = tmp_path / "e1"
    e1.mkdir()
    (e1 / "run_meta.json").write_text(json.dumps({"run_id": "e1-x", "provider": "gateway"}), encoding="utf-8")
    preds = [{"item_id": f"i{i}", "kind": "report", "request_ids": [f"r{i}"], "latency_ms": 1000 + 100 * i} for i in range(10)]
    preds.append({"item_id": "t", "kind": "transcribe", "request_ids": ["asr"], "latency_ms": 99999})
    (e1 / "predictions.jsonl").write_text("\n".join(json.dumps(p) for p in preds), encoding="utf-8")
    e2r = tmp_path / "e2"
    (e2r / "s1" / "detective").mkdir(parents=True)
    (e2r / "run_meta.json").write_text(json.dumps({"run_id": "e2-x", "provider": "gateway", "scenes": {"s1": {}}}),
                                       encoding="utf-8")
    (e2r / "s1" / "detective" / "nights.jsonl").write_text(
        "\n".join(json.dumps({"night": n, "calls": [f"d{n}"]}) for n in range(3)), encoding="utf-8")
    log = tmp_path / "calls-gateway.jsonl"
    rows = [{"request_id": f"r{i}", "cost_cny": 0.001 * (i + 1)} for i in range(10)]
    rows += [{"request_id": "asr", "cost_cny": 9.0}] + [{"request_id": f"d{n}", "cost_cny": 0.4 * (n + 1)} for n in range(3)]
    log.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    rep = e4.evaluate(str(e1), [str(e2r)], str(log))
    t, d = rep["text_path"], rep["detective"]
    assert t["items"] == 10 and abs(t["cost_max_cny"] - 0.01) < 1e-9 and t["unmatched_request_ids"] == 0
    assert t["latency_median_ms"] == 1450 and t["latency_p90_ms"] == 1800
    assert d["nights"] == 3 and d["production_lines"] == ["L1", "L2", "L3", "L4"]
    assert abs(d["per_line_max_cny"] - 0.3) < 1e-9
    assert abs(d["per_line_mean_cny"] - 0.2) < 1e-9 and abs(d["per_line_p90_cny"] - 0.3) < 1e-9   # 平均与 P90 也报（D-015 §2）
    assert abs(t["cost_mean_cny"] - 0.0055) < 1e-9 and abs(t["cost_p90_cny"] - 0.009) < 1e-9
    assert rep["pass"] is True and all(c["pass"] for c in rep["checks"])
    # 最贵一晚超线 → 未达；缺日志行 → 未能判定
    log.write_text("\n".join(json.dumps(r) for r in rows[:-1] + [{"request_id": "d2", "cost_cny": 2.4}]), encoding="utf-8")
    assert e4.evaluate(None, [str(e2r)], str(log))["checks"][0]["pass"] is False
    log.write_text("\n".join(json.dumps(r) for r in rows[1:]), encoding="utf-8")
    rep = e4.evaluate(str(e1), [], str(log))
    assert rep["text_path"]["unmatched_request_ids"] == 1 and rep["checks"][0]["pass"] is None and rep["pass"] is False
    # mock 运行默认拒绝；--dry 只验流程
    (e1 / "run_meta.json").write_text(json.dumps({"run_id": "e1-x", "provider": "mock"}), encoding="utf-8")
    with pytest.raises(SystemExit):
        e4.evaluate(str(e1), [], str(log))
    rep = e4.evaluate(str(e1), [], str(log), dry=True)
    assert rep["note"].startswith("mock") and rep["pass"] is False


def test_e4_dry_on_mock_runs(mini_run, tmp_path, capsys):
    """在真实的 mock 运行产物上走通 E4（只验流程）。"""
    from onedept.evals import e4
    log = mini_run["base"] / "data" / "logs" / "calls-mock.jsonl"     # mini_run 的数据目录
    rep = e4.evaluate(None, [str(mini_run["run"])], str(log), dry=True)
    d = rep["detective"]
    assert d["nights"] == sum(v["days"] for v in mini_run["meta"]["scenes"].values())
    assert d["unmatched_request_ids"] == 0
    assert e4.main(["--e2-runs", str(mini_run["run"]), "--log", str(log), "--dry", "--out", str(tmp_path / "e4.json")]) == 0
    assert "只验流程" in capsys.readouterr().out
