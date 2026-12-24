"""D-028：首页路演模式（?pitch=1）、服务端 --run-id、第 2 镜录制脚本（tools/video/record_shot2.py）。
无头 Chromium + mock provider，不调用平台。mock 转写换成「任何音频都转成同一句合成台词」（录音内容事先不知道哈希）。
"""
from __future__ import annotations

import json
import math
import struct
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api", reason="要 playwright：pip install -r requirements-e6.txt")

from onedept.demo import voice_check  # noqa: E402

DEV = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEV / "tools" / "video"))
import record_shot2  # noqa: E402

LINE = "喂，三号注塑机那个机械手夹不住了，已经停机了，你赶紧过来看一下。"     # 合成台词
T = 30000


class AnyAudio(dict):
    fail_all = False

    def __missing__(self, digest):
        if self.fail_all:
            raise KeyError(digest)
        return LINE


def voice_wav(path, lead=0.5, tone=1.5, tail=0.5, rate=16000):
    """静音 - 正弦 - 静音，当工人配音用。"""
    n0, n1, n2 = int(lead * rate), int(tone * rate), int(tail * rate)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\0\0" * n0 + b"".join(struct.pack("<h", int(9000 * math.sin(2 * math.pi * 330 * i / rate)))
                                              for i in range(n1)) + b"\0\0" * n2)
    return path


@pytest.fixture
def server(tmp_path, monkeypatch, mock_provider):
    import uvicorn

    from onedept.web.__main__ import free_port
    from onedept.web.app import create_app
    asr = AnyAudio()
    monkeypatch.setattr("onedept.web.app._mock_asr_map", lambda: asr)
    app = create_app(str(tmp_path / "shot2.db"), provider=mock_provider)
    port = free_port(8970)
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


def _page(pw, base, path):
    br = voice_check.launch(pw)
    ctx = br.new_context(viewport={"width": 1280, "height": 720})
    ctx.route("**/*", voice_check._route)
    page = ctx.new_page()
    voice_check._open(page, base + path)
    return br, page


def _px(page, sel):
    return page.evaluate(f"parseFloat(getComputedStyle(document.querySelector({json.dumps(sel)})).fontSize)")


def test_pitch_mode_enlarges_and_fits_1280x720(server, pw):
    base, _ = server
    br, page = _page(pw, base, "/?pitch=1")
    try:
        assert page.evaluate("document.body.classList.contains('pitch')")
        assert _px(page, "#q") >= 24 and _px(page, "#tb") >= 19 and _px(page, "h1") >= 30 and _px(page, "#rec") >= 24
        assert not page.is_visible("h1 small")
        page.fill("#t", "3号注塑机机械手夹不住，停机了")
        page.click("#f button")
        page.wait_for_function("() => document.querySelectorAll('#tb tbody tr').length === 1", timeout=T)
        for sel in ("#rec", "#q", "#tb tbody tr", "#voice label"):
            bb = page.locator(sel).first.bounding_box()
            assert bb and bb["y"] + bb["height"] <= 720 and bb["x"] + bb["width"] <= 1280, sel
        assert page.is_visible("#voice label") and page.inner_text("#voice label").strip() == "选择音频文件"
        assert page.locator("#af").bounding_box()["x"] < 0                       # 原生按钮移出画面，标签当按钮
        t = page.inner_text("#tb tbody tr td:nth-child(2)")
        assert "T" not in t and len(t) == 11 and t[5] == " "                     # 「12-24 16:17」
    finally:
        br.close()


def test_default_mode_unchanged(server, pw):
    base, _ = server
    br, page = _page(pw, base, "/")
    try:
        assert not page.evaluate("document.body.classList.contains('pitch')")
        assert _px(page, "#tb") == 13 and _px(page, "h1") == 20 and page.is_visible("h1 small")
        assert page.is_visible("#af")                                           # Q-047：选择音频文件任何情况下都在
    finally:
        br.close()


def test_pitch_mode_upload_still_works(server, pw, tmp_path):
    base, _ = server
    br, page = _page(pw, base, "/?pitch=1")
    try:
        with page.expect_response(lambda r: r.url.endswith("/api/reports/audio"), timeout=T) as ri:
            page.set_input_files("#af", str(voice_wav(tmp_path / "u.wav")))
        assert ri.value.status == 200
        page.wait_for_function("() => document.querySelector('#q').textContent.startsWith('已建单')", timeout=T)
        page.wait_for_function("() => (document.querySelector('#tb tbody tr td:last-child')?.textContent || '')"
                               ".startsWith('语音转写')", timeout=T)
    finally:
        br.close()


def test_create_app_run_id(tmp_path, monkeypatch):
    monkeypatch.setenv("OPC_PROVIDER", "mock")
    from onedept.web.app import create_app
    app = create_app(str(tmp_path / "r.db"), run_id="video-shot2-test")
    assert app.state.get_provider().run_id == "video-shot2-test"
    assert create_app(str(tmp_path / "r2.db")).state.get_provider().run_id.startswith("adhoc-")


