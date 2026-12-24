"""D-017：Key 到位后第 1 步暴露的问题。

- §2b 平台余额不足（HTTP 402 / insufficient_balance）：不重试、不回退；产品入口返回 402；
  E1、E2、卡组构建整次运行立即中止，status 记「aborted: 平台余额不足」，不逐晚失败后跑完。
- §2c 输出解析：finish_reason = length 单独记 output_truncated；剥掉 ```json 围栏与 <think> 推理段；
  正文可以是分段列表；推理 token 记下来；各角色 max_tokens 留足余量；连通测试 max_tokens 64 并记 finish_reason。

平台响应都用 httpx.MockTransport 按 OpenAI 兼容格式的常见变体构造，不发真实请求；Key 是运行时拼出的伪造值。
真实响应的结构等余额到位后由思考对话转来，再补一条按真实结构写的测试。
"""
import json
from pathlib import Path

import httpx
import pytest

from onedept.providers import calllog
from onedept.providers.base import MAX_TOKENS, BudgetExceeded, InsufficientBalance, get_provider

DEV = Path(__file__).resolve().parent.parent
SCENES = DEV / "scenes" / "dev"
FAKE_KEY = "gk_" + "TestOnly" * 3
# D-017 记录的平台 402 响应体结构（message 为测试文字）
BALANCE_BODY = {"error": {"code": "insufficient_balance", "message": "余额不足（测试）", "type": "insufficient_balance"}}


