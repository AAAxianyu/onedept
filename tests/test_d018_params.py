"""D-018：按角色、按模型附加请求参数（glm 关推理 thinking.type = disabled，qwen 关推理 enable_thinking = false）。

- 默认配置（D-018 本人裁定）：抽取 qwen3.8-flash 关推理、回退 glm-5.3-flash 关推理；侦探、B2、核查回报解析
  glm-5.3-flash 关推理；判题 qwen3.8-max。回退模型带它自己的参数；连通测试用 extract 角色的同一套参数。
- 只改 config/models.json 一处就能换抽取模型（这里验证换回 glm-5.3-flash）。
- 响应按思考对话实测转来的真实结构构造：message 有 content / reasoning_content / role；
  usage.completion_tokens_details.reasoning_tokens、usage.prompt_tokens_details.cached_tokens；
  qwen 关推理时没有 reasoning_content 键，usage 里多 text_tokens；finish_reason 为 stop 或 length。
不发平台请求，Key 为运行时拼出的伪造值。
"""
import hashlib
import json
import shutil

import httpx
import pytest

from onedept import config
from onedept.providers import calllog
from onedept.providers.base import get_provider

FAKE_KEY = "gk_" + "TestOnly" * 3
GLM_OFF = {"thinking": {"type": "disabled"}}
QWEN_OFF = {"enable_thinking": False}


