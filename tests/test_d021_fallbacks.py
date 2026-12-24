"""D-021：429 退避 2 / 5 / 10 秒（有 Retry-After 按它等）；抽取退回规则在 run_meta 与判题里看得见。

平台响应用 httpx.MockTransport 构造，等待用替身 time.sleep 记下来，不真的等；不发真实请求。
E1、E2 用 mock provider，让指定的抽取调用返回 http_429 失败（模拟重试后仍被限流）。
"""
import datetime as dt
import email.utils
import json
from pathlib import Path

import httpx
import pytest

from onedept.evals import fallbacks
from onedept.intake import pipeline
from onedept.providers import calllog
from onedept.providers.base import CallResult, Provider, get_provider

DEV = Path(__file__).resolve().parent.parent
SCENES = DEV / "scenes" / "dev"
FAKE_KEY = "gk_" + "TestOnly" * 3
CST = dt.timezone(dt.timedelta(hours=8))


@pytest.fixture
def gw(monkeypatch):
    monkeypatch.setenv("OPC_GATEWAY_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.setenv("OPC_GATEWAY_API_KEY", FAKE_KEY)
    monkeypatch.setenv("OPC_BUDGET_RUN_CNY", "5")
    monkeypatch.setenv("OPC_BUDGET_TOTAL_CNY", "16")
    waits = []
    monkeypatch.setattr("time.sleep", lambda s: waits.append(s))
    return waits


def ok_body(content='{"a": 1}'):
    return httpx.Response(200, json={"id": "req-1", "choices": [{"index": 0, "finish_reason": "stop",
                                                                 "message": {"role": "assistant", "content": content}}],
                                     "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60}})


def seq_transport(responses):
    """按顺序返回响应；用完后一直返回最后一个。"""
    n = {"i": 0}

    def h(req):
        i = min(n["i"], len(responses) - 1)
        n["i"] += 1
        r = responses[i]
        return r() if callable(r) else r
    return httpx.MockTransport(h), n


def r429(headers=None):
    return lambda: httpx.Response(429, json={"error": {"code": "rate_limit"}}, headers=headers or {})


# ------------------------------------------------------------------ a. 429 退避

def test_429_backoff_2_5_10_then_success(gw):
    tr, n = seq_transport([r429(), r429(), r429(), ok_body])
    res = get_provider("gateway", run_id="d021-a", transport=tr).chat_json(
        "extract", [{"role": "user", "content": "x"}], purpose="t")
    assert res.ok and n["i"] == 4
    assert gw == [2.0, 5.0, 10.0] and res.extra["retry_waits_s"] == [2.0, 5.0, 10.0]
    rows = calllog.read_all("gateway")
    assert [(r["attempt"], r["error_code"]) for r in rows] == [(1, "http_429"), (2, "http_429"), (3, "http_429"),
                                                               (4, None)]


def test_429_gives_up_after_three_retries(gw):
    tr, n = seq_transport([r429()])
    res = get_provider("gateway", run_id="d021-b", allow_fallback=False, transport=tr).chat_json(
        "extract", [{"role": "user", "content": "x"}], purpose="t")
    assert not res.ok and res.error_code == "http_429" and n["i"] == 4
    assert gw == [2.0, 5.0, 10.0]


def test_retry_after_seconds_is_honored_and_capped(gw):
    tr, n = seq_transport([r429({"Retry-After": "7"}), r429({"Retry-After": "120"}), r429({"Retry-After": "abc"}),
                           ok_body])
    res = get_provider("gateway", run_id="d021-c", transport=tr).chat_json(
        "extract", [{"role": "user", "content": "x"}], purpose="t")
    assert res.ok and gw == [7.0, 60.0, 10.0]       # 按它等；超过 60 秒按 60；解析不了按 2/5/10 的第 3 档


def test_retry_after_http_date(gw):
    when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=30)
    tr, _ = seq_transport([r429({"Retry-After": email.utils.format_datetime(when, usegmt=True)}), ok_body])
    res = get_provider("gateway", run_id="d021-d", transport=tr).chat_json(
        "extract", [{"role": "user", "content": "x"}], purpose="t")
    assert res.ok and len(gw) == 1 and 25.0 <= gw[0] <= 31.0


def test_other_errors_keep_two_retries(gw):
    tr, n = seq_transport([lambda: httpx.Response(503)])
    res = get_provider("gateway", run_id="d021-e", allow_fallback=False, transport=tr).chat_json(
        "extract", [{"role": "user", "content": "x"}], purpose="t")
    assert not res.ok and n["i"] == 3 and gw == [0.8, 1.6]


def test_429_backoff_applies_to_embed_too(gw):
    emb = lambda: httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2]}],
                                            "usage": {"prompt_tokens": 3}})
    tr, n = seq_transport([r429(), emb])
    res = get_provider("gateway", run_id="d021-f", transport=tr).embed(["x"], purpose="t")
    assert res.ok and gw == [2.0]


