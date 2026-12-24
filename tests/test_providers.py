import json

import httpx
import pytest

from onedept.providers import calllog
from onedept.providers.base import BudgetExceeded, get_provider

KEY = "gw-sk-TESTKEY-should-never-appear"


@pytest.fixture
def gw_env(monkeypatch):
    monkeypatch.setenv("OPC_GATEWAY_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.setenv("OPC_GATEWAY_API_KEY", KEY)
    monkeypatch.setenv("OPC_BUDGET_RUN_CNY", "5")
    monkeypatch.setenv("OPC_BUDGET_TOTAL_CNY", "16")


def chat_ok(content='{"a": 1}', pt=1000, ct=200, rid="req-123"):
    return httpx.Response(200, json={"id": rid, "choices": [{"message": {"content": content}}],
                                     "usage": {"prompt_tokens": pt, "completion_tokens": ct}})


def test_mock_logs_whitelist_only(mock_provider):
    secret_text = "三号注塑机漏油，小王说的"
    res = mock_provider.chat_json("extract", [{"role": "user", "content": secret_text}], purpose="t",
                                  mock_fn=lambda: {"ok": True})
    assert res.ok and res.provider == "mock" and res.cost_cny == 0
    rows = calllog.read_all("mock")
    assert rows and set(rows[0]) <= set(calllog.WHITELIST)
    raw = calllog.log_path("mock").read_text(encoding="utf-8")
    assert secret_text not in raw and "漏油" not in raw
    assert calllog.read_all("gateway") == []


def test_gateway_success_cost_and_no_key_in_logs(gw_env):
    seen = {}

    def handler(req: httpx.Request):
        seen["auth"] = req.headers.get("authorization")
        body = json.loads(req.content)
        seen["model"] = body["model"]
        return chat_ok()

    p = get_provider("gateway", run_id="r1", transport=httpx.MockTransport(handler))
    res = p.chat_json("extract", [{"role": "user", "content": "原文：漏油"}], purpose="t")
    assert res.ok and res.data == {"a": 1} and res.request_id == "req-123"
    assert seen["model"] == "qwen3.8-flash" and seen["auth"] == f"Bearer {KEY}"   # D-018：抽取用 qwen3.8-flash
    # qwen3.8-flash: 0.88/M 输入, 2.97/M 输出
    assert abs(res.cost_cny - (1000 * 0.88 + 200 * 2.97) / 1e6) < 1e-9
    raw = calllog.log_path("gateway").read_text(encoding="utf-8")
    assert KEY not in raw and "漏油" not in raw
    assert set(calllog.read_all("gateway")[0]) <= set(calllog.WHITELIST)


def test_gateway_retry_then_success(gw_env, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(503) if calls["n"] < 3 else chat_ok()

    p = get_provider("gateway", run_id="r2", transport=httpx.MockTransport(handler))
    res = p.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t")
    assert res.ok and calls["n"] == 3
    statuses = [r["status"] for r in calllog.read_all("gateway")]
    assert statuses == ["error", "error", "ok"]


def test_gateway_fallback_only_when_allowed(gw_env, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)

    def handler(req):
        m = json.loads(req.content)["model"]
        return chat_ok() if m == "glm-5.3-flash" else httpx.Response(500)

    # D-018：抽取主模型 qwen3.8-flash，回退 glm-5.3-flash
    p = get_provider("gateway", run_id="r3", transport=httpx.MockTransport(handler))
    res = p.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t")
    assert res.ok and res.model == "glm-5.3-flash" and res.fallback_from == "qwen3.8-flash"
    p2 = get_provider("gateway", run_id="r4", allow_fallback=False, transport=httpx.MockTransport(handler))
    res2 = p2.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t")
    assert not res2.ok and res2.model == "qwen3.8-flash"


def test_invalid_output_is_failure(gw_env):
    p = get_provider("gateway", run_id="r5", transport=httpx.MockTransport(lambda r: chat_ok(content="不是 JSON")))
    res = p.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t")
    assert not res.ok and res.error_code == "invalid_output"


def test_budget_refuses_start_and_calls(gw_env, monkeypatch):
    monkeypatch.setenv("OPC_BUDGET_RUN_CNY", "0.001")
    p = get_provider("gateway", run_id="r6", transport=httpx.MockTransport(lambda r: chat_ok(pt=500000, ct=100000)))
    res = p.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t", max_tokens=10)
    assert res.ok  # 第一次：预估低于上限，实际花费 0.748 元
    with pytest.raises(BudgetExceeded):
        p.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t", max_tokens=10)
    assert calllog.read_all("gateway")[-1]["status"] == "budget_refused"
    monkeypatch.setenv("OPC_BUDGET_TOTAL_CNY", "0.5")
    with pytest.raises(BudgetExceeded):
        get_provider("gateway", run_id="r7", transport=httpx.MockTransport(lambda r: chat_ok()))


def test_gateway_requires_key(monkeypatch):
    from onedept.providers.base import ProviderError
    monkeypatch.setenv("OPC_GATEWAY_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.setenv("OPC_GATEWAY_API_KEY", "")
    with pytest.raises(ProviderError):
        get_provider("gateway")


def test_export_only_gateway(gw_env, tmp_path, mock_provider):
    mock_provider.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t", mock_fn=lambda: {})
    p = get_provider("gateway", run_id="r8", transport=httpx.MockTransport(lambda r: chat_ok()))
    p.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t")
    n = calllog.export_gateway_calls(tmp_path / "calls.jsonl")
    rows = [json.loads(l) for l in (tmp_path / "calls.jsonl").read_text().splitlines() if l]
    assert n == 1 and all(r["provider"] == "gateway" for r in rows)


def test_time_of_day_pricing():
    import datetime as dt
    from onedept.providers import pricing
    cst = dt.timezone(dt.timedelta(hours=8))
    busy = pricing.token_prices("deepseek-v4-pro", dt.datetime(2027, 1, 5, 10, 0, tzinfo=cst))
    idle = pricing.token_prices("deepseek-v4-pro", dt.datetime(2027, 1, 5, 23, 0, tzinfo=cst))
    assert busy == (9.9, 29.7) and idle == (4.95, 14.85)


# ---------------------------------------------------------------- D-014 §6：连通测试与脱敏导出

def _gw_rows(tmp_path, **extra):
    rows = [{"ts": "2027-01-04T10:00:00+08:00", "provider": "gateway", "run_id": "e1-x", "role": "extract", "purpose": "t",
             "model": "glm-5.3-flash", "status": "ok", "request_id": "req-1", "latency_ms": 900, "prompt_tokens": 800,
             "completion_tokens": 120, "cost_cny": 0.0011, "fallback_from": None, "error_code": None, "attempt": 1,
             "prompt": "三号注塑机漏油（不该出现在导出里）"},
            {"ts": "2027-01-04T10:01:00+08:00", "provider": "gateway", "run_id": "e2-y", "role": "detective", "purpose": "t",
             "model": "glm-5.3-flash", "status": "ok", "request_id": "req-2", "latency_ms": 2100, "prompt_tokens": 5000,
             "completion_tokens": 600, "cost_cny": 0.0062, "fallback_from": None, "error_code": None, "attempt": 1}]
    rows[-1].update(extra)
    p = tmp_path / "calls.jsonl"
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return p


def test_export_whitelist_and_summary(tmp_path):
    from onedept.providers import export
    s = export.export(tmp_path / "out", input_path=_gw_rows(tmp_path))
    body = (tmp_path / "out" / "calls.jsonl").read_text(encoding="utf-8")
    assert "漏油" not in body and '"prompt"' not in body
    assert all(set(json.loads(l)) <= set(calllog.WHITELIST) for l in body.splitlines() if l)
    assert s["rows"] == 2 and s["by_role"]["detective"]["calls"] == 1 and abs(s["cost_cny_total"] - 0.0073) < 1e-9
    assert s["run_ids"] == ["e1-x", "e2-y"] and len(s["calls_jsonl_sha256"]) == 64
    s2 = export.export(tmp_path / "out2", run_ids=["e2-y"], input_path=_gw_rows(tmp_path))
    assert s2["rows"] == 1


@pytest.mark.parametrize("bad", [{"provider": "mock"}, {"provider": "offline"}, {"request_id": "mock-0123456789ab"},
                                 {"error_code": "sk-ABCDEFGHIJKLMNOPQRST"}, {"status": "weird"}])
def test_export_refuses_mock_and_keylike_rows(tmp_path, bad):
    """混入 mock / 统计模式行、mock 请求编号、像 Key 的字段：整份拒收，不写任何文件。"""
    from onedept.providers import export
    with pytest.raises(export.ExportRefused):
        export.export(tmp_path / "out", input_path=_gw_rows(tmp_path, **bad))
    assert not (tmp_path / "out").exists()
    assert export.main(["--out", str(tmp_path / "o3"), "--input", str(_gw_rows(tmp_path, **bad))]) == 1
    assert not (tmp_path / "o3").exists()


def test_export_cli_default_log_never_contains_mock(gw_env, tmp_path, mock_provider):
    from onedept.providers import export
    mock_provider.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t", mock_fn=lambda: {})
    with pytest.raises(export.ExportRefused):          # 只有 mock 调用时：没有可导出的平台调用记录
        export.export(tmp_path / "o")
    p = get_provider("gateway", run_id="r9", transport=httpx.MockTransport(lambda r: chat_ok()))
    p.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t")
    assert export.main(["--out", str(tmp_path / "o")]) == 0
    rows = [json.loads(l) for l in (tmp_path / "o" / "calls.jsonl").read_text().splitlines() if l]
    assert len(rows) == 1 and rows[0]["provider"] == "gateway"


def test_connectivity_check(gw_env, tmp_path):
    """连通测试：回读模型列表原样存档、核对配置里的模型都在列表里、1 次最小调用进 gateway 日志；Key 不落盘。"""
    from onedept import config
    from onedept.providers import check
    roles = config.ModelRoles.load()
    ids = sorted(set(roles.models.values()) | set(roles.fallbacks.values()))

    def handler(req: httpx.Request):
        if req.method == "GET" and req.url.path.endswith("/models"):
            return httpx.Response(200, json={"object": "list", "data": [{"id": m} for m in ids]})
        return chat_ok(content='{"ok": true}', pt=20, ct=5, rid="req-check")

    rep = check.run(tmp_path / "chk", transport=httpx.MockTransport(handler))
    assert rep["pass"] and rep["configured_missing_from_list"] == {} and rep["call"]["request_id"] == "req-check"
    assert json.loads((tmp_path / "chk" / "models.json").read_text())["data"][0]["id"] == ids[0]
    for f in ("models.json", "check.json"):
        assert KEY not in (tmp_path / "chk" / f).read_text(encoding="utf-8")
    rows = calllog.read_all("gateway")
    assert len(rows) == 1 and rows[0]["purpose"] == "connectivity_check"
    # 列表里缺配置的模型：不通过；--no-call 不发调用
    rep2 = check.run(tmp_path / "chk2", no_call=True,
                     transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": [{"id": "glm-5.3-flash"}]})))
    assert not rep2["pass"] and rep2["call"] is None and "judge" in rep2["configured_missing_from_list"]
    assert len(calllog.read_all("gateway")) == 1


def test_env_file_override_for_snapshot_runs(tmp_path, monkeypatch):
    """快照里不含密钥：OPC_ENV_FILE 指回 dev/.env.local；进程环境仍然优先。"""
    from onedept import config
    f = tmp_path / "env.local"
    f.write_text("OPC_GATEWAY_BASE_URL=https://example.invalid/v1\nOPC_BUDGET_TOTAL_CNY=7\n", encoding="utf-8")
    monkeypatch.delenv("OPC_GATEWAY_BASE_URL", raising=False)
    monkeypatch.delenv("OPC_BUDGET_TOTAL_CNY", raising=False)
    monkeypatch.setenv("OPC_ENV_FILE", str(f))
    assert config.env_file() == f
    assert config.env("OPC_GATEWAY_BASE_URL") == "https://example.invalid/v1"
    assert config.budget_caps()[1] == 7.0
    monkeypatch.setenv("OPC_BUDGET_TOTAL_CNY", "9")
    assert config.budget_caps()[1] == 9.0
    monkeypatch.delenv("OPC_ENV_FILE")
    assert config.env_file() == config.DEV_DIR / ".env.local"


def test_connectivity_check_without_key_exits_cleanly(tmp_path, monkeypatch, capsys):
    """Key 没到位时第 1 步不发请求、不留产物，退出码 2，不打印堆栈。"""
    from onedept.providers import check
    monkeypatch.setenv("OPC_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("OPC_GATEWAY_BASE_URL", "https://example.invalid/v1")
    monkeypatch.delenv("OPC_GATEWAY_API_KEY", raising=False)
    assert check.main(["--out", str(tmp_path / "chk")]) == 2
    err = capsys.readouterr().err
    assert "no_key" in err and "Traceback" not in err
    assert not (tmp_path / "chk" / "check.json").exists()


@pytest.mark.parametrize("field", ["error_code", "request_id", "run_id"])
def test_export_refuses_gk_key(tmp_path, field):
    """平台实际发放的 Key 是 gk_ 开头（D-017 §2a）：任一字段出现这种形态，整份拒收、不写文件。伪造值，运行时拼出。"""
    from onedept.providers import export
    fake = "gk_" + "Fak3Valu3" * 3
    with pytest.raises(export.ExportRefused):
        export.export(tmp_path / "out", input_path=_gw_rows(tmp_path, **{field: fake}))
    assert not (tmp_path / "out").exists()

