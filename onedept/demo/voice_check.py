"""语音上报页面检查（D-027、Q-047）：无头 Chromium 打开产品首页，经页面上传音频、用假麦克风录音，看能不能出单。

用法（在 dev/ 下，先自己启动产品服务，provider 由那个服务决定；本脚本不读 Key、不直接请求平台）：
  .venv/bin/python -m onedept.demo.voice_check --base http://127.0.0.1:<端口> \\
      [--upload a.wav b.m4a c.webm] [--record 说话.wav] [--insecure-check] [--out runs/voice-check-<日期>]

- --upload：逐个经页面的「选择音频文件」上传，等接口返回，再看页面提示与异常单表。
- --record：Chromium 假音频设备（--use-fake-device-for-media-stream --use-fake-ui-for-media-stream
  --use-file-for-fake-audio-capture=<wav>）把这段 wav 当麦克风输入；在页面点「录音」，录 --record-seconds 秒后点「停止并上报」。
  wav 要 16 位 PCM。Chromium 会循环播放这个文件（实测 %noloop 后缀不起作用），所以脚本先复制到临时目录（路径里没有中文），
  末尾补 3 秒静音；--record-seconds 缺省为原文件时长 + 1 秒，录完时还在静音段里，不会录进第二遍。
- --insecure-check：用 Chromium 的 --host-resolver-rules 把 opc-lan.test 指到 127.0.0.1，以非安全上下文打开同一页面，
  核对录音按钮不出现、选择音频文件仍在。
- 浏览器只放行本机地址（127.0.0.1、localhost、opc-lan.test），其余请求一律拦掉；平台请求由服务端发出，不经浏览器。
- 输出：每一步一行；--out 时另写 voice-check.json（含页面提示、HTTP 状态、转写文本、调用的白名单字段）。
  有一步没出单（HTTP 不是 200）退出码为 1。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
import wave
from pathlib import Path
from urllib.parse import urlparse

ALIAS = "opc-lan.test"
LOCAL_HOSTS = ("127.0.0.1", "localhost", ALIAS)
DONE_JS = ("() => { const q = document.querySelector('#q').textContent; "
           "return q && !q.startsWith('转写中') && !q.startsWith('录音中'); }")


def _route(r):
    if (urlparse(r.request.url).hostname or "") in LOCAL_HOSTS:
        r.continue_()
    else:
        r.abort("internetdisconnected")


def _context(browser, base: str, mic: bool = False):
    ctx = browser.new_context(viewport={"width": 1100, "height": 800})
    if mic:
        ctx.grant_permissions(["microphone"], origin=base)
    ctx.route("**/*", _route)
    return ctx


def _open(page, url: str) -> None:
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_function("() => document.querySelector('#prov').textContent.length > 0", timeout=15000)


def _outcome(page, resp, step: str, timeout_ms: int) -> dict:
    """接口返回后，等页面提示与异常单表更新，收集这一步的结果。"""
    try:
        body = resp.json()
    except Exception:
        body = {}
    page.wait_for_function(DONE_JS, timeout=timeout_ms)
    out = {"step": step, "http": resp.status, "page_message": page.inner_text("#q"),
           "focus_on_textbox": page.evaluate("document.activeElement && document.activeElement.id === 't'"),
           "upload": page.evaluate("window.__voice.last")}
    if resp.status == 200:
        out.update(status=body.get("status"), transcript=body.get("transcript"), asr=body.get("asr"),
                   ticket=(body.get("ticket") or {}).get("id"), draft_id=body.get("draft_id"))
        if out["ticket"]:
            page.wait_for_function(
                "id => [...document.querySelectorAll('#tb tbody tr')].some(tr => tr.cells[0].textContent === id"
                " && tr.cells[6].textContent.startsWith('语音转写'))", arg=out["ticket"], timeout=timeout_ms)
            out["row_tagged"] = True
    else:
        out["detail"] = body.get("detail")
    return out


def upload(browser, base: str, path: Path, timeout_ms: int = 180000) -> dict:
    ctx = _context(browser, base)
    page = ctx.new_page()
    try:
        _open(page, base + "/")
        with page.expect_response(lambda r: r.url.endswith("/api/reports/audio"), timeout=timeout_ms) as ri:
            page.set_input_files("#af", str(path))
        return _outcome(page, ri.value, f"upload:{path.name}", timeout_ms)
    finally:
        ctx.close()


def record(browser, base: str, seconds: float, timeout_ms: int = 180000) -> dict:
    ctx = _context(browser, base, mic=True)
    page = ctx.new_page()
    try:
        _open(page, base + "/")
        if not page.is_visible("#rec"):
            return {"step": "record", "http": None, "error": "录音按钮没有出现",
                    "secure_context": page.evaluate("window.isSecureContext")}
        page.click("#rec")
        page.wait_for_function("() => document.querySelector('#rec').textContent.includes('停止')", timeout=15000)
        time.sleep(seconds)
        with page.expect_response(lambda r: r.url.endswith("/api/reports/audio"), timeout=timeout_ms) as ri:
            page.click("#rec")
        out = _outcome(page, ri.value, "record", timeout_ms)
        out["recorder_mime"] = page.evaluate("window.__voice.last && window.__voice.last.type")
        return out
    finally:
        ctx.close()


def insecure_check(browser, base: str) -> dict:
    u = urlparse(base)
    url = f"{u.scheme}://{ALIAS}:{u.port}/"
    ctx = _context(browser, f"{u.scheme}://{ALIAS}:{u.port}")
    page = ctx.new_page()
    try:
        _open(page, url)
        return {"step": "insecure", "url_host": ALIAS, "secure_context": page.evaluate("window.isSecureContext"),
                "record_button_visible": page.is_visible("#rec"), "file_input_visible": page.is_visible("#af"),
                "hint": page.inner_text("#vhint")}
    finally:
        ctx.close()


def prepare_mic(src: Path, dst: Path, pad_s: float = 3.0) -> float:
    """复制成假麦克风文件，末尾补静音；返回原文件时长（秒）。"""
    with wave.open(str(src), "rb") as r:
        params = r.getparams()
        frames = r.readframes(r.getnframes())
    if params.sampwidth != 2 or params.comptype != "NONE":
        raise SystemExit(f"[voice] {src} 不是 16 位 PCM wav")
    with wave.open(str(dst), "wb") as w:
        w.setnchannels(params.nchannels)
        w.setsampwidth(2)
        w.setframerate(params.framerate)
        w.writeframes(frames + b"\0" * (2 * params.nchannels * int(pad_s * params.framerate)))
    return params.nframes / float(params.framerate)


def launch(pw, fake_mic_wav: Path | None = None, insecure: bool = False):
    args = []
    if fake_mic_wav:
        args += ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
                 f"--use-file-for-fake-audio-capture={fake_mic_wav}"]
    if insecure:
        args.append(f"--host-resolver-rules=MAP {ALIAS} 127.0.0.1")
    return pw.chromium.launch(headless=True, args=args)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", required=True, help="已启动的产品服务，例如 http://127.0.0.1:8790")
    ap.add_argument("--upload", nargs="*", default=[], help="经页面上传的音频文件")
    ap.add_argument("--record", default=None, help="当作麦克风输入的 wav（16 位 PCM）")
    ap.add_argument("--record-seconds", type=float, default=None, help="缺省为 --record 文件时长 + 1 秒")
    ap.add_argument("--insecure-check", action="store_true")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    base = a.base.rstrip("/")
    if (urlparse(base).hostname or "") not in ("127.0.0.1", "localhost"):
        print("[voice] --base 只接受本机地址", file=sys.stderr)
        return 2
    from playwright.sync_api import sync_playwright
    results: list[dict] = []
    tmp = Path(tempfile.mkdtemp(prefix="voice-check-"))
    try:
        with sync_playwright() as pw:
            if a.upload:
                br = launch(pw)
                for f in a.upload:
                    results.append(upload(br, base, Path(f).resolve()))
                br.close()
            if a.record:
                mic = tmp / "fake-mic.wav"
                secs = prepare_mic(Path(a.record), mic)
                br = launch(pw, fake_mic_wav=mic)
                results.append(record(br, base, a.record_seconds or secs + 1.0))
                br.close()
            if a.insecure_check:
                br = launch(pw, insecure=True)
                results.append(insecure_check(br, base))
                br.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    bad = 0
    for r in results:
        print("[voice] " + json.dumps(r, ensure_ascii=False))
        if r["step"] != "insecure" and r.get("http") != 200:
            bad += 1
        if r["step"] == "insecure" and (r["secure_context"] or r["record_button_visible"] or not r["file_input_visible"]):
            bad += 1
    if a.out:
        out = Path(a.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "voice-check.json").write_text(json.dumps({"base": base, "results": results}, ensure_ascii=False, indent=2),
                                              encoding="utf-8")
        print(f"[voice] 写出 {out / 'voice-check.json'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
