"""D-019：按角色设单次请求超时（写在 config/models.json 的 timeouts_s），run_meta 与判题报告按系统列失败的夜晚。

- extract 30 秒、verify_parse 30 秒、detective 90 秒、baseline_b2 120 秒、judge 60 秒；没列的角色用 default 30 秒。
- 超时按角色取，回退模型沿用同一角色的超时。
- 失败的一晚计为该晚未发现，所以 E2 的 run_meta 按系统合计、逐晚列出，判题报告再按 nights.jsonl 核对一遍。
平台响应用 httpx.MockTransport 构造，「模型要多久」由测试按请求的超时设置模拟，不真的等；不发真实请求。
"""
import json
import shutil
from pathlib import Path

import httpx
import pytest

from onedept import config
from onedept.providers import calllog
from onedept.providers.base import CallResult, get_provider

DEV = Path(__file__).resolve().parent.parent
SCENES = DEV / "scenes" / "dev"
FAKE_KEY = "gk_" + "TestOnly" * 3
D019 = {"extract": 30.0, "verify_parse": 30.0, "detective": 90.0, "baseline_b2": 120.0, "judge": 60.0}


@pytest.fixture
def gw(monkeypatch):
    monkeypatch.setenv("OPC_GATEWAY_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.setenv("OPC_GATEWAY_API_KEY", FAKE_KEY)
    monkeypatch.setenv("OPC_BUDGET_RUN_CNY", "5")
    monkeypatch.setenv("OPC_BUDGET_TOTAL_CNY", "16")
    monkeypatch.setattr("time.sleep", lambda s: None)


def ok_body(content='{"a": 1}'):
    return httpx.Response(200, json={"id": "req-1", "choices": [{"index": 0, "finish_reason": "stop",
                                                                 "message": {"role": "assistant", "content": content}}],
                                     "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60}})


def read_timeout(req: httpx.Request) -> float:
    return req.extensions["timeout"]["read"]


def _config_copy(tmp_path, monkeypatch, edit):
    d = tmp_path / "config"
    shutil.copytree(config.CONFIG_DIR, d)
    data = json.loads((d / "models.json").read_text(encoding="utf-8"))
    edit(data)
    (d / "models.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_DIR", d)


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


# ------------------------------------------------------------------ 配置

def test_default_timeouts_from_config():
    roles = config.ModelRoles.load()
    assert {r: roles.timeout_for(r) for r in D019} == D019
    for r in ("followup", "clue", "embed", "rerank", "asr"):          # 没列的用 default
        assert roles.timeout_for(r) == 30.0
    assert roles.timeouts_by_role()["baseline_b2"] == 120.0 and set(roles.timeouts_by_role()) == set(roles.models)


@pytest.mark.parametrize("bad", [0, -5, "120", True, 9999, None])
def test_timeout_config_validation(tmp_path, monkeypatch, bad):
    _config_copy(tmp_path, monkeypatch, lambda d: d["timeouts_s"].update({"baseline_b2": bad}))
    with pytest.raises(ValueError, match="timeouts_s.baseline_b2"):
        config.ModelRoles.load()


def test_missing_timeouts_section_falls_back_to_30(tmp_path, monkeypatch):
    _config_copy(tmp_path, monkeypatch, lambda d: d.pop("timeouts_s"))
    roles = config.ModelRoles.load()
    assert all(roles.timeout_for(r) == 30.0 for r in list(D019) + ["embed", "asr"])


# ------------------------------------------------------------------ gateway 按角色发超时

def test_gateway_sends_role_timeout(gw):
    seen = {}

    def h(req):
        path = req.url.path.rsplit("/", 1)[-1]
        if path == "completions":
            content = json.loads(req.content)["messages"][0]["content"]
            key = "asr" if isinstance(content, list) else content     # D-027：转写也走 chat/completions
            seen.setdefault(key, []).append(read_timeout(req))
            return ok_body()
        seen.setdefault(path, []).append(read_timeout(req))
        return httpx.Response(400)                                    # 不可重试，各发 1 次

    p = get_provider("gateway", run_id="t1", transport=httpx.MockTransport(h))
    for r in D019:
        assert p.chat_json(r, [{"role": "user", "content": r}], purpose="t").ok
    p.embed(["x"], purpose="t")
    p.rerank("q", ["a", "b"], purpose="t")
    p.transcribe(b"\0" * 10, "a.wav", purpose="t")
    assert {r: seen[r] for r in D019} == {r: [t] for r, t in D019.items()}
    assert seen["embeddings"] == [30.0] and seen["rerank"] == [30.0] and seen["asr"] == [30.0]
    assert "transcriptions" not in seen


@pytest.mark.parametrize("role,main", [("extract", "qwen3.8-flash"), ("baseline_b2", "glm-5.3-flash")])
def test_fallback_keeps_role_timeout(gw, role, main):
    got = []

    def h(req):
        got.append((json.loads(req.content)["model"], read_timeout(req)))
        return httpx.Response(500) if json.loads(req.content)["model"] == main else ok_body()

    p = get_provider("gateway", run_id="t2", allow_fallback=True, transport=httpx.MockTransport(h))
    res = p.chat_json(role, [{"role": "user", "content": "x"}], purpose="t")
    assert res.ok and res.fallback_from == main and res.extra["timeout_s"] == D019[role]
    assert len(got) == 4 and {t for _, t in got} == {D019[role]}


def slow_model(seconds_needed: float):
    """模拟一个要 seconds_needed 秒才答完的模型：请求的读超时比它短就超时。"""
    def h(req):
        if read_timeout(req) < seconds_needed:
            raise httpx.ReadTimeout("模拟超时", request=req)
        return ok_body('{"hypotheses": []}')
    return httpx.MockTransport(h)


def test_slow_b2_succeeds_with_120s_but_failed_with_old_30s(gw, tmp_path, monkeypatch):
    """B2 某晚要 35 秒（校准里最长已到 29.6 秒）：按 D-019 的 120 秒一次成功；原来统一 30 秒会 3 次都超时，那晚记为失败。"""
    msgs = [{"role": "user", "content": "整段记录"}]
    res = get_provider("gateway", run_id="b2-new", transport=slow_model(35)).chat_json(
        "baseline_b2", msgs, purpose="baseline.b2.night")
    assert res.ok
    assert [r["status"] for r in calllog.read_all("gateway") if r["run_id"] == "b2-new"] == ["ok"]

    _config_copy(tmp_path, monkeypatch, lambda d: d["timeouts_s"].update({"baseline_b2": 30}))   # 回到原来的 30 秒
    old = get_provider("gateway", run_id="b2-old", allow_fallback=False, transport=slow_model(35)).chat_json(
        "baseline_b2", msgs, purpose="baseline.b2.night")
    assert not old.ok and old.error_code == "timeout"
    assert [r["status"] for r in calllog.read_all("gateway") if r["run_id"] == "b2-old"] == ["timeout"] * 3


def test_only_models_json_changes_timeout(gw, tmp_path, monkeypatch):
    _config_copy(tmp_path, monkeypatch, lambda d: d["timeouts_s"].update({"detective": 45}))
    got = []
    p = get_provider("gateway", run_id="t3", transport=httpx.MockTransport(
        lambda req: (got.append(read_timeout(req)), ok_body())[1]))
    p.chat_json("detective", [{"role": "user", "content": "x"}], purpose="t")
    assert got == [45.0]


def test_check_and_run_meta_record_timeouts(gw, tmp_path, monkeypatch):
    from onedept.evals import e1 as e1mod
    from onedept.providers import base, check
    roles = config.ModelRoles.load()
    ids = sorted(set(roles.models.values()) | set(roles.fallbacks.values()))
    tr = httpx.MockTransport(lambda req: httpx.Response(200, json={"data": [{"id": i} for i in ids]})
                             if req.method == "GET" else ok_body('{"ok": true}'))
    rep = check.run(tmp_path / "chk", transport=tr)
    assert rep["pass"] and rep["call"]["timeout_s"] == 30.0

    real = base.get_provider
    monkeypatch.setattr(base, "get_provider", lambda name, **kw: real(name, transport=tr, **kw))
    items = tmp_path / "items.jsonl"
    items.write_text(json.dumps({"schema_version": "e1item/1", "item_id": "p-1", "kind": "report", "synthetic": True,
                                 "input": {"text": "3号注塑机液压站漏油，停了", "reported_at": "2027-01-05T02:30:00+08:00"},
                                 "expected": {"equipment": "IM-03", "stopped": True}, "tags": ["合成"]},
                                ensure_ascii=False) + "\n", encoding="utf-8")
    meta = e1mod.run(str(items), "gateway", str(tmp_path / "e1"))
    assert meta["timeouts_s"]["extract"] == 30.0 and meta["timeouts_s"]["baseline_b2"] == 120.0


# ------------------------------------------------------------------ E2：失败的夜晚按系统记、判题报告列出

def _b2_fails_on(monkeypatch, nights_to_fail: set[int]):
    """mock 跑 E2，B2 在第 k 次调用（第 k-1 晚）返回超时失败：模拟重试后仍超时。"""
    from onedept.providers import base
    real = base.get_provider
    seen = {"b2": 0}

    def wrap(name, **kw):
        p = real("mock", **kw)
        orig = p.chat_json

        def chat_json(r, *a, **k):
            if r == "baseline_b2":
                seen["b2"] += 1
                if seen["b2"] - 1 in nights_to_fail:
                    return CallResult(ok=False, provider="mock", model=p.roles.model_for(r),
                                      request_id=f"local-timeout-{seen['b2']}", error_code="timeout")
            return orig(r, *a, **k)
        p.chat_json = chat_json
        return p
    monkeypatch.setattr(base, "get_provider", wrap)
    return seen


def test_e2_failed_nights_by_system_in_run_meta_and_report(tmp_path, monkeypatch, capsys):
    from onedept.evals import e2
    _b2_fails_on(monkeypatch, {2, 5})
    sc = _short("dev-001-night-air.json", 14, tmp_path / "scenes")
    run = tmp_path / "run"
    meta = e2.run(str(sc), "mock", str(run), systems=["detective", "b1", "b2"], policy="observe")
    assert meta["status"] == "ok"
    assert meta["night_failed_by_system"] == {"detective": 0, "b1": 0, "b2": 2}
    ps = meta["per_scene"]["dev-001-night-air"]
    assert ps["night_failed"] == 2 and ps["night_failed_by_system"] == {"detective": 0, "b1": 0, "b2": 2}
    assert ps["night_failed_detail"] == [{"system": "b2", "night": 2, "error": "timeout"},
                                         {"system": "b2", "night": 5, "error": "timeout"}]
    nights = [json.loads(l) for l in (run / "dev-001-night-air" / "b2" / "nights.jsonl")
              .read_text(encoding="utf-8").splitlines() if l.strip()]
    assert [n["night"] for n in nights if n["status"] == "failed"] == [2, 5]

    rep = e2.judge(str(sc), str(run))
    fn = rep["failed_nights_by_system"]
    assert fn["from_nights"] == fn["from_run_meta"] == {"detective": 0, "b1": 0, "b2": 2} and fn["consistent"] is True
    assert fn["detail"]["b2"] == [{"scene_id": "dev-001-night-air", "night": 2, "error": "timeout"},
                                  {"scene_id": "dev-001-night-air", "night": 5, "error": "timeout"}]
    assert rep["systems"]["b2"]["failed_nights"] == 2 and rep["systems"]["detective"]["failed_nights"] == 0
    assert rep["systems"]["b2"]["failed_night_list"] == fn["detail"]["b2"]
    e2._print_report(rep)
    out = capsys.readouterr().out
    assert "失败的夜晚（按系统，计为该晚未发现）：detective 0，b1 0，b2 2（dev-001-night-air 第 2 晚 timeout、" in out
    assert "与运行记录一致" in out

    # 运行记录被改过或与 nights.jsonl 对不上：报告标出不一致
    mp = run / "run_meta.json"
    m = json.loads(mp.read_text(encoding="utf-8"))
    m["night_failed_by_system"]["b2"] = 0
    mp.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    assert e2.judge(str(sc), str(run))["failed_nights_by_system"]["consistent"] is False
    # 旧运行没有这个字段：照常判题，标明无法核对
    m.pop("night_failed_by_system")
    mp.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    rep_old = e2.judge(str(sc), str(run))["failed_nights_by_system"]
    assert rep_old["consistent"] is None and rep_old["from_nights"]["b2"] == 2


def test_e2_no_failures_lists_zeros(tmp_path):
    from onedept.evals import e2
    sc = _short("dev-001-night-air.json", 14, tmp_path / "scenes")
    meta = e2.run(str(sc), "mock", str(tmp_path / "run"), systems=["detective", "b2"], policy="observe")
    assert meta["night_failed_by_system"] == {"detective": 0, "b2": 0}
    fn = e2.judge(str(sc), str(tmp_path / "run"))["failed_nights_by_system"]
    assert fn["from_nights"] == {"detective": 0, "b2": 0} and fn["consistent"] is True
    assert fn["detail"] == {"detective": [], "b2": []}
