"""演示卡组构建器、时间机器路由与 E6 排练排程的自测（mock，只证明流程可用，不作材料）。

为控制时长，把开发场景截短到 30 天、强度滑块只跑一档。
"""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from onedept.demo import deck as deckmod
from onedept.demo.rehearse import schedule
from onedept.evals import e2
from tests.test_e2 import _short


@pytest.fixture(scope="module")
def mini_deck(tmp_path_factory):
    import os
    base = tmp_path_factory.mktemp("deck")
    os.environ["OPC_DATA_DIR"] = str(base / "data")
    sc = base / "scenes"
    sc.mkdir()
    _short("dev-001-night-air.json", 30, sc)
    _short("dev-003-blank.json", 30, sc)
    out = base / "decks" / "t-mock"
    d = deckmod.build(str(sc), ["dev-001-night-air", "dev-003-blank"], "mock", str(out), strengths=[0.45])
    cards = {c["card_id"]: json.loads((out / c["file"]).read_text(encoding="utf-8")) for c in d["cards"]}
    return {"base": base, "out": out, "deck": d, "cards": cards}


def test_deck_meta_and_index(mini_deck):
    d = mini_deck["deck"]
    assert d["schema_version"] == "tmdeck/1" and d["provider"] == "mock"
    assert d["replay_label"] == deckmod.MOCK_LABEL and "mock" in d["replay_label"]
    assert d["platform_note"] == "经 OpenCSG AI Gateway 调用平台模型（平台指向以主办方通知为准）"
    assert d["simulator_sha256"] == e2.simulator_hashes()
    assert [c["card_id"] for c in d["cards"]] == ["C1", "C2"] and d["cards"][1]["blank"]
    assert d["factory"]["assets"] and d["factory"]["equipment"]
    idx = json.loads((mini_deck["out"].parent / "index.json").read_text(encoding="utf-8"))
    assert any(x["deck_id"] == "t-mock" for x in idx["decks"])


def test_card_fix_branches(mini_deck):
    c = mini_deck["cards"]["C1"]
    assert c["schema_version"] == "tmcard/1" and c["synthetic"] and not c["blank"]
    D = c["decision_day"]
    assert 7 <= D <= c["days"] - deckmod.MIN_POST_DAYS - 1
    assert {f["correct"] for f in c["fixes"]} == {True, False}
    pre_main = [(t["id"], t["d"]) for t in c["timeline"]["tickets"] if t["d"] < D]
    assert pre_main, "生效前应有上报"
    for f in c["fixes"]:
        # 分支只从决定日起记上报；生效后至少观察 21 天，每周评一次，最后一条为卡面最后一天
        assert all(t["d"] >= D for t in f["tickets_after"])
        assert all(v["d"] >= D for v in f["events_after"])
        days = [w["as_of_day"] for w in f["weekly_effect"]]
        assert days == sorted(days) and days[-1] == c["days"] and days[0] == D + 7
        if not f["correct"]:
            assert all(w["status"] != "decreased" for w in f["weekly_effect"]), "错误整改不应判为下降"
        for w in f["weekly_effect"]:
            assert w["status"] in ("decreased", "no_significant_change", "insufficient_data", "increased")
    # 侦探逐晚记录、核查任务、强度两档（1.0 与 0.45）
    assert c["nights"]["detective"] and set(c["nights"]) >= {"detective", "b1", "b2", "b3"}
    assert [s["strength"] for s in c["strength"]] == [1.0, 0.45]
    assert c["reveal"]["root_causes"] and c["calls"]["by_role"]


def test_fix_branches_share_prefix_history(mini_deck):
    """整改分支与主线在生效前的历史逐条一致（同种子、同生成路径）。"""
    import sqlite3
    out, c = mini_deck["out"], mini_deck["cards"]["C1"]
    D = c["decision_day"]
    sid = c["reveal"]["scene_id"]

    def pre(dbp):
        con = sqlite3.connect(dbp)
        rows = con.execute("select reported_at, text from tickets order by reported_at, id").fetchall()
        con.close()
        start = c["start_date"]
        import datetime as dt
        cut = (dt.date.fromisoformat(start) + dt.timedelta(days=D)).isoformat()
        return [r for r in rows if r[0][:10] < cut]

    main = pre(out / "C1" / "main" / sid / "timeline.db")
    for f in c["fixes"]:
        assert pre(out / "C1" / f"fx-{f['fix_id']}" / sid / "timeline.db") == main


