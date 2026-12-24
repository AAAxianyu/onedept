"""统计模式 OPC_PROVIDER=offline（D-012）：不接模型、不写任何调用记录；抽取用规则，侦探走 B3 路径，B2 不运行。

检验方式（D-012）：offline 跑完后调用日志为空、界面徽标正确。
"""
import json
from pathlib import Path

from fastapi.testclient import TestClient

from onedept.evals import e2
from onedept.providers.base import get_provider
from onedept.providers.offline import B2_SKIPPED, OFFLINE_BADGE, is_offline
from tests.test_e2 import _short


def _log_files(data_dir: Path) -> list[Path]:
    d = data_dir / "logs"
    return sorted(d.glob("calls-*.jsonl")) if d.exists() else []


def test_offline_provider_never_calls_or_logs(tmp_path):
    p = get_provider("offline", run_id="t")
    assert p.name == "offline" and is_offline(p)
    called = []
    r = p.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t", mock_fn=lambda: called.append(1))
    assert r.ok is False and r.provider == "offline" and r.request_id == "" and called == []
    assert _log_files(tmp_path / "data") == []


def test_offline_app_badge_extraction_detective_b2(tmp_path, monkeypatch):
    from onedept.web.app import create_app
    monkeypatch.setenv("OPC_PROVIDER", "offline")
    app = create_app(str(tmp_path / "t.db"))
    c = TestClient(app)
    h = c.get("/api/health").json()
    assert h["provider"] == "offline" and h["badge"] == OFFLINE_BADGE == "统计模式 · 未接平台模型"
    assert "mock" not in h["badge"] and "未接平台模型" in h["platform_note"]
    # 上报：规则抽取建单，来源记 offline，不留请求编号
    r = c.post("/api/reports", json={"text": "3号注塑机液压漏油，停了，赶紧来人", "reporter": "OP01",
                                     "reported_at": "2027-01-04T10:00:00+08:00"}).json()
    if r["status"] == "need_followup":
        r = c.post(f"/api/reports/{r['draft_id']}/answer", json={"answer": "IM-03"}).json()
    t = r["ticket"]
    assert t["equipment"] == "IM-03"
    ex = t["extraction"]
    assert ex["source"] == "offline" and ex["provider"] == "offline" and ex["request_ids"] == []
    assert not any("模型调用失败" in x for x in ex["corrections"]), "统计模式不是调用失败，不写失败说明"
    # 侦探：走 B3 路径，不经模型；B2：需平台模型，接口回 409
    n = c.post("/api/nightly/run", json={"system": "detective", "night_date": "2027-01-04"}).json()
    assert n["record"]["status"] == "ok" and n["record"]["calls"] == []
    b2 = c.post("/api/nightly/run", json={"system": "b2", "night_date": "2027-01-04"})
    assert b2.status_code == 409 and B2_SKIPPED in b2.json()["detail"]
    au = c.post("/api/reports/audio", files={"file": ("a.wav", b"RIFF0000WAVEfmt ", "audio/wav")})
    assert au.status_code == 409 and "改用文字上报" in au.json()["detail"]
    assert _log_files(tmp_path / "data") == [], "统计模式不得产生调用记录"


def test_offline_e2_run_detective_equals_b3_and_no_calls(tmp_path):
    sc = tmp_path / "scenes"
    sc.mkdir()
    _short("dev-001-night-air.json", 24, sc)
    meta = e2.run(str(sc), "offline", str(tmp_path / "run"), systems=["detective", "b1", "b2", "b3"],
                  policy="observe")
    assert meta["provider"] == "offline" and meta["status"] == "ok"
    assert meta["systems"] == ["detective", "b1", "b3"] and meta["skipped_systems"] == {"b2": B2_SKIPPED}
    assert meta["cost_cny"] == 0.0 and "未接平台模型" in meta["note"]
    sdir = tmp_path / "run" / "dev-001-night-air"
    assert not (sdir / "b2").exists()

    def keys(s):
        out = []
        for line in (sdir / s / "nights.jsonl").read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            assert rec["calls"] == []
            out.append([(h["cause_type"], h["cause_key"], h["recommend_check"]) for h in rec["hypotheses"]])
        return out
    assert keys("detective") == keys("b3"), "统计模式下侦探应与 B3 同路径"
    assert _log_files(tmp_path / "data") == []
    # 判题照常（B2 不在系统里）
    rep = e2.judge(str(sc), str(tmp_path / "run"))
    assert set(rep["systems"]) == {"detective", "b1", "b3"}


def test_offline_deck_label_and_b2_not_run(tmp_path):
    import os
    from onedept.demo import deck as deckmod
    sc = tmp_path / "scenes"
    sc.mkdir()
    _short("dev-001-night-air.json", 30, sc)
    out = tmp_path / "decks" / "t-off"
    d = deckmod.build(str(sc), ["dev-001-night-air"], "offline", str(out), strengths=[])
    assert d["provider"] == "offline" and d["replay_label"] == deckmod.OFFLINE_LABEL
    assert "mock" not in d["replay_label"] and "未接平台模型" in d["replay_label"]
    c = json.loads((out / "C1.json").read_text(encoding="utf-8"))
    assert "b2" not in c["nights"] and c["skipped_systems"] == {"b2": B2_SKIPPED}
    assert c["calls"]["by_role"] == {}
    assert _log_files(Path(os.environ["OPC_DATA_DIR"])) == []
