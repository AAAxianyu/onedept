"""D-027：语音转写改走 /chat/completions。

平台的 /audio/transcriptions 对 qwen3-asr-flash 返回 400 model_not_found；/chat/completions 带 input_audio 能通。
平台响应用 httpx.MockTransport 按思考对话转来的结构构造（choices[0].message.content 是转写文本，usage 里有 seconds），
不发真实请求；Key 是运行时拼出的伪造值；转写文字是测试用的合成句子。
"""
import base64
import hashlib
import io
import json
import wave

import httpx
import pytest
from fastapi.testclient import TestClient

from onedept.providers import calllog, pricing
from onedept.providers.base import get_provider
from onedept.providers.gateway import audio_format
from onedept.web.app import create_app

FAKE_KEY = "gk_" + "TestOnly" * 3
ASR_MODEL = "qwen3-asr-flash"
SAID = "三号注塑机液压站漏油，停了。"          # 合成测试句


@pytest.fixture
def gw(monkeypatch):
    monkeypatch.setenv("OPC_GATEWAY_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.setenv("OPC_GATEWAY_API_KEY", FAKE_KEY)
    monkeypatch.setenv("OPC_BUDGET_RUN_CNY", "5")
    monkeypatch.setenv("OPC_BUDGET_TOTAL_CNY", "16")
    monkeypatch.setattr("time.sleep", lambda s: None)


def wav_bytes(secs=2.5, rate=16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\0\0" * int(secs * rate))
    return buf.getvalue()


WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 7996          # 8000 字节，EBML 开头
M4A = b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 100
MP3_ID3 = b"ID3\x04\x00" + b"\x00" * 100
MP3_SYNC = b"\xff\xfb\x90\x00" + b"\x00" * 100


def asr_ok(text=SAID, seconds=5, rid="chatcmpl-test-asr-1"):
    usage = {"prompt_tokens": 140, "completion_tokens": 12, "total_tokens": 152,
             "prompt_tokens_details": {"audio_tokens": 125, "text_tokens": 15}}
    if seconds is not None:
        usage["seconds"] = seconds
    msg = {"role": "assistant", "content": text,
           "annotations": [{"type": "audio_info", "language": "zh", "emotion": "neutral"}]}
    return httpx.Response(200, json={"id": rid, "object": "chat.completion", "usage": usage,
                                     "choices": [{"index": 0, "finish_reason": "stop", "message": msg}]})


def gateway(handler, run_id="asr-t"):
    return get_provider("gateway", run_id=run_id, transport=httpx.MockTransport(handler))


def recorder(*responses):
    """按顺序返回给定响应（最后一个重复），记下每个请求。"""
    seen = []

    def h(req: httpx.Request):
        seen.append(req)
        return responses[min(len(seen) - 1, len(responses) - 1)]
    return h, seen


# ---------------- 请求形态 ----------------
def test_request_goes_to_chat_completions_with_input_audio(gw):
    audio = wav_bytes()
    h, seen = recorder(asr_ok())
    res = gateway(h).transcribe(audio, "a.wav", purpose="intake.asr")
    assert res.ok and len(seen) == 1
    req = seen[0]
    assert req.method == "POST" and req.url.path == "/v1/chat/completions"
    assert req.headers["authorization"] == f"Bearer {FAKE_KEY}"
    assert json.loads(req.content) == {
        "model": ASR_MODEL, "stream": False,
        "messages": [{"role": "user", "content": [{"type": "input_audio", "input_audio": {
            "data": "data:audio/wav;base64," + base64.b64encode(audio).decode("ascii"), "format": "wav"}}]}]}


def test_audio_transcriptions_path_no_longer_used(gw):
    h, seen = recorder(asr_ok())
    for audio, name in [(wav_bytes(), "a.wav"), (WEBM, "rec.webm"), (b"??", "x.bin")]:
        gateway(h).transcribe(audio, name, purpose="t")
    assert {r.url.path for r in seen} == {"/v1/chat/completions"}


@pytest.mark.parametrize("audio,name,fmt,mime,src", [
    (wav_bytes(), "a.wav", "wav", "audio/wav", "content"),
    (wav_bytes(), "rec.webm", "wav", "audio/wav", "content"),           # 内容优先于文件名
    (WEBM, "blob", "webm", "audio/webm", "content"),                    # 浏览器 MediaRecorder（Chrome / 安卓）
    (M4A, "voice.m4a", "m4a", "audio/mp4", "content"),                  # iOS Safari、手机录音机
    (MP3_ID3, "a", "mp3", "audio/mpeg", "content"),
    (MP3_SYNC, "a", "mp3", "audio/mpeg", "content"),
    (b"\x00" * 64, "rec.webm", "webm", "audio/webm", "filename"),
    (b"\x00" * 64, "Voice.M4A", "m4a", "audio/mp4", "filename"),
    (b"\x00" * 64, "a.mp3", "mp3", "audio/mpeg", "filename"),
    (b"\x00" * 64, "noext", "wav", "audio/wav", "default"),
    (b"\x00" * 64, "a.ogg", "ogg", "audio/ogg", "filename"),
    (b"", None, "wav", "audio/wav", "default"),
    # Q-047：更多容器；认不出的后缀原样透传，由平台决定收不收
    (b"OggS\x00\x02" + b"\x00" * 60, "rec", "ogg", "audio/ogg", "content"),          # Firefox 录音
    (b"#!AMR\n" + b"\x00" * 60, "rec", "amr", "audio/amr", "content"),              # 部分安卓录音机
    (b"\x00\x00\x00\x1cftyp3gp4" + b"\x00" * 60, "rec", "3gp", "audio/3gpp", "content"),
    (b"\xff\xf1\x50\x80" + b"\x00" * 60, "rec", "aac", "audio/aac", "content"),     # ADTS，不误判成 mp3
    (b"\x00" * 64, "a.flac", "flac", "audio/flac", "passthrough"),
    (b"\x00" * 64, "a.WMA", "wma", "audio/wma", "passthrough"),
    (b"\x00" * 64, "a.b@d", "wav", "audio/wav", "default"),
    (b"\x00" * 64, "a.toolongext1", "wav", "audio/wav", "default"),
])
def test_audio_format_detection(gw, audio, name, fmt, mime, src):
    assert audio_format(audio, name) == (fmt, mime, src)
    if not audio:
        return
    h, seen = recorder(asr_ok())
    res = gateway(h).transcribe(audio, name, purpose="t")
    part = json.loads(seen[0].content)["messages"][0]["content"][0]["input_audio"]
    assert part["format"] == fmt and part["data"].startswith(f"data:{mime};base64,")
    assert res.extra["audio_format"] == fmt and res.extra["audio_format_source"] == src


# ---------------- 解析与计费 ----------------
def test_parses_text_strips_whitespace_and_takes_request_id(gw):
    h, _ = recorder(asr_ok(text="  \n" + SAID + "  \n", rid="chatcmpl-abc"))
    res = gateway(h).transcribe(wav_bytes(), "a.wav", purpose="intake.asr")
    assert res.ok and res.data == SAID and res.text == SAID
    assert res.request_id == "chatcmpl-abc" and res.provider == "gateway" and res.model == ASR_MODEL
    assert res.prompt_tokens == 140 and res.completion_tokens == 12


def test_content_as_parts_list(gw):
    h, _ = recorder(asr_ok(text=[{"type": "text", "text": SAID}]))
    assert gateway(h).transcribe(wav_bytes(), "a.wav", purpose="t").data == SAID


def test_cost_from_usage_seconds(gw):
    h, _ = recorder(asr_ok(seconds=5))
    res = gateway(h).transcribe(wav_bytes(2.5), "a.wav", purpose="t")   # 平台报的 seconds 优先于 wav 头
    assert res.cost_cny == pricing.asr_cost(ASR_MODEL, 5) == pytest.approx(0.0012)
    assert res.extra["cost_basis"] == "usage_seconds" and res.extra["audio_seconds"] == 5


def test_cost_without_seconds_uses_wav_header(gw):
    h, _ = recorder(asr_ok(seconds=None))
    res = gateway(h).transcribe(wav_bytes(2.5), "a.wav", purpose="t")
    assert res.cost_cny == pytest.approx(0.24 * 2.5 / 1000)
    assert res.extra["cost_basis"] == "wav_header" and res.extra["audio_seconds"] == pytest.approx(2.5)


@pytest.mark.parametrize("bad", [None, "abc", -3, True])
def test_cost_without_seconds_or_wav_is_marked_estimate(gw, bad):
    usage_seconds = bad if bad is not None else None
    h, _ = recorder(asr_ok(seconds=usage_seconds))
    res = gateway(h).transcribe(WEBM, "rec.webm", purpose="t")
    assert res.ok and res.extra["cost_basis"] == "estimate_bytes"
    assert res.extra["audio_seconds"] == pytest.approx(len(WEBM) / 2000)            # 按 16 kbps 估，偏多不偏少
    assert res.cost_cny == pytest.approx(0.24 * (len(WEBM) / 2000) / 1000)


def test_log_row_whitelist_only(gw):
    audio = wav_bytes()
    h, _ = recorder(asr_ok())
    gateway(h, run_id="asr-log").transcribe(audio, "a.wav", purpose="intake.asr")
    rows = calllog.read_all("gateway")
    assert len(rows) == 1 and set(rows[0]) <= set(calllog.WHITELIST)
    r = rows[0]
    assert (r["role"], r["purpose"], r["model"], r["status"], r["request_id"], r["run_id"]) == \
        ("asr", "intake.asr", ASR_MODEL, "ok", "chatcmpl-test-asr-1", "asr-log")
    assert r["cost_cny"] == pytest.approx(0.0012)
    raw = calllog.log_path("gateway").read_text(encoding="utf-8")
    assert FAKE_KEY not in raw and SAID not in raw and "漏油" not in raw
    assert base64.b64encode(audio).decode("ascii")[:40] not in raw


# ---------------- 失败 ----------------
@pytest.mark.parametrize("text", ["", "   \n ", None])
def test_empty_text_is_invalid_output_not_retried(gw, text):
    h, seen = recorder(asr_ok(text=text))
    res = gateway(h).transcribe(wav_bytes(), "a.wav", purpose="t")
    assert not res.ok and res.error_code == "invalid_output" and res.data is None
    assert len(seen) == 1
    assert [r["status"] for r in calllog.read_all("gateway")] == ["invalid_output"]


def test_http_400_model_not_found_not_retried(gw):
    body = {"code": "model_not_found", "message": "Model not exist."}                # D-027 平台原文
    h, seen = recorder(httpx.Response(400, json=body))
    res = gateway(h).transcribe(wav_bytes(), "a.wav", purpose="t")
    assert not res.ok and res.error_code == "http_400" and len(seen) == 1
    assert res.cost_cny == 0


def test_http_429_retries_then_succeeds(gw):
    h, seen = recorder(httpx.Response(429), httpx.Response(429), asr_ok())
    res = gateway(h).transcribe(wav_bytes(), "a.wav", purpose="t")
    assert res.ok and len(seen) == 3 and res.extra["retry_waits_s"] == [2.0, 5.0]
    assert [r["attempt"] for r in calllog.read_all("gateway")] == [1, 2, 3]


def test_http_429_gives_up_after_three_retries(gw):
    h, seen = recorder(httpx.Response(429))
    res = gateway(h).transcribe(wav_bytes(), "a.wav", purpose="t")
    assert not res.ok and res.error_code == "http_429" and len(seen) == 4


@pytest.mark.parametrize("code", [500, 502, 503, 504])
def test_http_5xx_retries_twice(gw, code):
    h, seen = recorder(httpx.Response(code))
    res = gateway(h).transcribe(wav_bytes(), "a.wav", purpose="t")
    assert not res.ok and res.error_code == f"http_{code}" and len(seen) == 3
    h2, seen2 = recorder(httpx.Response(code), asr_ok())
    assert gateway(h2).transcribe(wav_bytes(), "a.wav", purpose="t").ok and len(seen2) == 2


def test_budget_precheck_refuses_before_request(gw, monkeypatch):
    from onedept.providers.base import BudgetExceeded
    monkeypatch.setenv("OPC_BUDGET_RUN_CNY", "0.000001")
    h, seen = recorder(asr_ok())
    with pytest.raises(BudgetExceeded):
        gateway(h).transcribe(wav_bytes(), "a.wav", purpose="t")
    assert seen == [] and [r["status"] for r in calllog.read_all("gateway")] == ["budget_refused"]


# ---------------- mock / offline 不变 ----------------
def test_mock_transcribe_unchanged(mock_provider):
    audio = wav_bytes()
    digest = hashlib.sha256(audio).hexdigest()
    res = mock_provider.transcribe(audio, "a.wav", purpose="intake.asr", mock_fn=lambda: {digest: SAID}[digest])
    assert res.ok and res.provider == "mock" and res.data == SAID and res.cost_cny == 0
    assert res.request_id.startswith("mock-")
    assert calllog.read_all("gateway") == [] and calllog.read_all("mock")[0]["role"] == "asr"


def test_offline_transcribe_unchanged():
    res = get_provider("offline", run_id="t").transcribe(wav_bytes(), "a.wav", purpose="t", mock_fn=lambda: SAID)
    assert not res.ok and res.provider == "offline"


# ---------------- 产品入口 /api/reports/audio ----------------
def test_api_audio_mock_end_to_end(tmp_path, mock_provider, monkeypatch):
    audio = wav_bytes()
    monkeypatch.setattr("onedept.web.app._mock_asr_map", lambda: {hashlib.sha256(audio).hexdigest(): SAID})
    c = TestClient(create_app(str(tmp_path / "a.db"), provider=mock_provider))
    r = c.post("/api/reports/audio", files={"file": ("a.wav", audio, "audio/wav")},
               data={"reporter": "OP01", "reported_at": "2027-01-05T02:30:00+08:00"})
    assert r.status_code == 200
    d = r.json()
    assert d["transcript"] == SAID and d["asr"]["provider"] == "mock" and d["status"] in ("created", "need_followup")
    unknown = c.post("/api/reports/audio", files={"file": ("b.wav", wav_bytes(1.0), "audio/wav")})
    assert unknown.status_code == 422 and "改用文字上报" in unknown.json()["detail"]


def _gateway_app(tmp_path, asr_response):
    """转写请求（input_audio）回 asr_response；其余对话请求回 400，抽取走规则兜底。"""
    paths = []

    def h(req: httpx.Request):
        paths.append(req.url.path)
        body = json.loads(req.content)
        if body.get("model") == ASR_MODEL:
            return asr_response
        return httpx.Response(400, json={"error": {"message": "test"}})
    p = get_provider("gateway", run_id="asr-api", transport=httpx.MockTransport(h))
    return TestClient(create_app(str(tmp_path / "g.db"), provider=p)), paths


def test_api_audio_gateway_end_to_end(gw, tmp_path):
    c, paths = _gateway_app(tmp_path, asr_ok(text=" " + SAID + " "))
    r = c.post("/api/reports/audio", files={"file": ("rec.webm", WEBM, "audio/webm")},
               data={"reported_at": "2027-01-05T02:30:00+08:00"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["transcript"] == SAID and d["asr"]["provider"] == "gateway" and d["asr"]["request_id"] == "chatcmpl-test-asr-1"
    assert d["asr"]["cost_cny"] == pytest.approx(0.0012)
    assert "/v1/audio/transcriptions" not in paths and paths[0] == "/v1/chat/completions"


@pytest.mark.parametrize("resp", [asr_ok(text="  "), httpx.Response(400, json={"code": "model_not_found",
                                                                                "message": "Model not exist."})])
def test_api_audio_gateway_failure_is_422(gw, tmp_path, resp):
    c, _ = _gateway_app(tmp_path, resp)
    r = c.post("/api/reports/audio", files={"file": ("a.wav", wav_bytes(), "audio/wav")})
    assert r.status_code == 422 and r.json()["detail"] == "转写失败，请改用文字上报"


# ---------------- Q-047：mp4 容器填 m4a 还是 mp4 可切换 ----------------
MP4_SAFARI = b"\x00\x00\x00\x1cftypmp42" + b"\x00" * 100     # Safari MediaRecorder 的 audio/mp4


@pytest.mark.parametrize("env,expect", [(None, "m4a"), ("m4a", "m4a"), ("mp4", "mp4"), ("MP4", "mp4"), ("ogg", "m4a")])
def test_mp4_container_format_switch(gw, monkeypatch, env, expect):
    if env is None:
        monkeypatch.delenv("OPC_ASR_MP4_FORMAT", raising=False)
    else:
        monkeypatch.setenv("OPC_ASR_MP4_FORMAT", env)
    for audio, name in [(MP4_SAFARI, "voice.m4a"), (M4A, "x"), (b"\x00" * 64, "voice.mp4"), (b"\x00" * 64, "a.m4a")]:
        h, seen = recorder(asr_ok())
        res = gateway(h).transcribe(audio, name, purpose="t")
        part = json.loads(seen[0].content)["messages"][0]["content"][0]["input_audio"]
        assert part["format"] == expect and part["data"].startswith("data:audio/mp4;base64,")
        assert res.extra["audio_format"] == expect


def test_api_audio_gateway_safari_mp4_end_to_end(gw, tmp_path):
    c, _ = _gateway_app(tmp_path, asr_ok())
    r = c.post("/api/reports/audio", files={"file": ("voice.m4a", MP4_SAFARI, "audio/mp4")})
    assert r.status_code == 200 and r.json()["transcript"] == SAID