def test_blank_card(mini_deck):
    c = mini_deck["cards"]["C2"]
    assert c["blank"] and not c["reveal"]["root_causes"] and c["fixes"] == []
    assert c["moments"]["first_push"] is None or c["moments"]["first_push"]["night"] >= 0
    # D-012：强度档只给主牌（第一张），其余牌只有 1.0
    assert [s["strength"] for s in c["strength"]] == [1.0]


def test_weekly_effect_carries_control_flags(mini_deck):
    """每周效果带 controlled / preliminary，供页面标「无对照」；默认无对照不判下降（D-012）。"""
    from onedept.effect import compare as eff
    for f in mini_deck["cards"]["C1"]["fixes"]:
        for w in f["weekly_effect"]:
            assert "controlled" in w and "preliminary" in w
            if w["status"] == "decreased":
                # 下降只来自：同类对照；或背景对照且口径为 full（标初步）；或无对照开关打开（D-012 默认关）
                assert (w["controlled"] or eff.NO_CONTROL_DECREASE
                        or (w["control_kind"] == "background" and w["preliminary"] and eff.BACKGROUND_CONTROL == "full"))


def test_parallel_world_is_simulator_only_and_separate(mini_deck):
    """D-013：每个整改分支带「平行世界」两列模拟器计数（同种子、同范围、从决定日起），不进每周效果与金额。"""
    c = mini_deck["cards"]["C1"]
    D, days = c["decision_day"], c["days"]
    for f in c["fixes"]:
        pw = f["parallel_world"]
        assert pw and pw["from_day"] == D and pw["note"] == deckmod.PARALLEL_NOTE
        assert len(pw["daily_nofix"]) == len(pw["daily_fix"]) == days - D
        assert all(isinstance(x, int) and x >= 0 for x in pw["daily_nofix"] + pw["daily_fix"])
        assert pw["scope"]["equipment"] == c["effect_scope"]["equipment"]
        for w in f["weekly_effect"]:
            assert not any(k.startswith("parallel") or k.startswith("pw") for k in w), "平行世界不进系统结论"
    # 两个分支的「不整改」列是同一次模拟
    a, b = (f["parallel_world"]["daily_nofix"] for f in c["fixes"])
    assert a == b


def test_weekly_effect_carries_control_source(mini_deck):
    """D-013：每周效果写明对照来源（同类未整改设备 / 全厂其他设备），背景对照下的「下降」必须标初步。"""
    from onedept.effect import compare as eff
    for f in mini_deck["cards"]["C1"]["fixes"]:
        for w in f["weekly_effect"]:
            assert w["control_kind"] in (None, "same_type", "background")
            if w["control_kind"]:
                assert w["control_label"] == eff.CONTROL_LABELS[w["control_kind"]]
            if w["control_kind"] == "background" and w["status"] == "decreased":
                assert w["preliminary"] is True


def test_page_parallel_world_hooks():
    st = Path(deckmod.__file__).resolve().parent.parent / "web" / "static" / "tm"
    js = (st / "tm.js").read_text(encoding="utf-8")
    css = (st / "tm.css").read_text(encoding="utf-8")
    assert "平行世界 · 只有模拟车间才看得到" in js
    assert "真实工厂里看不到平行世界，所以系统只按对照组下结论，不够就说数据不足" in js
    assert "function pwHtml" in js and "function effFreezeHtml" in js and "control_label" in js
    assert ".pw" in css and "border-left" in css


def test_rehearse_parallel_world_check():
    from onedept.demo.rehearse import pw_check
    ok = {"at": "freeze:effect", "pw_title": 24, "pw_note": 20, "pw_num": 44, "pw_separate": True}
    rows = [{"run": 1, "fonts": [{"at": "freeze:reveal"}, dict(ok), dict(ok, at="freeze:effect_end")]}]
    r = pw_check(rows)
    assert r["pass"] and r["effect_freezes"] == 2 and r["visually_separate"] == 2
    rows[0]["fonts"][2]["pw_separate"] = False
    assert not pw_check(rows)["pass"]
    rows[0]["fonts"][2] = dict(ok, at="freeze:effect_end", pw_note=None)
    assert not pw_check(rows)["pass"]
    rows[0]["fonts"][2] = dict(ok, at="freeze:effect_end", pw_note=18)
    assert not pw_check(rows)["pass"]
    assert not pw_check([{"run": 1, "fonts": [{"at": "freeze:reveal"}]}])["pass"], "没有效果定格不算通过"