def test_web_main_run_id_flag(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPC_PROVIDER", "mock")
    import onedept.web.__main__ as wm
    seen = {}
    monkeypatch.setattr(wm.uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    monkeypatch.setattr(sys, "argv", ["x", "--db", str(tmp_path / "m.db"), "--run-id", "video-shot2-x", "--port", "8999"])
    wm.main()
    out = capsys.readouterr().out
    assert "实际端口 8999；" in out and "run_id=video-shot2-x" in out and seen["host"] == "127.0.0.1"
    assert seen["app"].state.get_provider().run_id == "video-shot2-x"


def _run_main(argv):
    got = {}
    th = threading.Thread(target=lambda: got.update(rc=record_shot2.main(argv)))   # 本模块的 pw 占着当前线程的事件循环
    th.start()
    th.join(timeout=240)
    return got.get("rc")


def _pcm(mp4: Path, rate=8000) -> list[int]:
    import array
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(mp4), "-vn", "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"],
                       capture_output=True, check=True)
    a = array.array("h")
    a.frombytes(r.stdout)
    return list(a)


def _rms(x):
    return math.sqrt(sum(v * v for v in x) / max(1, len(x)))


def test_record_shot2_end_to_end_on_mock(server, tmp_path):
    base, _ = server
    voice = voice_wav(tmp_path / "voice.wav")
    out = tmp_path / "shot2"
    rc = _run_main(["--base", base, "--voice", str(voice), "--out", str(out), "--expect-text", LINE,
                    "--lead", "1.5", "--tail", "1.0", "--timeout", "30"])
    rep = json.loads((out / "shot2.json").read_text(encoding="utf-8"))
    assert rc == 0 and rep["ok"], rep
    assert rep["provider"] == "mock" and rep["pitch_mode"] is True and rep["http"] == 200 and rep["status"] == "created"
    assert rep["transcript"] == LINE and rep["transcript_similarity"] == 1.0 and rep["row"]["text"].startswith("语音转写")
    assert rep["ticket"] == rep["row"]["id"] and rep["asr"]["provider"] == "mock" and rep["page_errors"] == []
    assert rep["voice"]["seconds"] == pytest.approx(2.5) and rep["record_seconds"] == pytest.approx(2.8)
    c = rep["clip"]
    assert c["caption"] == "工人口述为 AI 合成配音；转写与建单为平台实时调用" and c["mock_badge"]
    assert {(s["codec_type"], s["codec_name"]) for s in c["streams"]} == {("video", "h264"), ("audio", "aac")}
    assert all(rep["check"].values()), rep["check"]
    ct = c["times"]
    assert ct["click_record"] == pytest.approx(1.3, abs=0.15)                   # 片段从点录音前 lead - 0.2 秒开始
    assert ct["click_record"] < ct["rec_started"] < ct["voice_end"] <= ct["uploading"] + 0.05
    assert ct["uploading"] <= ct["transcript_shown"] <= ct["voice_row_shown"]
    assert c["voice_at_clip_s"] == ct["rec_started"]
    assert c["seconds"] == pytest.approx(ct["voice_row_shown"] + 1.0, abs=0.15)
    assert abs(rep["align"]["row_visual_minus_aligned"]) <= 0.3               # 两处录屏突变互相印证
    # 音轨：配音按录音开始对齐（配音开头 0.5 秒静音，之后 1.5 秒正弦）
    pcm, r = _pcm(out / c["path"]), 8000
    at = c["voice_at_clip_s"]
    assert _rms(pcm[: int((at + 0.4) * r)]) < 50
    assert _rms(pcm[int((at + 0.7) * r): int((at + 1.8) * r)]) > 1000
    assert _rms(pcm[int((at + 2.2) * r):]) < 50
    # 字幕在画面上：片段中间一帧的字幕区域与字幕图接近
    from PIL import Image, ImageChops
    fr = tmp_path / "mid.png"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{c['seconds'] / 2:.2f}", "-i", str(out / c["path"]),
                    "-frames:v", "1", str(fr)], check=True)
    cap = Image.open(out / "work" / c["caption_png"]).convert("RGBA")
    x, y = c["caption_xy"]
    region = Image.open(fr).convert("RGB").crop((x, y, x + cap.width, y + cap.height))
    ref = Image.new("RGB", cap.size, (255, 255, 255))
    ref.paste(cap, mask=cap.split()[3])
    h = ImageChops.difference(region, ref).convert("L").histogram()
    assert sum(i * n for i, n in enumerate(h)) / sum(h) < 25
    assert (out / "shot2-final.png").exists() and (out / rep["raw_video"]["path"]).exists()


def test_record_shot2_transcription_failure(server, tmp_path):
    base, asr = server
    asr.fail_all = True
    out = tmp_path / "fail"
    rc = _run_main(["--base", base, "--voice", str(voice_wav(tmp_path / "v.wav")), "--out", str(out),
                    "--lead", "1.0", "--tail", "0.5", "--timeout", "30"])
    rep = json.loads((out / "shot2.json").read_text(encoding="utf-8"))
    assert rc == 1 and not rep["ok"] and rep["http"] == 422 and rep["detail"] == "转写失败，请改用文字上报"
    assert "clip" not in rep and not (out / "片段-第2镜.mp4").exists()


def test_record_shot2_rejects_bad_args(tmp_path):
    assert record_shot2.main(["--base", "http://example.com", "--voice", "x.wav", "--out", str(tmp_path)]) == 2
    p = tmp_path / "8bit.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(1)
        w.setframerate(8000)
        w.writeframes(b"\x80" * 800)
    assert record_shot2.main(["--base", "http://127.0.0.1:9", "--voice", str(p), "--out", str(tmp_path / "o")]) == 2
    with pytest.raises(SystemExit):                                            # 点录音前至少停 1 秒（对齐要用）
        record_shot2.main(["--base", "http://127.0.0.1:9", "--voice", str(p), "--out", str(tmp_path / "o"), "--lead", "0.5"])
