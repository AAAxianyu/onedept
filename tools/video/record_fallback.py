"""统计模式兜底视频的画面素材（D-014 §6）：按《演示视频脚本与分镜》的统计模式备用版录制、剪辑、加角标，不配音。

    .venv/bin/python tools/video/record_fallback.py --deck offline-d013 --out runs/video-offline-d014-<日期>

- 起一个统计模式应用进程（OPC_PROVIDER=offline、临时数据目录、自动找空闲端口），结束时只终止这个 PID。
- 录四段，都是 1280×720、无头浏览器、只放行本机（断网回放）：
  - 主卡选对的整改，全程，路演模式；
  - 主卡选错的整改，只取效果定格；
  - 空白卡；
  - 控制台文字上报，含一次追问；统计模式下用规则抽取，不调用模型。
- 剪辑顺序对应分镜：
  1. 开场；
  2. 文字上报；
  3. 抽牌到侦探推送、核查、翻牌；
  4. 选对的整改与效果定格；
  5. 同一张牌选错的整改的效果定格；
  6. 月度小结与调用面板；
  7. 空白局翻牌；
  8. 结尾说明卡。
- 全片右上角加角标「统计模式 · 未接平台模型 · 合成场景」，盖住页面自带的回放角标，字样统一。分段字幕只写画面上的事实。
- 自检：成片 ≤ 180 秒；前 4 秒每 0.5 秒抽一帧，相邻帧不同；按固定间隔抽帧，核对角标区域与角标图逐像素接近；
  拼缩略图总览，供按内容验收。
- 原始录屏（webm）、时间线、剪辑清单、抽帧都留在输出目录，思考对话验收前不删。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

DEV = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(DEV))

from onedept import config  # noqa: E402
from onedept.demo import rehearse  # noqa: E402

W, H, FPS = 1280, 720, 25
BADGE_TEXT = "统计模式 · 未接平台模型 · 合成场景"
BADGE_BOX = (918, 6, 1264, 44)          # 盖住页面右上角自带的回放角标（约 928–1260 × 8–42）
CAPTION_Y = 674                          # 底栏中间（页面「自动演示」字样处）
CONSOLE_ZOOM = 1.25
CONSOLE_CROP = "1156:650:28:70"          # 放大后：从统计模式说明行起（标题行裁掉）到异常单表，16:9
FONT = "/System/Library/Fonts/Hiragino Sans GB.ttc"
END_LINES = [
    ("统计模式备用版 · 画面素材（无配音）", 40, "E7ECF5"),
    ("回放：统计模式卡组，开发场景事先预跑", 28, "8A97B2"),
    ("车间与上报都是合成的；未接平台模型，本片没有任何模型调用", 28, "8A97B2"),
    ("接入方案：经 OpenCSG AI Gateway 调用平台模型（平台指向以主办方通知为准）", 26, "5FD4F2"),
]


def _font(size: int):
    from PIL import ImageFont
    return ImageFont.truetype(FONT, size, index=1 if size >= 24 else 0)


def make_badge(path: Path) -> None:
    from PIL import Image, ImageDraw
    x0, y0, x1, y1 = BADGE_BOX
    im = Image.new("RGBA", (x1 - x0, y1 - y0), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, im.width - 1, im.height - 1), radius=8, fill=(10, 16, 32, 255),
                        outline=(95, 212, 242, 255), width=2)
    f = _font(17)
    tw = d.textlength(BADGE_TEXT, font=f)
    d.text(((im.width - tw) / 2, (im.height - 22) / 2), BADGE_TEXT, font=f, fill=(231, 236, 245, 255))
    im.save(path)


def make_caption(text: str, path: Path) -> tuple[int, int]:
    from PIL import Image, ImageDraw
    f = _font(20)
    tw = int(ImageDraw.Draw(Image.new("RGB", (1, 1))).textlength(text, font=f))
    im = Image.new("RGBA", (tw + 36, 40), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, im.width - 1, im.height - 1), radius=10, fill=(17, 26, 46, 240),
                        outline=(245, 165, 36, 255), width=2)
    d.text((18, 7), text, font=f, fill=(255, 207, 112, 255))
    im.save(path)
    return (W - im.width) // 2, CAPTION_Y


def make_end_card(path: Path) -> None:
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (W, H), (10, 16, 32))
    d = ImageDraw.Draw(im)
    y = 220
    for text, size, col in END_LINES:
        f = _font(size)
        tw = d.textlength(text, font=f)
        d.text(((W - tw) / 2, y), text, font=f, fill=tuple(int(col[i:i + 2], 16) for i in (0, 2, 4)))
        y += size + 34
    im.save(path)


def record_console(browser, base: str, out_dir: Path) -> dict:
    """控制台文字上报：一条完整的、一条缺设备（追问一次后补上）。统计模式下抽取用规则。"""
    ctx = browser.new_context(viewport={"width": W, "height": H}, device_scale_factor=1,
                              record_video_dir=str(out_dir), record_video_size={"width": W, "height": H})
    blocked = []

    def route(r):
        u = urlparse(r.request.url)
        if u.scheme in ("data", "blob") or (u.hostname or "") in rehearse.LOCAL_HOSTS:
            return r.continue_()
        blocked.append(r.request.url)
        return r.abort("internetdisconnected")
    ctx.route("**/*", route)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    t0 = time.time()
    marks = {}
    page.goto(f"{base}/", wait_until="domcontentloaded")
    page.wait_for_function("document.querySelector('#prov').textContent.length > 0", timeout=10000)
    page.evaluate(f"document.body.style.zoom = '{CONSOLE_ZOOM}'")   # 控制台是开发页，字小：放大后裁掉标题行
    time.sleep(1.2)
    steps = [("「2号冲压机滑块那边有异响，夜班一直响，还没停」", "已建单"),
             ("冲床那边有点响，停了", "追问"),
             ("2号冲床", "已建单")]
    for text, expect in steps:
        marks[f"type:{text}"] = round(time.time() - t0, 2)
        page.click("#t")
        page.type("#t", text.strip("「」"), delay=90)
        time.sleep(0.5)
        page.click("#f button")
        page.wait_for_function(f"document.querySelector('#q').textContent.includes('{expect}')", timeout=10000)
        marks[f"result:{expect}"] = round(time.time() - t0, 2)
        time.sleep(2.2)
    q = page.inner_text("#q")
    rows = page.eval_on_selector_all("#tb tbody tr", "rs => rs.map(r => r.innerText)")
    shot = out_dir / "console-final.png"
    page.screenshot(path=str(shot))
    vp = page.video.path() if page.video else None
    ctx.close()
    return {"video": str(vp) if vp else None, "seconds": round(time.time() - t0, 1), "marks": marks,
            "final_prompt": q, "rows": rows, "errors": errors, "blocked_external": len(blocked),
            "screenshot": shot.name}


def _phase_t(timeline: list[dict], phase: str, frozen=None, kind=None, last=False) -> float:
    hits = [x["t"] for x in timeline if x["phase"] == phase and (frozen is None or x["frozen"] == frozen)
            and (kind is None or x["kind"] == kind)]
    if not hits:
        raise SystemExit(f"时间线里没有 {phase}/{frozen}/{kind}")
    return hits[-1] if last else hits[0]


def _after(timeline: list[dict], t: float) -> float:
    """t 之后的下一个时间线节点。"""
    nxt = [x["t"] for x in timeline if x["t"] > t + 1e-6]
    return nxt[0] if nxt else t + 5


def ffprobe_duration(p: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                       capture_output=True, text=True, check=True)
    return float(r.stdout.strip())


def assemble(out: Path, raw: dict, lag: float) -> dict:
    """按分镜剪辑。lag：录屏起点早于时间线 t=0 的秒数（页面创建到 goto 之间）。"""
    main, wrong, blank = raw["main"], raw["wrong"], raw["blank"]
    tl = main["timeline"]
    t_load = _phase_t(tl, "loading")
    t_choose = _phase_t(tl, "choosing")
    t_eff = _phase_t(tl, "play2", True, "effect_end")
    t_eff_end = _after(tl, t_eff)
    main_dur = ffprobe_duration(Path(main["video"])) - lag
    wtl = wrong["timeline"]
    w_eff = _phase_t(wtl, "play2", True, "effect_end")
    w_eff_end = _after(wtl, w_eff)
    btl = blank["timeline"]
    b_flip = _phase_t(btl, "await_flip")
    b_sum = _phase_t(btl, "summary")
    con = raw["console"]
    con_dur = ffprobe_duration(Path(con["video"]))
    cap_dir = out / "captions"
    cap_dir.mkdir(exist_ok=True)
    # (输入名, 起, 止, 字幕, 是否控制台裁切)；时间都是时间线秒数，加 lag 换成录屏时间
    pieces = [
        ("main", 0.0, t_load, None, False),
        ("console", 0.6, con_dur - 0.3, "文字上报 · 统计模式用规则抽取，缺设备时追问一次", True),
        ("main", t_load, t_choose, None, False),
        ("main", t_choose, t_eff_end, "选对的整改", False),
        ("wrong", w_eff - 0.8, w_eff_end, "同一张牌 · 换成错的整改", False),
        ("main", t_eff_end, main_dur - 0.2, None, False),
        ("blank", b_flip - 6.0, b_sum + 3.0, "空白局：这张牌里没有埋原因", False),
        ("end", 0.0, 5.0, None, False),
    ]
    badge = out / "badge.png"
    make_badge(badge)
    end_png = out / "end-card.png"
    make_end_card(end_png)
    inputs = {"main": main["video"], "console": con["video"], "wrong": wrong["video"], "blank": blank["video"]}
    args = ["ffmpeg", "-y", "-loglevel", "error"]
    idx = {}
    for k in ("main", "console", "wrong", "blank"):
        idx[k] = len(idx)
        args += ["-i", inputs[k]]
    idx["end"] = len(idx)
    args += ["-loop", "1", "-t", "5", "-framerate", str(FPS), "-i", str(end_png)]
    idx["badge"] = len(idx)
    args += ["-i", str(badge)]
    caps = {}
    for i, (_, _, _, cap, _) in enumerate(pieces):
        if cap:
            p = cap_dir / f"cap-{i}.png"
            caps[i] = (len(idx) + len(caps), make_caption(cap, p))
            args += ["-i", str(p)]
    fl = []
    cut = []
    for i, (src, a, b, cap, crop) in enumerate(pieces):
        off = 0.0 if src in ("end", "console") else lag
        a2, b2 = max(0.0, a + off), b + off
        chain = f"[{idx[src]}:v]trim=start={a2:.3f}:end={b2:.3f},setpts=PTS-STARTPTS,fps={FPS}"
        if crop:
            chain += f",crop={CONSOLE_CROP}"           # 控制台是开发页：裁掉标题行，保持 16:9
        chain += f",scale={W}:{H},setsar=1,format=yuv420p[p{i}]"
        fl.append(chain)
        last = f"p{i}"
        if cap:
            ci, (cx, cy) = caps[i]
            fl.append(f"[{last}][{ci}:v]overlay={cx}:{cy}[c{i}]")
            last = f"c{i}"
        cut.append({"piece": i, "src": src, "start": round(a2, 3), "end": round(b2, 3), "seconds": round(b2 - a2, 3),
                    "caption": cap, "label": last})
    fl.append("".join(f"[{c['label']}]" for c in cut) + f"concat=n={len(cut)}:v=1:a=0[cat]")
    fl.append(f"[cat][{idx['badge']}:v]overlay={BADGE_BOX[0]}:{BADGE_BOX[1]},format=yuv420p[out]")
    mp4 = out / "统计模式兜底视频-画面素材.mp4"
    args += ["-filter_complex", ";".join(fl), "-map", "[out]", "-r", str(FPS), "-c:v", "libx264", "-preset", "medium",
             "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(mp4)]
    (out / "ffmpeg-args.json").write_text(json.dumps(args, ensure_ascii=False, indent=1), encoding="utf-8")
    subprocess.run(args, check=True)
    return {"mp4": mp4.name, "cuts": cut, "lag": lag}


def self_check(out: Path, mp4: Path) -> dict:
    """时长、开场在动、角标在、缩略图总览。"""
    from PIL import Image, ImageChops
    dur = ffprobe_duration(mp4)
    fdir = out / "check-frames"
    if fdir.exists():
        shutil.rmtree(fdir)
    fdir.mkdir()
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp4), "-vf", "fps=2", "-frames:v", "9",
                    str(fdir / "intro-%02d.png")], check=True)
    intro = sorted(fdir.glob("intro-*.png"))
    hashes = [hashlib.sha256(Image.open(p).convert("RGB").tobytes()).hexdigest()[:12] for p in intro]
    moving_pairs = sum(1 for a, b in zip(hashes, hashes[1:]) if a != b)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp4), "-vf", "fps=1/4", str(fdir / "every4s-%03d.png")],
                   check=True)
    badge = Image.open(out / "badge.png").convert("RGB")
    x0, y0, x1, y1 = BADGE_BOX
    diffs = []
    for p in sorted(fdir.glob("every4s-*.png")):
        crop = Image.open(p).convert("RGB").crop((x0, y0, x1, y1))
        diff = ImageChops.difference(crop, badge)
        hist = diff.convert("L").histogram()
        mean = sum(i * n for i, n in enumerate(hist)) / max(1, sum(hist))
        diffs.append(round(mean, 2))
    sheet = out / "contact-sheet.png"
    frames = sorted(fdir.glob("every4s-*.png"))
    cols = 6
    rows = (len(frames) + cols - 1) // cols
    lst = fdir / "_list.txt"
    lst.write_text("".join(f"file '{p.name}'\n" for p in frames))
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
                    "-vf", f"scale=320:-1,tile={cols}x{rows}:padding=6:color=0x0b1020", "-frames:v", "1", str(sheet)],
                   check=True)
    lst.unlink()
    return {"seconds": round(dur, 2), "le_180": dur <= 180.0,
            "intro_frames": len(hashes), "intro_changed_pairs": moving_pairs,
            "intro_moving": moving_pairs == len(hashes) - 1,
            "badge_text": BADGE_TEXT, "badge_mean_abs_diff": diffs,
            "badge_present_all": bool(diffs) and max(diffs) < 4.0, "contact_sheet": sheet.name}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--deck", default="offline-d013")
    ap.add_argument("--main-card", default="C1")
    ap.add_argument("--blank-card", default=None, help="默认取卡组里第一张空白卡")
    ap.add_argument("--out", required=True)
    ap.add_argument("--lag", type=float, default=0.15, help="录屏起点早于时间线 t=0 的秒数")
    ap.add_argument("--reuse-raw", action="store_true", help="不重录，只用输出目录里的 raw.json 重新剪辑")
    ap.add_argument("--redo", default="", help="与 --reuse-raw 合用：只重录这些段（逗号分隔：main,wrong,blank,console）")
    a = ap.parse_args(argv)
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    decks_dir = config.DEV_DIR / "decks"
    deck = json.loads((decks_dir / a.deck / "deck.json").read_text(encoding="utf-8"))
    if deck.get("provider") != "offline":
        raise SystemExit("兜底视频只用统计模式卡组")
    blank = a.blank_card or next(c["card_id"] for c in deck["cards"] if c.get("blank"))
    raw_path = out / "raw.json"
    redo = {x for x in a.redo.split(",") if x}
    raw = json.loads(raw_path.read_text(encoding="utf-8")) if a.reuse_raw else {}
    if not a.reuse_raw or redo:
        from playwright.sync_api import sync_playwright
        raw_dir = out / "raw"
        raw_dir.mkdir(exist_ok=True)
        os.environ["OPC_PROVIDER"] = "offline"
        tmp = Path(tempfile.mkdtemp(prefix="opc66-video-"))
        proc, port = rehearse.start_server(tmp / "data", decks_dir)
        print(f"[video] 应用 PID {proc.pid}，端口 {port}", flush=True)
        raw.update({"deck": a.deck, "port": port, "pid": proc.pid})
        todo = redo or {"main", "wrong", "blank", "console"}
        try:
            rehearse.wait_http(port)
            base = f"http://127.0.0.1:{port}"
            with sync_playwright() as pw:
                br = pw.chromium.launch(headless=True)
                for key, card, fix in (("main", a.main_card, "correct"), ("wrong", a.main_card, "wrong"),
                                       ("blank", blank, None)):
                    if key not in todo:
                        continue
                    d = raw_dir / key
                    d.mkdir(exist_ok=True)
                    r = rehearse.run_once(br, base, a.deck, card, fix, 1.0, frames_dir=None, video_dir=d,
                                          viewport=(W, H), pitch=True)
                    if not r["ok"]:
                        raise SystemExit(f"{key} 段没有正常跑完：{r['errors'] or r['page_errors'] or r['final_phase']}")
                    dst = raw_dir / f"{key}.webm"
                    shutil.move(r["video"], dst)
                    r["video"] = str(dst)
                    raw[key] = r
                    print(f"[video] {key}：{card}/{fix} {r['seconds']} 秒，外网请求拦截 {r['blocked_external']}", flush=True)
                if "console" in todo:
                    d = raw_dir / "console"
                    d.mkdir(exist_ok=True)
                    c = record_console(br, base, d)
                    dst = raw_dir / "console.webm"
                    if dst.exists():
                        dst.rename(raw_dir / f"console-prev-{int(time.time())}.webm")   # 旧录屏留着，验收前不删
                    shutil.move(c["video"], dst)
                    c["video"] = str(dst)
                    raw["console"] = c
                    print(f"[video] console：{c['seconds']} 秒；最后提示「{c['final_prompt']}」；{len(c['rows'])} 张单", flush=True)
                br.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            shutil.rmtree(tmp, ignore_errors=True)
        raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=1), encoding="utf-8")
    cut = assemble(out, raw, a.lag)
    chk = self_check(out, out / cut["mp4"])
    rep = {"deck": a.deck, "main_card": a.main_card, "blank_card": blank, "note": "统计模式 · 未接平台模型 · 合成场景；无配音的画面素材",
           **cut, "check": chk}
    (out / "video.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(chk, ensure_ascii=False))
    return 0 if chk["le_180"] and chk["intro_moving"] and chk["badge_present_all"] else 1


if __name__ == "__main__":
    sys.exit(main())