def test_page_reveal_and_pitch_hooks():
    """翻牌定格（全屏、至少 3 秒、四个系统同屏）与路演模式的钩子都在页面脚本里。"""
    st = Path(deckmod.__file__).resolve().parent.parent / "web" / "static" / "tm"
    js = (st / "tm.js").read_text(encoding="utf-8")
    css = (st / "tm.css").read_text(encoding="utf-8")
    assert "reveal: 3000" in js and "freeze('reveal'" in js and "这张牌里没有埋原因" in js
    for nm in ("统计透视", "整段交给同一模型", "关掉模型", "需平台模型，未运行"):
        assert nm in js
    assert "Q.get('pitch') === '1'" in js and "body.pitch" in css and "示例单价，由客户填写" in js
    assert "freezeKind" in js and "freezeLog" in js


def test_page_offline_deck_hooks():
    """统计模式卡组：不挂 mock 角标、徽标单独样式、跳过的系统按卡里的 skipped_systems 显示、调用面板写明没有模型调用。"""
    st = Path(deckmod.__file__).resolve().parent.parent / "web" / "static" / "tm"
    js = (st / "tm.js").read_text(encoding="utf-8")
    css = (st / "tm.css").read_text(encoding="utf-8")
    assert "S.deck.provider === 'offline'" in js and "b.classList.add('off')" in js
    assert "skipped_systems" in js and "function skipNote" in js
    assert "统计模式：本卡没有任何模型调用" in js and "统计模式 · 未接平台模型" in js
    assert "#badge.off" in css


def test_tm_routes_serve_page_and_deck(mini_deck, monkeypatch, tmp_path):
    from onedept.web.app import create_app
    monkeypatch.setenv("OPC_DECKS_DIR", str(mini_deck["out"].parent))
    app = create_app(str(tmp_path / "t.db"))
    cl = TestClient(app)
    r = cl.get("/tm")
    assert r.status_code == 200 and "/static/tm/tm.js" in r.text
    assert cl.get("/static/tm/tm.js").status_code == 200 and cl.get("/static/tm/tm.css").status_code == 200
    r = cl.get("/decks/t-mock/deck.json")
    assert r.status_code == 200 and r.json()["deck_id"] == "t-mock"
    assert cl.get("/decks/t-mock/C1.json").json()["card_id"] == "C1"
    assert cl.get("/decks/index.json").status_code == 200


def test_page_has_no_external_urls():
    """回放页不引用任何外网资源（断网可用的前提）。"""
    st = Path(deckmod.__file__).resolve().parent.parent / "web" / "static" / "tm"
    for f in ("index.html", "tm.js", "tm.css"):
        s = (st / f).read_text(encoding="utf-8")
        for bad in ("https://", "http://", "//cdn", "fonts.googleapis"):
            assert bad not in s.replace("http://www.w3.org/2000/svg", ""), f"{f} 含外网地址 {bad}"


def test_rehearse_font_check_thresholds():
    from onedept.demo.rehearse import PITCH_MIN, font_check
    rows = [{"run": 1, "fonts": [
        {"at": "play1", "vw": 1280, "board_min": {"px": 16, "el": "text"}, "detective_min": {"px": 16, "el": "chip"}},
        {"at": "freeze:push", "vw": 1280, "freeze_what": 34.6, "freeze_sub": 21},
        {"at": "freeze:reveal", "vw": 1280, "freeze_what": 44, "freeze_sub": 21, "reveal_mark": 83, "reveal_day_num": 65}]}]
    r = font_check(rows)
    assert r["all_pass"] and r["thresholds_px"] == PITCH_MIN
    assert r["reveal_in_thumb_px"]["mark"] == round(83 * 288 / 1280, 1)
    rows[0]["fonts"][1]["freeze_sub"] = 19.5
    r = font_check(rows)
    assert not r["all_pass"] and r["pass"]["freeze_sub"] is False and "freeze:push" in r["where"]["freeze_sub"]


def test_rehearse_schedule_covers_both_fixes_and_blank():
    cards = [{"card_id": "C1", "blank": False}, {"card_id": "C2", "blank": True}, {"card_id": "C3", "blank": False}]
    plan = schedule(cards)
    assert plan == [("C1", "correct"), ("C2", None), ("C3", "correct"), ("C1", "wrong"), ("C3", "wrong")]


