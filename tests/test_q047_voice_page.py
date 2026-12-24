"""Q-047：产品首页的语音上报（无头 Chromium，mock provider，不调用平台）。

- 经页面「选择音频文件」上传 wav 能出单，单子上标「语音转写」；
- Chromium 假音频设备在 localhost 下点「录音」「停止并上报」能出单，上传的是 MediaRecorder 录出的 webm；
- 非安全上下文（opc-lan.test 经 --host-resolver-rules 指到本机）不显示录音按钮，选择音频文件仍在；
- 转写失败时页面显示接口返回的「转写失败，请改用文字上报」，焦点在文字框；
- 页面里的纯函数（能否录音、挑录音格式、扩展名）直接调用核对。
mock 转写按内容哈希查表；这里把查表换成「任何音频都转成同一句合成文本，登记为失败的除外」，录音内容事先不知道哈希。
"""
import hashlib
import io
import math
import struct
import threading
import time
import wave

import pytest

pytest.importorskip("playwright.sync_api", reason="要 playwright：pip install -r requirements-e6.txt")

from onedept.demo import voice_check  # noqa: E402

SAID = "3号注塑机液压站漏油，停了"          # 合成测试句
T = 30000                                 # mock 下等页面的上限（毫秒）；脚本缺省 180 秒是给平台留的


class AnyAudio(dict):
    def __init__(self):
        super().__init__()
        self.fail: set[str] = set()
        self.seen: list[str] = []

    def __missing__(self, digest):
        self.seen.append(digest)
        if digest in self.fail:
            raise KeyError(digest)
        return SAID


def tone_wav(path, secs=3.0, rate=16000, hz=440.0):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * hz * i / rate)))
                               for i in range(int(secs * rate))))
    return path


@pytest.fixture
def server(tmp_path, monkeypatch, mock_provider):
    import uvicorn

    from onedept.web.__main__ import free_port
    from onedept.web.app import create_app
    asr = AnyAudio()
    monkeypatch.setattr("onedept.web.app._mock_asr_map", lambda: asr)
    app = create_app(str(tmp_path / "voice.db"), provider=mock_provider)
    port = free_port(8900)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    t0 = time.time()
    while not srv.started:
        assert time.time() - t0 < 15, "服务没起来"
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}", asr
    finally:
        srv.should_exit = True
        th.join(timeout=10)


@pytest.fixture(scope="module")
def pw():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        yield p


def test_upload_wav_creates_voice_ticket(server, pw, tmp_path):
    base, asr = server
    br = voice_check.launch(pw)
    try:
        r = voice_check.upload(br, base, tone_wav(tmp_path / "say.wav"), timeout_ms=T)
    finally:
        br.close()
    assert r["http"] == 200 and r["status"] == "created" and r["transcript"] == SAID
    assert r["asr"]["provider"] == "mock" and r["row_tagged"] is True
    assert r["page_message"].startswith("已建单 " + r["ticket"]) and "语音转写：「" + SAID + "」" in r["page_message"]
    assert r["upload"]["name"] == "say.wav" and len(asr.seen) == 1


def test_record_with_fake_microphone_on_localhost(server, pw, tmp_path):
    base, asr = server
    mic = tmp_path / "mic-padded.wav"
    assert voice_check.prepare_mic(tone_wav(tmp_path / "mic.wav", secs=2), mic) == pytest.approx(2.0)
    with wave.open(str(mic)) as w:
        assert w.getnframes() == 5 * 16000                       # 末尾补 3 秒静音
    br = voice_check.launch(pw, fake_mic_wav=mic)
    try:
        r = voice_check.record(br, base, seconds=2.5, timeout_ms=T)
    finally:
        br.close()
    assert r["http"] == 200 and r["status"] == "created" and r["row_tagged"] is True, r
    assert r["upload"]["name"] == "voice.webm" and r["recorder_mime"].startswith("audio/webm")
    assert r["upload"]["size"] > 1000 and len(asr.seen) == 1


def test_insecure_context_hides_record_button(server, pw):
    base, _ = server
    br = voice_check.launch(pw, insecure=True)
    try:
        r = voice_check.insecure_check(br, base)
    finally:
        br.close()
    assert r["secure_context"] is False
    assert r["record_button_visible"] is False and r["file_input_visible"] is True
    assert "不允许录音" in r["hint"]


def test_localhost_shows_record_button_and_file_input(server, pw):
    base, _ = server
    br = voice_check.launch(pw)
    try:
        ctx = voice_check._context(br, base)
        page = ctx.new_page()
        voice_check._open(page, base + "/")
        assert page.evaluate("window.isSecureContext") is True
        assert page.is_visible("#rec") and page.is_visible("#af")
        assert page.get_attribute("#af", "accept") == "audio/*" and page.get_attribute("#af", "capture") is not None
        assert page.inner_text("#vhint") == ""
        ctx.close()
    finally:
        br.close()