def test_insufficient_balance_still_not_retried(gw):
    from onedept.providers.base import InsufficientBalance
    tr, n = seq_transport([lambda: httpx.Response(429, json={"error": {"code": "insufficient_balance"}})])
    with pytest.raises(InsufficientBalance):
        get_provider("gateway", run_id="d021-g", transport=tr).chat_json(
            "extract", [{"role": "user", "content": "x"}], purpose="t")
    assert n["i"] == 1 and gw == []


# ------------------------------------------------------------------ b. 退回规则看得见：抽取与流水线

class FlakyExtract(Provider):
    """抽取调用按顺序给结果：None 表示该次调用以 error_code 失败（模拟重试后仍限流）；dict 为模型输出。"""
    name = "mock"

    def __init__(self, outputs, error_code="http_429"):
        super().__init__(run_id="d021-flaky")
        self.outputs, self.error_code = list(outputs), error_code

    def chat_json(self, role, messages, *, purpose, mock_fn=None, max_tokens=800, temperature=0.0):
        out = self.outputs.pop(0) if self.outputs else None
        if out is None:
            return CallResult(ok=False, provider="mock", model="m", request_id="x", error_code=self.error_code)
        return CallResult(ok=True, provider="gateway", model="m", request_id="y", data=out)


NOON = dt.datetime(2027, 1, 5, 12, 0, tzinfo=CST)


def test_extraction_records_fallback_reason(db, fac):
    r = pipeline.submit_report(db, FlakyExtract([None]), text="二号冲床送料卡料", reporter="OP08", reported_at=NOON,
                               fac=fac)
    ex = r.ticket["extraction"]
    assert ex["source"] == "fallback" and ex["fallback_reasons"] == ["http_429"]
    assert fallbacks.reasons_of(ex) == ["http_429"]


def test_fallback_reason_survives_successful_reextraction(db, fac):
    """第一次抽取退回、追问后重新抽取成功：最终来源是 model，但这份上报仍算受影响。"""
    p = FlakyExtract([None, {"equipment": "IM-02", "symptom": "温度报警", "symptom_stated": True,
                             "urgency": "medium", "clues": []}])
    r = pipeline.submit_report(db, p, text="2号注塑机你来看看", reporter="OP01", reported_at=NOON, fac=fac)
    assert r.status == "need_followup" and r.field == "symptom"
    r2 = pipeline.answer_followup(db, p, r.draft_id, "温度报警", fac=fac)
    ex = r2.ticket["extraction"]
    assert ex["source"] == "model" and ex["fallback_reasons"] == ["http_429"]


def test_reasons_of_old_runs_and_by_design_sources():
    assert fallbacks.reasons_of({"source": "fallback"}) == [fallbacks.UNRECORDED]
    assert fallbacks.reasons_of({"source": "mock"}) == []
    assert fallbacks.reasons_of({"source": "offline"}) == []
    assert fallbacks.summary_line({"fallback_items": 0}) == "抽取退回规则：0 条"
    line = fallbacks.summary_line({"fallback_items": 3, "fallback_by_reason": {"http_429": 2, "timeout": 1}})
    assert "3 条" in line and "http_429 2" in line and "timeout 1" in line and fallbacks.AFFECTED_LABEL in line


# ------------------------------------------------------------------ b. E1：run_meta 与判题

def _flaky_mock(monkeypatch, fail_if):
    """mock 跑评测，抽取调用在 fail_if(用户消息) 为真时返回 http_429 失败。"""
    from onedept.providers import base
    real = base.get_provider

    def wrap(name, **kw):
        p = real("mock", **kw)
        orig = p.chat_json

        def chat_json(r, messages, *a, **k):
            if r == "extract" and fail_if(messages[-1]["content"]):
                return CallResult(ok=False, provider="mock", model=p.roles.model_for(r),
                                  request_id="local-429", error_code="http_429")
            return orig(r, messages, *a, **k)
        p.chat_json = chat_json
        return p
    monkeypatch.setattr(base, "get_provider", wrap)


def _e1_items(tmp_path) -> Path:
    src = (DEV / "e1/dev/e1-dev.jsonl").read_text(encoding="utf-8").splitlines()
    f = tmp_path / "items" / "e1-d021.jsonl"
    f.parent.mkdir(parents=True)
    f.write_text("\n".join(src[:6]) + "\n", encoding="utf-8")
    return f