@pytest.fixture
def gw(monkeypatch):
    monkeypatch.setenv("OPC_GATEWAY_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.setenv("OPC_GATEWAY_API_KEY", FAKE_KEY)
    monkeypatch.setenv("OPC_BUDGET_RUN_CNY", "5")
    monkeypatch.setenv("OPC_BUDGET_TOTAL_CNY", "16")
    monkeypatch.setattr("time.sleep", lambda s: None)


def ok_body(content='{"a": 1}', rid="req-1"):
    return httpx.Response(200, json={"id": rid, "choices": [{"index": 0, "finish_reason": "stop",
                                                             "message": {"role": "assistant", "content": content,
                                                                         "reasoning_content": ""}}],
                                     "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60}})


def capture(bodies: list, reply=lambda body: ok_body()):
    def h(req):
        body = json.loads(req.content)
        bodies.append(body)
        return reply(body)
    return httpx.MockTransport(h)


def _config_copy(tmp_path, monkeypatch, edit) -> dict:
    """复制 config/ 到临时目录，只改 models.json，再让程序读这份配置（模拟「只改 config/models.json 一处」）。"""
    d = tmp_path / "config"
    shutil.copytree(config.CONFIG_DIR, d)
    data = json.loads((d / "models.json").read_text(encoding="utf-8"))
    edit(data)
    (d / "models.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_DIR", d)
    return data


# ------------------------------------------------------------------ 默认配置

def test_default_config_every_chat_role_disables_reasoning(gw):
    roles = config.ModelRoles.load()
    for r in config.CHAT_ROLES:
        for m in (roles.models.get(r), roles.fallbacks.get(r)):
            if m:
                assert roles.request_params(r, m), f"{r} 的 {m} 没有配置附加参数"
    sent = {}
    for r in config.CHAT_ROLES:
        bodies = []
        p = get_provider("gateway", run_id=f"d-{r}", transport=capture(bodies))
        res = p.chat_json(r, [{"role": "user", "content": "x"}], purpose="t", max_tokens=100)
        assert res.ok and len(bodies) == 1
        b = bodies[0]
        sent[r] = b["model"]
        assert b["max_tokens"] == 100 and b["messages"] == [{"role": "user", "content": "x"}]
        if b["model"].startswith("glm"):
            assert b["thinking"] == {"type": "disabled"} and "enable_thinking" not in b
        else:
            assert b["model"].startswith("qwen") and b["enable_thinking"] is False and "thinking" not in b
        assert res.extra["request_params"] == {k: b[k] for k in ("thinking", "enable_thinking") if k in b}
    # D-018 本人裁定：抽取类用 qwen3.8-flash；核查回报解析、侦探、B2 用 glm-5.3-flash；判题 qwen3.8-max
    assert sent == {"extract": "qwen3.8-flash", "followup": "qwen3.8-flash", "clue": "qwen3.8-flash",
                    "verify_parse": "glm-5.3-flash", "detective": "glm-5.3-flash", "baseline_b2": "glm-5.3-flash",
                    "judge": "qwen3.8-max"}
    assert roles.fallbacks["extract"] == "glm-5.3-flash"
    # 侦探与 B2 同模型同参数；判题与侦探不同家族
    assert roles.request_params("detective", "glm-5.3-flash") == roles.request_params("baseline_b2", "glm-5.3-flash")
    assert sent["judge"].split("-")[0][:4] != sent["detective"].split("-")[0][:4]


def _carries(body, params):
    keys = {"thinking", "enable_thinking", "reasoning_effort"}
    return {k: body[k] for k in keys if k in body} == params


@pytest.mark.parametrize("role,main,main_p,fb,fb_p", [
    ("extract", "qwen3.8-flash", QWEN_OFF, "glm-5.3-flash", GLM_OFF),     # 抽取：qwen 主、glm 回退
    ("detective", "glm-5.3-flash", GLM_OFF, "qwen3.8-flash", QWEN_OFF),   # 侦探：glm 主、qwen 回退
])
def test_fallback_model_carries_its_own_params(gw, role, main, main_p, fb, fb_p):
    bodies = []

    def reply(body):
        return httpx.Response(500) if body["model"] == main else ok_body()

    p = get_provider("gateway", run_id="fb", allow_fallback=True, transport=capture(bodies, reply))
    res = p.chat_json(role, [{"role": "user", "content": "x"}], purpose="t")
    assert res.ok and res.model == fb and res.fallback_from == main
    first = [b for b in bodies if b["model"] == main]
    second = [b for b in bodies if b["model"] == fb]
    assert len(first) == 3 and all(_carries(b, main_p) for b in first)
    assert len(second) == 1 and _carries(second[0], fb_p)
    assert res.extra["request_params"] == fb_p


@pytest.mark.parametrize("role,params", [("extract", QWEN_OFF), ("detective", GLM_OFF)])
def test_params_survive_response_format_retry(gw, role, params):
    """部分模型不支持 response_format 时去掉再试一次；附加参数不能跟着丢。"""
    bodies = []

    def reply(body):
        return httpx.Response(400) if "response_format" in body else ok_body()

    p = get_provider("gateway", run_id="rf", transport=capture(bodies, reply))
    assert p.chat_json(role, [{"role": "user", "content": "x"}], purpose="t").ok
    assert len(bodies) == 2 and all(_carries(b, params) for b in bodies)


def test_role_override_beats_model_default(gw, tmp_path, monkeypatch):
    _config_copy(tmp_path, monkeypatch, lambda d: d["request_params"]["by_role"].update(
        {"detective": {"glm-5.3-flash": {"reasoning_effort": "low"}}}))
    det, ver = [], []
    get_provider("gateway", run_id="o1", transport=capture(det)).chat_json(
        "detective", [{"role": "user", "content": "x"}], purpose="t")
    get_provider("gateway", run_id="o2", transport=capture(ver)).chat_json(
        "verify_parse", [{"role": "user", "content": "x"}], purpose="t")
    assert det[0]["reasoning_effort"] == "low" and "thinking" not in det[0]
    # 同一模型的其他角色不受影响
    assert ver[0]["model"] == "glm-5.3-flash" and _carries(ver[0], GLM_OFF)


@pytest.mark.parametrize("bad", [{"max_tokens": 9999}, {"model": "x"}, {"messages": []}, "not-an-object"])
def test_params_cannot_override_core_fields(tmp_path, monkeypatch, bad):
    _config_copy(tmp_path, monkeypatch, lambda d: d["request_params"]["by_model"].update({"glm-5.3-flash": bad}))
    with pytest.raises(ValueError, match="request_params"):
        config.ModelRoles.load()


def test_request_params_are_copies(gw):
    roles = config.ModelRoles.load()
    p = roles.request_params("extract", "glm-5.3-flash")
    p["thinking"]["type"] = "enabled"
    assert roles.request_params("extract", "glm-5.3-flash") == GLM_OFF


# ------------------------------------------------------------------ 只改 config/models.json 就能换抽取模型

def test_switch_extract_model_by_editing_models_json_only(gw, tmp_path, monkeypatch):
    """D-018 默认已是 qwen3.8-flash；这里只改 models.json 两个值把抽取换回 glm-5.3-flash，参数自动跟着换。"""
    def edit(d):
        d["roles"]["extract"] = "glm-5.3-flash"
        d["fallbacks"]["extract"] = "qwen3.8-flash"
    _config_copy(tmp_path, monkeypatch, edit)
    # 产品抽取
    bodies = []
    from onedept.intake.extract import extract
    ex = extract("3号注塑机液压站漏油，停了", None, None, get_provider("gateway", run_id="sw", transport=capture(
        bodies, lambda b: ok_body('{"equipment": "IM-03", "stopped": true}'))))
    assert ex.model == "glm-5.3-flash" and ex.source == "model"
    assert bodies[0]["model"] == "glm-5.3-flash" and _carries(bodies[0], GLM_OFF)
    # 回退变成 qwen，带 qwen 自己的参数
    bodies2 = []
    p = get_provider("gateway", run_id="sw2", transport=capture(
        bodies2, lambda b: httpx.Response(503) if b["model"] == "glm-5.3-flash" else ok_body()))
    assert p.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t").model == "qwen3.8-flash"
    assert _carries(bodies2[-1], QWEN_OFF)
    # 侦探不受影响
    det = []
    get_provider("gateway", run_id="sw3", transport=capture(det)).chat_json(
        "detective", [{"role": "user", "content": "x"}], purpose="t")
    assert det[0]["model"] == "glm-5.3-flash" and det[0]["thinking"] == GLM_OFF["thinking"]
    # 连通测试用 extract 角色的同一套参数
    from onedept.providers import check
    roles = config.ModelRoles.load()
    ids = sorted(set(roles.models.values()) | set(roles.fallbacks.values()))
    sent = {}

    def h(req):
        if req.method == "GET":
            return httpx.Response(200, json={"object": "list", "data": [{"id": i} for i in ids]})
        sent.update(json.loads(req.content))
        return ok_body('{"ok": true}')

    rep = check.run(tmp_path / "chk", transport=httpx.MockTransport(h))
    assert rep["pass"] and rep["call"]["model"] == "glm-5.3-flash" and rep["call"]["request_params"] == GLM_OFF
    assert _carries(sent, GLM_OFF) and sent["max_tokens"] == 64 and rep["configured_without_params"] == []


def test_check_default_uses_extract_params_and_flags_missing(gw, tmp_path, monkeypatch):
    from onedept.providers import check
    _config_copy(tmp_path, monkeypatch, lambda d: d["request_params"]["by_model"].pop("qwen3.8-max"))
    roles = config.ModelRoles.load()
    ids = sorted(set(roles.models.values()) | set(roles.fallbacks.values()))
    sent = {}

    def h(req):
        if req.method == "GET":
            return httpx.Response(200, json={"object": "list", "data": [{"id": i} for i in ids]})
        sent.update(json.loads(req.content))
        return ok_body('{"ok": true}')

    rep = check.run(tmp_path / "chk", transport=httpx.MockTransport(h))
    assert sent["model"] == "qwen3.8-flash" and _carries(sent, QWEN_OFF)     # 默认：extract 的 qwen 关推理
    assert rep["call"]["request_params"] == QWEN_OFF
    assert rep["configured_without_params"] == ["judge：qwen3.8-max"] and rep["pass"]   # 只提示，不影响通过


# ------------------------------------------------------------------ 真实响应结构（D-018 实测）

def real(content, reasoning, finish, pt, ct, rt, cached=0, qwen=False, **usage_extra):
    msg = {"content": content, "role": "assistant"}
    if not qwen:
        msg["reasoning_content"] = reasoning
    usage = {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct,
             "prompt_tokens_details": {"cached_tokens": cached}, **usage_extra}
    if rt is not None:
        usage["completion_tokens_details"] = {"reasoning_tokens": rt}
    return httpx.Response(200, json={"id": "chatcmpl-real", "object": "chat.completion", "created": 1798000000,
                                     "model": "x", "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                                     "usage": usage})


EXTRACT_JSON = '{"equipment": "IM-03", "component": "hydraulic", "stopped": true, "urgency": "high", "clues": []}'


@pytest.mark.parametrize("resp,ok,code,rt,cached", [
    # glm-5.3-flash 关推理：仍有少量推理（31–145 token），正文合法
    (lambda: real(EXTRACT_JSON, "先确认设备……", "stop", 1180, 96, 31), True, None, 31, 0),
    # glm-5.3-flash 默认推理写满 1024：正文为空，推理占满
    (lambda: real("", "用户报的是三号注塑机……" * 40, "length", 1180, 1024, 1024), False, "output_truncated", 1024, 0),
    # glm-5.3-flash 默认推理但写完了
    (lambda: real(EXTRACT_JSON, "推理……" * 30, "stop", 1180, 900, 804, cached=512), True, None, 804, 512),
    # qwen3.8-flash 关推理：message 没有 reasoning_content 键，usage 多 text_tokens
    (lambda: real(EXTRACT_JSON, None, "stop", 1150, 60, 0, qwen=True, text_tokens=60), True, None, 0, 0),
    (lambda: real(EXTRACT_JSON, None, "stop", 1150, 60, None, qwen=True, text_tokens=60), True, None, 0, 0),
    # 正文为空但 stop：解析失败
    (lambda: real("", "……", "stop", 1180, 40, 40), False, "invalid_output", 40, 0),
], ids=["glm-off", "glm-default-truncated", "glm-default-done", "qwen-off", "qwen-off-no-details", "empty-stop"])
def test_real_response_structures(gw, resp, ok, code, rt, cached):
    p = get_provider("gateway", run_id="real", transport=httpx.MockTransport(lambda r: resp()))
    res = p.chat_json("extract", [{"role": "user", "content": "x"}], purpose="t", max_tokens=1024)
    assert res.ok is ok and res.error_code == code
    assert res.extra["reasoning_tokens"] == rt and res.extra["cached_tokens"] == cached
    if ok:
        assert res.data["equipment"] == "IM-03"
    # 花费按完整输入价与全部输出 token（含推理）算；缓存命中不打折，偏保守
    from onedept.providers import pricing
    r = resp().json()["usage"]
    assert abs(res.cost_cny - pricing.token_cost(res.model, r["prompt_tokens"], r["completion_tokens"])) < 1e-12
    row = calllog.read_all("gateway")[-1]
    assert row["completion_tokens"] == r["completion_tokens"] and row["error_code"] == code


# ------------------------------------------------------------------ 抽取缓存与运行记录

def test_extract_cache_key_includes_params_for_gateway_only(gw, tmp_path, monkeypatch):
    from onedept.evals import e2
    msgs = [{"role": "user", "content": "3号注塑机漏油"}]
    mock = e2.CachingProvider(get_provider("mock", run_id="k1"), tmp_path / "c1.jsonl")
    legacy = hashlib.sha256(json.dumps(["extract", mock.roles.model_for("extract"), msgs], ensure_ascii=False,
                                       sort_keys=True).encode("utf-8")).hexdigest()
    assert mock._key("extract", msgs) == legacy                    # mock 缓存键不变，已有缓存照常复用
    gw1 = e2.CachingProvider(get_provider("gateway", run_id="k2", transport=capture([])), tmp_path / "c2.jsonl")
    k1 = gw1._key("extract", msgs)
    assert k1 != legacy
    gw1.roles.params_by_model[gw1.roles.model_for("extract")] = {"reasoning_effort": "low"}
    assert gw1._key("extract", msgs) != k1                         # 参数变了不共用缓存


def test_run_meta_records_request_params(tmp_path):
    from onedept.evals import e1 as e1mod
    items = tmp_path / "items.jsonl"
    items.write_text(json.dumps({"schema_version": "e1item/1", "item_id": "p-1", "kind": "report", "synthetic": True,
                                 "input": {"text": "3号注塑机液压站漏油，停了", "reported_at": "2027-01-05T02:30:00+08:00"},
                                 "expected": {"equipment": "IM-03", "stopped": True}, "tags": ["合成"]},
                                ensure_ascii=False) + "\n", encoding="utf-8")
    meta = e1mod.run(str(items), "mock", str(tmp_path / "run"))
    rp = meta["request_params"]
    assert rp["extract"] == {"model": "qwen3.8-flash", "params": QWEN_OFF,
                             "fallback": "glm-5.3-flash", "fallback_params": GLM_OFF}
    assert rp["detective"]["model"] == rp["baseline_b2"]["model"] == rp["verify_parse"]["model"] == "glm-5.3-flash"
    assert rp["detective"]["params"] == rp["baseline_b2"]["params"] == rp["verify_parse"]["params"] == GLM_OFF
    assert meta["models"]["extract"] == "qwen3.8-flash"
    assert rp["judge"] == {"model": "qwen3.8-max", "params": QWEN_OFF}