def test_deck_from_e2_runs(tmp_path, monkeypatch):
    """--from-run：复用 E2 observe + auto_check 产物，不重跑主线；核对不一致时拒绝。"""
    monkeypatch.setenv("OPC_DATA_DIR", str(tmp_path / "data"))
    sc = tmp_path / "scenes"
    sc.mkdir()
    _short("dev-001-night-air.json", 30, sc)
    obs, ac = tmp_path / "e2obs", tmp_path / "e2ac"
    e2.run(str(sc), "mock", str(obs), systems=["detective", "b1", "b2", "b3"], policy="observe")
    e2.run(str(sc), "mock", str(ac), systems=["detective"], policy="auto_check", reuse_extraction=str(obs))
    out = tmp_path / "decks" / "fr"
    d = deckmod.build(str(sc), ["dev-001-night-air"], "mock", str(out), strengths=[], from_run=[str(obs), str(ac)])
    assert d["source"]["kind"] == "e2_runs"
    c = json.loads((out / "C1.json").read_text(encoding="utf-8"))
    assert not (out / "C1" / "main").exists(), "复用时不应重跑主线"
    sid = "dev-001-night-air"

    def ids(run, system):
        rows = [json.loads(x) for x in (run / sid / system / "nights.jsonl").read_text(encoding="utf-8").splitlines() if x]
        return [[h["hyp_id"] for h in r["hypotheses"]] for r in rows]

    assert [[h["id"] for h in r["hyps"]] for r in c["nights"]["detective"]] == ids(ac, "detective")
    assert [[h["id"] for h in r["hyps"]] for r in c["nights"]["b2"]] == ids(obs, "b2")
    assert c["source"]["kind"] == "e2_runs" and c["source"]["auto_check"]["dir"] == "e2ac"
    assert [s["strength"] for s in c["strength"]] == [1.0]
    assert c["calls"]["reused_request_ids"] > 0 and "detective" in c["calls"]["by_role"]
    assert {f["correct"] for f in c["fixes"]} == {True, False}
    # 来源运行目录里不留读库的临时文件
    assert not list((ac / sid).glob("*.read.db*"))
    # provider 不一致、场景改过：拒绝
    with pytest.raises(SystemExit):
        deckmod.build(str(sc), ["dev-001-night-air"], "gateway", str(tmp_path / "decks" / "x"), strengths=[],
                      from_run=[str(obs), str(ac)])
    f = sc / "dev-001-night-air.json"
    j = json.loads(f.read_text(encoding="utf-8"))
    j["title"] = j.get("title", "") + "（改）"
    f.write_text(json.dumps(j, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SystemExit):
        deckmod.build(str(sc), ["dev-001-night-air"], "mock", str(tmp_path / "decks" / "y"), strengths=[],
                      from_run=[str(obs), str(ac)])


def test_deck_from_runs_any_cards_any_order(tmp_path, monkeypatch):
    """D-014 §5：正式卡组由思考对话指定任意场景、任意顺序发牌；observe 分批、auto_check 另跑都能拼起来。"""
    monkeypatch.setenv("OPC_DATA_DIR", str(tmp_path / "data"))
    sc = tmp_path / "scenes"
    sc.mkdir()
    for n in ("dev-001-night-air.json", "dev-003-blank.json", "dev-009-dual.json"):
        _short(n, 30, sc)
    # 封存格式：目录里还有 leakcheck 结果与 MANIFEST
    from onedept.contracts.__main__ import main as cmain
    assert cmain(["leakcheck", str(sc), "--out", str(sc)]) == 0
    assert cmain(["manifest", str(sc)]) == 0
    obs1, obs2, ac = tmp_path / "A-obs-1", tmp_path / "A-obs-2", tmp_path / "A-ac"
    e2.run(str(sc), "mock", str(obs1), systems=["detective", "b1", "b2", "b3"], policy="observe",
           only=["dev-001-night-air", "dev-009-dual"])
    e2.run(str(sc), "mock", str(obs2), systems=["detective", "b1", "b2", "b3"], policy="observe", only=["dev-003-blank"])
    e2.run(str(sc), "mock", str(ac), systems=["detective"], policy="auto_check")
    out = tmp_path / "decks" / "pick"
    pick = ["dev-009-dual", "dev-003-blank"]          # 跳过 dev-001，空白卡放第二张
    d = deckmod.build(str(sc), pick, "mock", str(out), strengths=[], from_run=[str(obs1), str(obs2), str(ac)])
    assert [c["card_id"] for c in d["cards"]] == ["C1", "C2"] and [c["blank"] for c in d["cards"]] == [False, True]
    c1, c2 = (json.loads((out / f"C{i}.json").read_text(encoding="utf-8")) for i in (1, 2))
    assert c1["reveal"]["scene_id"] == "dev-009-dual" and c2["reveal"]["scene_id"] == "dev-003-blank"
    assert c1["source"]["observe"]["dir"] == "A-obs-1" and c2["source"]["observe"]["dir"] == "A-obs-2"
    assert c1["fixes"] and all(f["parallel_world"] for f in c1["fixes"])
    with pytest.raises(SystemExit):
        deckmod.build(str(sc), ["dev-003-blank", "dev-003-blank"], "mock", str(tmp_path / "decks" / "dup"), strengths=[],
                      from_run=[str(obs1), str(obs2), str(ac)])
