"""演示视频第 2 镜（D-028）：假麦克风播放工人配音，在产品首页点「录音」→「停止并上报」，等到建单，整段录屏。

用法（在 dev/ 下；先由思考对话启动产品服务，provider 由那个服务决定；本脚本不读 Key、不直接请求平台）：
  .venv/bin/python -m onedept.web --db runs/video-shot2-<日期>/shot2.db --run-id video-shot2-<日期>     # 另一个终端
  .venv/bin/python tools/video/record_shot2.py --base http://127.0.0.1:<端口> \\
      --voice runs/voice-takes-20261224/配音候选-Li.wav --out runs/video-shot2-<日期> \\
      [--expect-text "喂，三号注塑机那个机械手夹不住了，已经停机了，你赶紧过来看一下。"] [--lead 3] [--tail 3]

- 无头 Chromium，1280×720，打开 `/?pitch=1`（路演模式，字号放大）；只放行本机地址，平台请求由服务端发出。
- 假麦克风：--use-fake-device-for-media-stream --use-fake-ui-for-media-stream --use-file-for-fake-audio-capture。
  配音（16 位 PCM wav）复制到临时目录、末尾补 3 秒静音（Chromium 会循环播放，见 voice_check）。
- 页面加载完先停 --lead 秒（成片里这段放旁白），点「● 录音」，录「配音时长 + 0.3 秒」后点「■ 停止并上报」，
  等页面出现转写和带「语音转写」标签的新单，再停 --tail 秒，结束录屏。
- 时间点：页面里用 MutationObserver 按页面时钟记下 录音开始（按钮变成「停止」）、停止上报（出现「转写中」）、
  转写出现（提示里出现「语音转写：「…」」）、建单出现（异常单表里多了一条「语音转写」）。
  换算到录屏时间：在录屏里找录音按钮区域突变的那一帧作锚点，其余时间点按页面时钟相对锚点平移；
  另在录屏里找异常单表首行突变的那一帧，与平移结果对照，偏差写进 shot2.json。
- 片段：从「点录音 - lead + 0.2 秒」到「建单出现 + tail 秒」，加字幕「工人口述为 AI 合成配音；转写与建单为平台实时调用」，
  把同一条配音按录音开始时刻对齐混进音轨（假麦克风从录音开始时播放这个文件）。
- provider 不是 gateway（例如 mock 测试）时，右上角加「mock 演示 · 不作材料」角标，shot2.json 里 provider 照写；
  成片拼接脚本默认不收这种片段。
- 输出（--out）：`raw/` 原始录屏（webm）、`片段-第2镜.mp4`（H.264 + AAC，1280×720）、`shot2-final.png`（建单后整页截图）、
  `shot2.json`（时间点、转写、单号、设备/部件/紧急度、转写调用的白名单字段、对齐与自检）。
  没出单（HTTP 不是 200 或不是直接建单）退出码为 1。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
DEV = HERE.parents[1]
sys.path.insert(0, str(DEV))
sys.path.insert(0, str(HERE))

from onedept.demo import voice_check  # noqa: E402
from record_fallback import FPS, H, W, _font, ffprobe_duration, make_caption  # noqa: E402

CAPTION = "工人口述为 AI 合成配音；转写与建单为平台实时调用"
MOCK_BADGE = "mock 演示 · 不作材料"
REC_PAD_S = 0.3

HOOK_JS = """() => {
  const S = window.__shot2 = {events: []};
  const mark = k => { if (!S.events.some(e => e.k === k)) S.events.push({k, t: Date.now()}); };
  const rec = document.querySelector('#rec'), q = document.querySelector('#q'), tb = document.querySelector('#tb tbody');
  const voiceRows = () => [...tb.rows].filter(tr => tr.cells[6] && tr.cells[6].textContent.startsWith('语音转写')).length;
  S.voiceRows0 = voiceRows();
  rec.addEventListener('click', () => mark(rec.textContent.includes('停止') ? 'click_stop' : 'click_record'), true);
  new MutationObserver(() => { if (rec.textContent.includes('停止')) mark('rec_started'); })
    .observe(rec, {childList: true, characterData: true, subtree: true});
  new MutationObserver(() => { const s = q.textContent;
      if (s.startsWith('转写中')) mark('uploading');
      else if (s.includes('语音转写：「')) mark('transcript_shown');
      else if (s.startsWith('出错')) mark('error'); })
    .observe(q, {childList: true, characterData: true, subtree: true});
  new MutationObserver(() => { if (voiceRows() > S.voiceRows0) mark('voice_row_shown'); })
    .observe(tb, {childList: true, subtree: true});
  return S.voiceRows0;
}"""


def sha(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def wav_info(p: Path) -> dict:
    with wave.open(str(p), "rb") as r:
        return {"seconds": round(r.getnframes() / float(r.getframerate()), 3), "rate": r.getframerate(),
                "channels": r.getnchannels(), "sampwidth": r.getsampwidth()}


def make_badge(text: str, path: Path) -> tuple[int, int]:
    from PIL import Image, ImageDraw
    f = _font(20)
    tw = int(ImageDraw.Draw(Image.new("RGB", (1, 1))).textlength(text, font=f))
    im = Image.new("RGBA", (tw + 32, 38), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, im.width - 1, im.height - 1), radius=8, fill=(160, 20, 20, 235))
    d.text((16, 6), text, font=f, fill=(255, 255, 255, 255))
    im.save(path)
    return W - im.width - 12, 12


def gray_frames(video: Path, box: tuple[int, int, int, int], t0: float, t1: float, fps: int = FPS) -> list[bytes]:
    """[t0, t1] 内按 fps 抽帧，裁到 box（x, y, w, h），灰度原始字节。"""
    x, y, w, h = box
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(video), "-ss", f"{max(0.0, t0):.3f}", "-t", f"{t1 - max(0.0, t0):.3f}",
                        "-vf", f"fps={fps},crop={w}:{h}:{x}:{y},format=gray", "-f", "rawvideo", "-"],
                       capture_output=True, check=True)
    n = w * h
    return [r.stdout[i:i + n] for i in range(0, len(r.stdout) - n + 1, n)]


def first_change(video: Path, box, t0: float, t1: float, thresh: float = 6.0, fps: int = FPS) -> float | None:
    """box 区域相对 t0 那一帧第一次明显变化的时刻（录屏秒）；没找到返回 None。"""
    fr = gray_frames(video, box, t0, t1, fps)
    if len(fr) < 2:
        return None
    ref = fr[0]
    for i, f in enumerate(fr[1:], 1):
        if sum(abs(a - b) for a, b in zip(ref, f)) / len(f) > thresh:
            return round(max(0.0, t0) + i / fps, 3)
    return None


def _box(bb: dict, pad: int = 2) -> tuple[int, int, int, int]:
    x, y = max(0, int(bb["x"]) - pad), max(0, int(bb["y"]) - pad)
    w = min(W - x, int(bb["width"]) + 2 * pad)
    h = min(H - y, int(bb["height"]) + 2 * pad)
    return x, y, w - w % 2, h - h % 2


def similarity(a: str, b: str) -> float:
    """去掉标点空格后的字符相似度（difflib），只作参考。"""
    import difflib
    k = lambda s: "".join(c for c in (s or "") if c.isalnum())
    return round(difflib.SequenceMatcher(None, k(a), k(b)).ratio(), 3)


def record(pw, base: str, mic: Path, voice_s: float, raw_dir: Path, *, lead: float, tail: float, timeout_ms: int) -> dict:
    br = voice_check.launch(pw, fake_mic_wav=mic)
    ctx = br.new_context(viewport={"width": W, "height": H}, device_scale_factor=1, locale="zh-CN",
                         record_video_dir=str(raw_dir), record_video_size={"width": W, "height": H})
    ctx.grant_permissions(["microphone"], origin=base)
    ctx.route("**/*", voice_check._route)
    errors: list[str] = []
    out: dict = {}
    t_page = time.time()
    page = ctx.new_page()
    page.on("pageerror", lambda e: errors.append(str(e)[:300]))
    try:
        page.goto(base + "/?pitch=1", wait_until="domcontentloaded")
        page.wait_for_function("() => document.querySelector('#prov').textContent.length > 0", timeout=15000)
        page.wait_for_load_state("networkidle")
        out["pitch_mode"] = page.evaluate("document.body.classList.contains('pitch')")
        out["health"] = page.evaluate("fetch('/api/health').then(r => r.json())")
        if not page.is_visible("#rec"):
            out["error"] = "录音按钮没有出现"
            return out
        out["voice_rows_before"] = page.evaluate(HOOK_JS)
        rec_box = _box(page.locator("#rec").bounding_box())
        time.sleep(lead)
        page.click("#rec")
        page.wait_for_function("() => document.querySelector('#rec').textContent.includes('停止')", timeout=15000)
        time.sleep(voice_s + REC_PAD_S)
        with page.expect_response(lambda r: r.url.endswith("/api/reports/audio"), timeout=timeout_ms) as ri:
            page.click("#rec")
        resp = ri.value
        try:
            body = resp.json()
        except Exception:
            body = {}
        out["http"] = resp.status
        page.wait_for_function(voice_check.DONE_JS, timeout=timeout_ms)
        if resp.status == 200 and body.get("status") == "created":
            page.wait_for_function("() => window.__shot2.events.some(e => e.k === 'voice_row_shown')", timeout=timeout_ms)
        time.sleep(tail + 0.6)
        out["page_message"] = page.inner_text("#q")
        out["status"] = body.get("status")
        out["transcript"] = body.get("transcript")
        out["asr"] = body.get("asr")
        out["ticket"] = (body.get("ticket") or {}).get("id")
        out["detail"] = body.get("detail") if resp.status != 200 else None
        out["question"] = body.get("question")
        out["recorder"] = page.evaluate("window.__voice.last")
        out["events_page_ms"] = page.evaluate("window.__shot2.events")
        if out["ticket"]:
            row = page.evaluate("id => { const tr = [...document.querySelectorAll('#tb tbody tr')]"
                                ".find(tr => tr.cells[0].textContent === id); return tr ? [...tr.cells].map(c => c.textContent) : null }",
                                out["ticket"])
            if row:
                out["row"] = dict(zip(["id", "time", "equipment", "component", "fault_category", "urgency", "text"], row))
            out["row_box"] = _box(page.locator("#tb tbody tr").first.bounding_box())
        out["rec_box"] = list(rec_box)
        page.screenshot(path=str(raw_dir.parent / "shot2-final.png"))
    finally:
        out["page_errors"] = errors
        out["t_page_created"] = t_page
        video = page.video
        ctx.close()
        br.close()
        if video:
            out["raw_video"] = str(Path(video.path()))
    return out


def align(rec: dict, raw: Path, lead: float) -> dict:
    """页面时钟 → 录屏秒。锚点是点「录音」：录音按钮区域在录屏里第一次突变的那一帧（鼠标移上去的悬停变色，
    紧接着就是点击；按钮文字要等拿到麦克风后才变，晚约 0.3 秒，所以不拿文字变化作锚点）。建单首行突变作对照。"""
    ev = {e["k"]: e["t"] for e in rec["events_page_ms"]}
    if "click_record" not in ev or "rec_started" not in ev:
        raise SystemExit("[shot2] 页面没有记到点录音或录音开始")
    guess = (ev["click_record"] / 1000.0) - rec["t_page_created"]
    # 录屏比页面创建晚开始 0.2–0.5 秒，guess 偏大；往前找的窗口不超过 lead - 0.3 秒，保证参考帧是页面已静止的那段
    anchor = first_change(raw, tuple(rec["rec_box"]), guess - min(lead - 0.3, 1.5), guess + 1.0)
    note = "录音按钮区域第一次突变（悬停与点击）"
    if anchor is None:
        anchor, note = round(guess, 3), "录屏里没找到按钮突变，按页面创建时刻估算"
    vt = {k: round(anchor + (t - ev["click_record"]) / 1000.0, 3) for k, t in ev.items()}
    out = {"anchor": "click_record", "anchor_method": note, "guess_from_page_created": round(guess, 3),
           "video_seconds": vt}
    if "voice_row_shown" in vt and rec.get("row_box"):
        seen = first_change(raw, tuple(rec["row_box"]), vt["voice_row_shown"] - 1.5, vt["voice_row_shown"] + 1.5)
        out["row_visual"] = seen
        out["row_visual_minus_aligned"] = round(seen - vt["voice_row_shown"], 3) if seen is not None else None
    return out


def cut_clip(raw: Path, voice: Path, out_mp4: Path, work: Path, *, start: float, end: float, voice_at: float,
             mock: bool) -> dict:
    cap_png = work / "cap-shot2.png"
    cx, cy = make_caption(CAPTION, cap_png)
    args = ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(raw),
            "-i", str(voice), "-loop", "1", "-framerate", str(FPS), "-i", str(cap_png)]
    fl = [f"[0:v]fps={FPS},scale={W}:{H},setsar=1[v0]", f"[v0][2:v]overlay={cx}:{cy}:shortest=1[v1]"]
    last = "v1"
    if mock:
        bpng = work / "badge-mock.png"
        bx, by = make_badge(MOCK_BADGE, bpng)
        args += ["-loop", "1", "-framerate", str(FPS), "-i", str(bpng)]
        fl.append(f"[v1][3:v]overlay={bx}:{by}:shortest=1[v2]")
        last = "v2"
    fl.append(f"[{last}]format=yuv420p[v]")
    ms = max(0, int(round(voice_at * 1000)))
    fl.append(f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,adelay={ms}:all=1,apad[a]")
    args += ["-filter_complex", ";".join(fl), "-map", "[v]", "-map", "[a]", "-t", f"{end - start:.3f}",
             "-r", str(FPS), "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart", str(out_mp4)]
    (work / "ffmpeg-args.json").write_text(json.dumps(args, ensure_ascii=False, indent=1), encoding="utf-8")
    subprocess.run(args, check=True)
    return {"caption": CAPTION, "caption_xy": [cx, cy], "caption_png": cap_png.name, "voice_at_clip_s": round(voice_at, 3),
            "mock_badge": MOCK_BADGE if mock else None}


def streams(p: Path) -> list[dict]:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name,width,height,sample_rate",
                        "-of", "json", str(p)], capture_output=True, text=True, check=True)
    return json.loads(r.stdout)["streams"]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", required=True, help="已启动的产品服务，例如 http://127.0.0.1:8790")
    ap.add_argument("--voice", required=True, help="工人配音 wav（16 位 PCM），假麦克风播放、也混进片段音轨")
    ap.add_argument("--out", required=True)
    ap.add_argument("--expect-text", default=None, help="配音台词，只用来算转写相似度（不影响退出码）")
    ap.add_argument("--lead", type=float, default=3.0, help="点录音前页面静止的秒数（成片里放旁白），至少 1 秒")
    ap.add_argument("--tail", type=float, default=3.0, help="建单出现后再录的秒数")
    ap.add_argument("--timeout", type=float, default=180.0, help="等转写与建单的上限（秒）")
    a = ap.parse_args(argv)
    if a.lead < 1.0:
        ap.error("--lead 至少 1 秒（录屏对齐要用页面静止的那段作参考帧）")
    base = a.base.rstrip("/")
    if (urlparse(base).hostname or "") not in ("127.0.0.1", "localhost"):
        print("[shot2] --base 只接受本机地址", file=sys.stderr)
        return 2
    voice = Path(a.voice).resolve()
    info = wav_info(voice)
    if info["sampwidth"] != 2:
        print("[shot2] 配音要 16 位 PCM wav", file=sys.stderr)
        return 2
    out = Path(a.out).resolve()
    raw_dir, work = out / "raw", out / "work"
    for d in (raw_dir, work):
        d.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="shot2-"))
    try:
        mic = tmp / "fake-mic.wav"
        voice_check.prepare_mic(voice, mic)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            rec = record(pw, base, mic, info["seconds"], raw_dir, lead=a.lead, tail=a.tail, timeout_ms=int(a.timeout * 1000))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    provider = (rec.get("health") or {}).get("provider")
    rep = {"note": "演示视频第 2 镜：工人口述为 AI 合成配音（假麦克风播放），转写与建单由页面实时调用产品服务完成",
           "base": base, "provider": provider, "platform_note": (rec.get("health") or {}).get("platform_note"),
           "pitch_mode": rec.get("pitch_mode"),
           "voice": {"path": str(voice.relative_to(DEV)) if voice.is_relative_to(DEV) else voice.name, "sha256": sha(voice), **info},
           "record_seconds": round(info["seconds"] + REC_PAD_S, 3), "lead": a.lead, "tail": a.tail,
           **{k: rec.get(k) for k in ("http", "status", "transcript", "ticket", "row", "asr", "detail", "question",
                                       "page_message", "recorder", "page_errors", "error")}}
    if a.expect_text:
        rep["expect_text"] = a.expect_text
        rep["transcript_similarity"] = similarity(a.expect_text, rec.get("transcript") or "")
    ok = rec.get("http") == 200 and rec.get("status") == "created" and bool(rec.get("ticket")) and "raw_video" in rec
    if "raw_video" in rec and rec.get("events_page_ms"):
        raw = Path(rec["raw_video"])
        rep["raw_video"] = {"path": str(raw.relative_to(out)), "sha256": sha(raw), "seconds": round(ffprobe_duration(raw), 3)}
        al = align(rec, raw, a.lead)
        vt = al["video_seconds"]
        rep["align"] = al
        rep["events_page_ms"] = rec["events_page_ms"]
        if ok and "voice_row_shown" in vt:
            start = max(0.0, vt["click_record"] - a.lead + 0.2)
            end = min(rep["raw_video"]["seconds"] - 0.1, vt["voice_row_shown"] + a.tail)
            mp4 = out / "片段-第2镜.mp4"
            clip = cut_clip(raw, voice, mp4, work, start=start, end=end, voice_at=vt["rec_started"] - start,
                            mock=provider != "gateway")
            ct = {k: round(v - start, 3) for k, v in vt.items()}
            ct["voice_end"] = round(ct["rec_started"] + info["seconds"], 3)
            rep["clip"] = {"path": mp4.name, "sha256": sha(mp4), "seconds": round(ffprobe_duration(mp4), 3),
                           "streams": streams(mp4), "raw_start": round(start, 3), "raw_end": round(end, 3),
                           "times": ct, **clip}
            order = [ct.get(k) for k in ("rec_started", "uploading", "transcript_shown", "voice_row_shown")]
            rep["check"] = {"events_in_order": all(x is not None for x in order) and order == sorted(order),
                            "voice_ends_before_upload": ct["voice_end"] <= (ct.get("uploading") or 0) + 0.05,
                            "has_audio": any(x["codec_type"] == "audio" for x in rep["clip"]["streams"]),
                            "size_1280x720": any(x["codec_type"] == "video" and (x.get("width"), x.get("height")) == (W, H)
                                                 for x in rep["clip"]["streams"])}
            ok = ok and rep["check"]["events_in_order"] and rep["check"]["has_audio"] and rep["check"]["size_1280x720"]
    rep["ok"] = ok
    (out / "shot2.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print("[shot2] " + json.dumps({k: rep.get(k) for k in ("ok", "provider", "http", "status", "ticket", "transcript",
                                                          "transcript_similarity")}, ensure_ascii=False))
    if rep.get("clip"):
        print(f"[shot2] 片段 {out / rep['clip']['path']}（{rep['clip']['seconds']} 秒）；时间点 {rep['clip']['times']}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