@pytest.fixture
def gw(monkeypatch):
    monkeypatch.setenv("OPC_GATEWAY_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.setenv("OPC_GATEWAY_API_KEY", FAKE_KEY)
    monkeypatch.setenv("OPC_BUDGET_RUN_CNY", "5")
    monkeypatch.setenv("OPC_BUDGET_TOTAL_CNY", "16")
    monkeypatch.setattr("time.sleep", lambda s: None)


def chat(content, finish="stop", pt=40, ct=20, rid="req-1", usage_extra=None, **msg_extra):
    msg = {"role": "assistant", "content": content, **msg_extra}
    usage = {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct, **(usage_extra or {})}
    return httpx.Response(200, json={"id": rid, "object": "chat.completion",
                                     "choices": [{"index": 0, "message": msg, "finish_reason": finish}], "usage": usage})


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


# ------------------------------------------------------------------ §2b 余额不足

@pytest.mark.parametrize("make", [
    lambda: httpx.Response(402, json=BALANCE_BODY),                                     # D-017 实测的形态
    lambda: httpx.Response(402, text="Payment Required"),                               # 402 不带响应体也算
    lambda: httpx.Response(429, json=BALANCE_BODY),                                     # 429 本来会重试；带余额不足代码就不重试
    lambda: httpx.Response(403, json={"error": {"code": "x", "type": "insufficient_quota"}}),
], ids=["402-body", "402-bare", "429-body", "403-quota"])
def test_insufficient_balance_no_retry_no_fallback(gw, make):
    n = {"calls": 0}

    def h(req):
        n["calls"] += 1
        return make()

    p = get_provider("gateway", run_id="bal-1", allow_fallback=True, transport=httpx.MockTransport(h))
    with pytest.raises(InsufficientBalance) as ei:
        p.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t")
    assert n["calls"] == 1                                   # 不重试、也不换回退模型
    assert isinstance(ei.value, BudgetExceeded) and ei.value.result.error_code == "insufficient_balance"
    rows = calllog.read_all("gateway")
    assert [(r["status"], r["error_code"]) for r in rows] == [("error", "insufficient_balance")]
    assert FAKE_KEY not in calllog.log_path("gateway").read_text(encoding="utf-8")


def test_other_errors_still_retry(gw):
    """余额判断只认 402 与余额代码：普通 429 照旧重试。"""
    n = {"calls": 0}

    def h(req):
        n["calls"] += 1
        return httpx.Response(429, json={"error": {"code": "rate_limit"}}) if n["calls"] < 2 else chat('{"a": 1}')

    p = get_provider("gateway", run_id="bal-2", allow_fallback=False, transport=httpx.MockTransport(h))
    assert p.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t").ok and n["calls"] == 2


def test_app_returns_402_with_balance_reason(gw, tmp_path):
    from fastapi.testclient import TestClient

    from onedept.web.app import create_app
    p = get_provider("gateway", run_id="bal-3", transport=httpx.MockTransport(lambda r: httpx.Response(402, json=BALANCE_BODY)))
    c = TestClient(create_app(str(tmp_path / "a.db"), provider=p))
    r = c.post("/api/reports", json={"text": "3号注塑机液压站漏油，停了", "reported_at": "2027-01-05T02:30:00+08:00"})
    assert r.status_code == 402 and r.json()["detail"].startswith("平台余额不足")


def _patch_gateway(monkeypatch, handler):
    from onedept.providers import base
    real = base.get_provider
    monkeypatch.setattr(base, "get_provider", lambda name, **kw: real(name, transport=httpx.MockTransport(handler), **kw))


def test_e1_aborts_on_insufficient_balance(gw, tmp_path, monkeypatch):
    from onedept.evals import e1 as e1mod
    n = {"calls": 0}

    def h(req):
        n["calls"] += 1
        return httpx.Response(402, json=BALANCE_BODY)

    _patch_gateway(monkeypatch, h)
    items = tmp_path / "items.jsonl"
    rows = [{"schema_version": "e1item/1", "item_id": f"bal-{i}", "kind": "report", "synthetic": True,
             "input": {"text": f"{i + 1}号注塑机液压站漏油，停了", "reported_at": "2027-01-05T02:30:00+08:00"},
             "expected": {"equipment": f"IM-0{i + 1}", "stopped": True}, "tags": ["合成"]} for i in range(3)]
    items.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    meta = e1mod.run(str(items), "gateway", str(tmp_path / "run"))
    assert meta["status"] == "aborted: 平台余额不足"
    assert meta["items_done"] == 1 and n["calls"] == 1      # 第一条就停，后两条不再发请求


def _broke_on(monkeypatch, role: str, after: int = 0):
    """mock 跑其余调用；指定角色的前 after 次照常，之后平台余额不足（模拟跑到一半没钱了）。"""
    from onedept.providers import base
    real = base.get_provider
    seen = {"raised": 0, "calls": 0}

    def broke(name, **kw):
        p = real("mock", **kw)
        orig = p.chat_json

        def chat_json(r, *a, **k):
            if r == role:
                seen["calls"] += 1
                if seen["calls"] > after:
                    seen["raised"] += 1
                    raise base.InsufficientBalance(f"{r} 返回余额不足（测试）")
            return orig(r, *a, **k)
        p.chat_json = chat_json
        return p
    monkeypatch.setattr(base, "get_provider", broke)
    return seen


def test_e2_night_balance_aborts_whole_run(tmp_path, monkeypatch):
    """侦探那一晚余额不足：整次运行中止，不能记成这一晚失败、接着跑完（那样会被判成「未发现」）。"""
    from onedept.evals import e2
    seen = _broke_on(monkeypatch, "detective", after=3)       # 前 3 晚有钱，第 4 晚没钱
    sc = _short("dev-001-night-air.json", 16, tmp_path / "scenes")
    run = tmp_path / "run"
    meta = e2.run(str(sc), "mock", str(run), systems=["detective", "b1"], policy="observe")
    assert seen["raised"] == 1 and meta["status"] == "aborted: 平台余额不足"
    nights = [json.loads(l) for l in (run / "dev-001-night-air" / "detective" / "nights.jsonl")
              .read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(nights) == 3 and all(n["status"] == "ok" for n in nights)      # 没有「失败的一晚」，也没有往后跑
    with pytest.raises(SystemExit, match="运行未完成"):          # 中止的运行不能拿去判题
        e2.judge(str(sc), str(run))


def test_deck_build_aborts_on_balance(tmp_path, monkeypatch):
    from onedept.demo import deck as deckmod
    _broke_on(monkeypatch, "detective")
    sc = _short("dev-001-night-air.json", 16, tmp_path / "scenes")
    out = tmp_path / "decks" / "d1"
    out.mkdir(parents=True)
    (out / "deck.json").write_text('{"旧": "卡组"}', encoding="utf-8")
    (out.parent / "index.json").write_text(json.dumps({"decks": [{"deck_id": "d1"}, {"deck_id": "other"}]}),
                                           encoding="utf-8")
    with pytest.raises(SystemExit, match="平台余额不足"):
        deckmod.build(str(sc), ["dev-001-night-air"], "mock", str(out), strengths=[])
    st = json.loads((out / "build_status.json").read_text(encoding="utf-8"))
    assert st["status"] == "aborted: 平台余额不足" and st["aborted_card"] == "C1" and st["cards_done"] == []
    assert not (out / "deck.json").exists() and (out / "deck-before-abort.json").exists()
    assert [d["deck_id"] for d in json.loads((out.parent / "index.json").read_text())["decks"]] == ["other"]


def test_e2_judge_cli_stops_on_balance(tmp_path, monkeypatch, capsys):
    """判题模型余额不足：不出报告、退出码 1，不把没判的记成未命中。"""
    from onedept.evals import e2

    def boom(*a, **k):
        raise InsufficientBalance("judge 返回余额不足（测试）")
    monkeypatch.setattr(e2, "judge", boom)
    out = tmp_path / "judge.json"
    assert e2.main(["judge", "--scenes", str(tmp_path), "--runs", str(tmp_path), "--out", str(out)]) == 1
    assert not out.exists() and "平台余额不足" in capsys.readouterr().err


# ------------------------------------------------------------------ §2c 输出解析与 max_tokens

@pytest.mark.parametrize("msg,finish,usage_extra,ok,data,code", [
    ({"content": '```json\n{"a": 1}\n```'}, "stop", {}, True, {"a": 1}, None),
    ({"content": '<think>先想想 {"a": 0}</think>\n{"a": 1}'}, "stop", {}, True, {"a": 1}, None),
    ({"content": [{"type": "text", "text": '{"a": 1}'}]}, "stop", {}, True, {"a": 1}, None),
    ({"content": '{"a": 1}', "reasoning_content": "用户要 JSON，直接给"}, "stop",
     {"completion_tokens_details": {"reasoning_tokens": 12}}, True, {"a": 1}, None),
    ({"content": '{"a": '}, "length", {}, False, None, "output_truncated"),
    ({"content": None, "reasoning_content": "想了很久还没想完"}, "length",
     {"completion_tokens_details": {"reasoning_tokens": 64}}, False, None, "output_truncated"),
    ({"content": '{"a": 1}'}, "length", {}, False, None, "output_truncated"),     # 写满上限：能解析也不收
    ({"content": "<think>没想完"}, "stop", {}, False, None, "invalid_output"),
    ({"content": "不是 JSON"}, "stop", {}, False, None, "invalid_output"),
], ids=["fence", "think-inline", "content-parts", "reasoning-field", "truncated", "reasoning-ate-budget",
        "length-parseable", "unclosed-think", "plain-text"])
def test_chat_output_variants(gw, msg, finish, usage_extra, ok, data, code):
    extra = dict(msg)
    content = extra.pop("content")
    p = get_provider("gateway", run_id="parse", transport=httpx.MockTransport(
        lambda r: chat(content, finish=finish, usage_extra=usage_extra, **extra)))
    res = p.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t")
    assert res.ok is ok and res.error_code == code and res.extra["finish_reason"] == finish
    if ok:
        assert res.data == data
    row = calllog.read_all("gateway")[-1]
    assert row["status"] == ("ok" if ok else "invalid_output") and row["error_code"] == code


def test_reasoning_tokens_recorded(gw):
    p = get_provider("gateway", run_id="rt", transport=httpx.MockTransport(lambda r: chat(
        '{"a": 1}', usage_extra={"completion_tokens_details": {"reasoning_tokens": 12}}, reasoning_content="想一想")))
    res = p.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t")
    assert res.ok and res.extra["reasoning_tokens"] == 12 and res.extra["reasoning_chars"] == 3


def test_role_max_tokens_headroom_and_used(gw):
    # 开发场景 mock 干跑里各角色输出的最大估算 token（D-017 §2c 定上限时用的数）
    mock_max = {"extract": 197, "detective": 1153, "baseline_b2": 910}
    for role, v in mock_max.items():
        assert MAX_TOKENS[role] >= 2.5 * v, role
    assert MAX_TOKENS["detective"] == MAX_TOKENS["baseline_b2"]      # B2 与侦探同模型、同上限
    assert MAX_TOKENS["check"] == 64
    seen = {}

    def h(req):
        seen.update(json.loads(req.content))
        return chat('{"equipment": "IM-03"}')

    from onedept.intake.extract import extract
    extract("3号注塑机漏油", None, None, get_provider("gateway", run_id="mt", transport=httpx.MockTransport(h)))
    assert seen["max_tokens"] == MAX_TOKENS["extract"]


def _check_handler(chat_resp):
    from onedept import config
    roles = config.ModelRoles.load()
    ids = sorted(set(roles.models.values()) | set(roles.fallbacks.values()))
    seen = {}

    def h(req):
        if req.method == "GET":
            return httpx.Response(200, json={"object": "list", "data": [{"id": i} for i in ids]})
        seen["body"] = json.loads(req.content)
        return chat_resp()
    return h, seen


@pytest.mark.parametrize("resp,passed,code,finish,why", [
    (lambda: chat('{"ok": true}', ct=5), True, None, "stop", None),
    (lambda: chat('{"ok"', finish="length", ct=64), False, "output_truncated", "length", "截断"),
    (lambda: httpx.Response(402, json=BALANCE_BODY), False, "insufficient_balance", None, "余额不足"),
], ids=["ok", "truncated", "no-balance"])
def test_connectivity_check_records_finish_reason(gw, tmp_path, resp, passed, code, finish, why):
    from onedept.providers import check
    h, seen = _check_handler(resp)
    rep = check.run(tmp_path / "chk", transport=httpx.MockTransport(h))
    c = rep["call"]
    assert seen["body"]["max_tokens"] == 64
    assert rep["pass"] is passed and c["error_code"] == code and c["finish_reason"] == finish
    assert (c["failure_reason"] is None) if why is None else (why in c["failure_reason"])
    saved = (tmp_path / "chk" / "check.json").read_text(encoding="utf-8")
    assert json.loads(saved)["call"]["max_tokens"] == 64 and FAKE_KEY not in saved
    assert len(calllog.read_all("gateway")) == 1