def test_e1_run_meta_and_judge_show_fallbacks(tmp_path, monkeypatch, capsys):
    from onedept.evals import e1
    items = _e1_items(tmp_path)
    texts = [json.loads(l)["input"]["text"] for l in items.read_text(encoding="utf-8").splitlines()]
    bad = {texts[0], texts[3]}
    _flaky_mock(monkeypatch, lambda content: any(t in content for t in bad))
    out = tmp_path / "run"
    meta = e1.run(str(items), "mock", str(out))
    fb = meta["extraction_fallback"]
    assert fb["fallback_items"] == 2 and fb["fallback_by_reason"] == {"http_429": 2} and fb["affected"] is True
    assert meta["status"] == "ok"                     # 计分照旧：产品照常建单
    preds = [json.loads(l) for l in (out / "predictions.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert sum(p["extraction_fallback_reasons"] == ["http_429"] for p in preds) == 2

    rep = e1.judge(str(items), str(out))
    assert rep["extraction_fallback"]["fallback_items"] == 2 and rep["extraction_fallback"]["consistent"] is True
    assert rep["counts"]["errors"] == 0
    e1.main(["judge", "--items", str(items), "--run", str(out)])
    printed = capsys.readouterr().out
    assert "抽取退回规则：2 条（http_429 2）——受限流 / 调用失败影响" in printed and "与运行记录一致" in printed

    # 旧运行：predictions 没有原因、run_meta 没有这项 → 按 source 数，标「旧运行」
    for_old = [{k: v for k, v in p.items() if k != "extraction_fallback_reasons"} for p in preds]
    (out / "predictions.jsonl").write_text("\n".join(json.dumps(p, ensure_ascii=False) for p in for_old) + "\n",
                                           encoding="utf-8")
    mp = out / "run_meta.json"
    m = json.loads(mp.read_text(encoding="utf-8"))
    m.pop("extraction_fallback")
    mp.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    old = e1.judge(str(items), str(out))["extraction_fallback"]
    assert old["fallback_items"] == 2 and old["fallback_by_reason"] == {fallbacks.UNRECORDED: 2}
    assert old["consistent"] is None


def test_e1_no_fallback_prints_zero(tmp_path, capsys):
    from onedept.evals import e1
    items = _e1_items(tmp_path)
    out = tmp_path / "run"
    meta = e1.run(str(items), "mock", str(out))
    assert meta["extraction_fallback"]["fallback_items"] == 0
    assert meta["extraction_fallback"]["sources"] == {"mock": 6}
    e1.main(["judge", "--items", str(items), "--run", str(out)])
    printed = capsys.readouterr().out
    assert "抽取退回规则：0 条；与运行记录一致" in printed and "受限流" not in printed


# ------------------------------------------------------------------ b. E2：run_meta 与判题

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
    out.mkdir(parents=True, exist_ok=True)
    (out / src).write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    return out


def test_e2_run_meta_and_judge_show_fallbacks(tmp_path, monkeypatch, capsys):
    from onedept.evals import e2
    n = {"extract": 0}

    def every_fifth(content):
        n["extract"] += 1
        return n["extract"] % 5 == 0
    _flaky_mock(monkeypatch, every_fifth)
    sc = _short("dev-001-night-air.json", 14, tmp_path / "scenes")
    run = tmp_path / "run"
    meta = e2.run(str(sc), "mock", str(run), systems=["detective", "b2"], policy="observe")
    assert meta["status"] == "ok"
    ps = meta["per_scene"]["dev-001-night-air"]["extraction_fallback"]
    top = meta["extraction_fallback"]
    assert top["fallback_items"] == ps["fallback_items"] > 0
    assert set(top["fallback_by_reason"]) == {"http_429"} and top["affected"] is True
    assert sum(top["sources"].values()) == meta["per_scene"]["dev-001-night-air"]["reports"]

    rep = e2.judge(str(sc), str(run))
    fb = rep["extraction_fallback"]
    assert fb["fallback_items"] == fb["from_run_meta"] == top["fallback_items"] and fb["consistent"] is True
    assert fb["per_scene"] == {"dev-001-night-air": top["fallback_items"]}
    e2._print_report(rep)
    out = capsys.readouterr().out
    assert f"抽取退回规则：{top['fallback_items']} 条上报（http_429" in out and "受限流 / 调用失败影响" in out
    assert "与运行记录一致" in out

    # 旧运行没有这项：照常判题，从 timeline.db 数，标明无法核对
    mp = run / "run_meta.json"
    m = json.loads(mp.read_text(encoding="utf-8"))
    m.pop("extraction_fallback")
    mp.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    old = e2.judge(str(sc), str(run))["extraction_fallback"]
    assert old["consistent"] is None and old["fallback_items"] == top["fallback_items"]


def test_e2_no_fallback_lists_zero(tmp_path):
    from onedept.evals import e2
    sc = _short("dev-001-night-air.json", 14, tmp_path / "scenes")
    meta = e2.run(str(sc), "mock", str(tmp_path / "run"), systems=["detective"], policy="observe")
    assert meta["extraction_fallback"]["fallback_items"] == 0 and meta["extraction_fallback"]["affected"] is False
    fb = e2.judge(str(sc), str(tmp_path / "run"))["extraction_fallback"]
    assert fb["fallback_items"] == 0 and fb["consistent"] is True