def test_transcription_failure_shows_message_and_focuses_textbox(server, pw, tmp_path):
    base, asr = server
    bad = tone_wav(tmp_path / "bad.wav", secs=1.0, hz=220.0)
    asr.fail.add(hashlib.sha256(bad.read_bytes()).hexdigest())
    br = voice_check.launch(pw)
    try:
        r = voice_check.upload(br, base, bad, timeout_ms=T)
    finally:
        br.close()
    assert r["http"] == 422 and r["detail"] == "转写失败，请改用文字上报"
    assert r["page_message"] == "出错：转写失败，请改用文字上报" and r["focus_on_textbox"] is True


def test_text_report_still_works(server, pw):
    base, _ = server
    br = voice_check.launch(pw)
    try:
        ctx = voice_check._context(br, base)
        page = ctx.new_page()
        voice_check._open(page, base + "/")
        page.fill("#t", SAID)
        page.click("#f button")
        page.wait_for_function("() => document.querySelector('#q').textContent.startsWith('已建单')")
        page.wait_for_function("() => document.querySelectorAll('#tb tbody tr').length === 1")
        assert not page.inner_text("#tb tbody tr td:last-child").startswith("语音转写")
        ctx.close()
    finally:
        br.close()


def test_page_pure_functions(server, pw):
    base, _ = server
    br = voice_check.launch(pw)
    try:
        ctx = voice_check._context(br, base)
        page = ctx.new_page()
        voice_check._open(page, base + "/")
        ev = page.evaluate
        full = "{isSecureContext: %s, MediaRecorder: function(){}, navigator: {mediaDevices: {getUserMedia(){}}}}"
        assert ev("canRecord(%s)" % (full % "true")) is True
        assert ev("canRecord(%s)" % (full % "false")) is False
        assert ev("canRecord({isSecureContext: true, navigator: {mediaDevices: {getUserMedia(){}}}})") is False
        assert ev("canRecord({isSecureContext: true, MediaRecorder: function(){}, navigator: {}})") is False
        assert ev("canRecord(null)") is False
        assert ev("pickRecording(t => t.startsWith('audio/webm'))") == {"mimeType": "audio/webm;codecs=opus", "ext": "webm"}
        assert ev("pickRecording(t => t === 'audio/mp4')") == {"mimeType": "audio/mp4", "ext": "m4a"}      # Safari
        assert ev("pickRecording(t => t === 'audio/ogg;codecs=opus')") == {"mimeType": "audio/ogg;codecs=opus", "ext": "ogg"}
        assert ev("pickRecording(t => false)") == {"mimeType": "", "ext": ""}
        assert ev("pickRecording(t => { throw new Error('x') })") == {"mimeType": "", "ext": ""}
        assert ev("['audio/webm;codecs=opus','audio/mp4','audio/aac','audio/ogg','audio/wav','audio/mpeg','',null]"
                  ".map(extFor)") == ["webm", "m4a", "m4a", "ogg", "wav", "mp3", "", ""]
        ctx.close()
    finally:
        br.close()


def test_cli_against_running_server(server, tmp_path, capsys):
    base, _ = server
    argv = ["--base", base, "--upload", str(tone_wav(tmp_path / "a.wav")), "--record",
            str(tone_wav(tmp_path / "m.wav", secs=1.5)), "--insecure-check", "--out", str(tmp_path / "out")]
    got = {}
    th = threading.Thread(target=lambda: got.update(rc=voice_check.main(argv)))   # 另开线程：本模块的 pw 已占用当前线程的事件循环
    th.start()
    th.join(timeout=180)
    assert got.get("rc") == 0
    import json
    res = json.loads((tmp_path / "out" / "voice-check.json").read_text(encoding="utf-8"))["results"]
    assert [r["step"] for r in res] == ["upload:a.wav", "record", "insecure"]
    assert voice_check.main(["--base", "http://example.com:80"]) == 2


def test_offline_page_disables_voice(tmp_path, monkeypatch, pw):
    import uvicorn

    from onedept.providers.base import get_provider
    from onedept.web.__main__ import free_port
    from onedept.web.app import create_app
    app = create_app(str(tmp_path / "off.db"), provider=get_provider("offline", run_id="t"))
    port = free_port(8950)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    while not srv.started:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    br = voice_check.launch(pw)
    try:
        ctx = voice_check._context(br, base)
        page = ctx.new_page()
        voice_check._open(page, base + "/")
        page.wait_for_function("() => document.querySelector('#vhint').textContent.startsWith('统计模式')")
        assert not page.is_visible("#rec") and page.is_disabled("#af")
        ctx.close()
    finally:
        br.close()
        srv.should_exit = True
        th.join(timeout=10)
