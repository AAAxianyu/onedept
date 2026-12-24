"""正式卡组演示视频的画面素材：用最终 E6 排练的录屏按《演示视频脚本与分镜》剪辑，不配音，不含第 2 镜。

    .venv/bin/python tools/video/cut_formal.py --e6 runs/e6-formal-ui-20261224 --out runs/video-formal-ui-20261224

- 只剪辑，不录制、不起应用、不调平台。素材全部来自同一次 E6 排练（平台正式卡组回放，断网条件）：
  - 第 1 次运行（C1，选对的整改，路演模式）的录屏 `video/*.webm`：开场、抽牌到翻牌、选整改与效果定格、月度小结；
  - 同一批排练的定格截图 `freezes/`：C1 选错的整改的效果定格、空白局 C4 的翻牌定格（页面在这两处本来就是定格）。
- 第 2 镜「本人对手机说一句上报」是本人现场的实时调用，不用合成画面顶替：成片不含这一镜，
  另出「镜1」「镜3至11」两段，本人录好第 2 镜后插在两段之间。旁白由本人录制，只念画面上的数字。
- 字幕只写分镜要求的说明与画面事实，不写数字；页面自带右上角标签「一人设备部 · 正式卡组（平台模型，合成车间）」。
- 录屏起点与 E6 时间线的偏差（lag）从录屏本身测：定格出现、消失时整屏突变，取突变时刻与时间线节点偏移的中位数。
- 自检：成片 ≤ 180 秒（加上第 2 镜的预留时长也 ≤ 180 秒）；前 4 秒每 0.5 秒抽一帧，相邻帧都不同；每 4 秒抽一帧拼缩略图总览。
- 输出目录里留剪辑清单、字幕图、抽帧与 video.json，思考对话验收前不删。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEV = HERE.parents[1]
sys.path.insert(0, str(HERE))
from record_fallback import FPS, H, W, _font, ffprobe_duration, make_caption  # noqa: E402

SHOT2_RESERVE = 18.0          # 分镜第 2 镜 0:12–0:30，给本人预留的时长（只用于总时长自检）
CAPTIONS = {
    "synthetic": "合成场景",
    "check": "现场回报由模拟器按埋的原因生成（合成）",
    "reveal": "翻牌显示的是截至整改决定日的状态；演示卡为挑选的例子，总体数字见测试表",
    "fix_correct": "选对的整改",
    "fix_wrong": "同一张牌 · 换成错的整改",
    "blank": "另一张牌 · 空白局：这张牌里没有埋原因",
}
END_LINES = [
    ("一人设备部 · 演示画面（平台正式卡组回放）", 40, "E7ECF5"),
    ("每张牌事先在平台上跑完；台上只保留一次实时调用（入口那条上报）", 26, "8A97B2"),
    ("车间是合成的；根因由独立会话埋入，侦探事先不知道答案", 26, "8A97B2"),
    ("演示卡为挑选的例子，总体数字见测试表", 26, "8A97B2"),
    ("经 OpenCSG AI Gateway 调用平台模型（平台指向以主办方通知为准）", 26, "5FD4F2"),
]
PANEL_CROP = (648, 64, 1264, 410)       # 月度小结右栏「平台调用」面板（16:9 区域），第 11 镜放大


def sha(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def make_end_card(path: Path) -> None:
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (W, H), (10, 16, 32))
    d = ImageDraw.Draw(im)
    y = 190
    for text, size, col in END_LINES:
        f = _font(size)
        tw = d.textlength(text, font=f)
        d.text(((W - tw) / 2, y), text, font=f, fill=tuple(int(col[i:i + 2], 16) for i in (0, 2, 4)))
        y += size + 34
    im.save(path)


def make_panel_zoom(src: Path, path: Path) -> None:
    from PIL import Image
    Image.open(src).convert("RGB").crop(PANEL_CROP).resize((W, H), Image.LANCZOS).save(path)


def measure_lag(video: Path, tl: list[dict], work: Path) -> dict:
    """录屏时间 = 时间线时间 + lag。定格出现与消失时整屏突变：把录屏逐帧（25 帧/秒，缩到 160×90 灰度）求相邻帧差，
    在时间线每个定格起止时刻的 [t-0.4, t+0.6] 秒内找最大的突变，偏移取中位数。
    （E6 的逐页截图是在时间线节点之后才截的，有半秒左右的截图延迟，不能用来对时间。）"""
    from PIL import Image, ImageChops
    d = work / "lag-frames"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-vf", f"fps={FPS},scale=160:90,format=gray",
                    str(d / "f-%05d.png")], check=True)
    ims = [Image.open(p).convert("L") for p in sorted(d.glob("f-*.png"))]

    def mad(a, b):
        h = ImageChops.difference(a, b).histogram()
        return sum(i * n for i, n in enumerate(h)) / max(1, sum(h))
    diff = [0.0] + [mad(ims[i - 1], ims[i]) for i in range(1, len(ims))]
    events = []
    for i, x in enumerate(tl):
        if x["frozen"]:
            events += [(f"start-{x['kind']}", x["t"]), (f"end-{x['kind']}", tl[i + 1]["t"])]
    out = []
    for name, t in events:
        ks = range(max(1, round((t - 0.4) * FPS)), min(len(diff), round((t + 0.6) * FPS) + 1))
        k = max(ks, key=diff.__getitem__)
        out.append({"event": name, "t": t, "video_t": round(k / FPS, 3), "offset": round(k / FPS - t, 3),
                    "jump": round(diff[k], 2)})
    shutil.rmtree(d)
    return {"lag": round(statistics.median(x["offset"] for x in out), 3),
            "method": "定格起止时整屏突变：逐帧差最大处与时间线节点的偏移，取中位数", "samples": out}


def _t(tl: list[dict], phase: str, frozen=None, kind=None) -> float:
    hits = [x["t"] for x in tl if x["phase"] == phase and (frozen is None or x["frozen"] == frozen)
            and (kind is None or x["kind"] == kind)]
    if not hits:
        raise SystemExit(f"时间线里没有 {phase}/{frozen}/{kind}")
    return hits[0]


def _next(tl: list[dict], t: float) -> float:
    return next(x["t"] for x in tl if x["t"] > t + 1e-6)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--e6", required=True, help="E6 运行目录（含 e6.json、video/、freezes/、frames/）")
    ap.add_argument("--out", required=True)
    ap.add_argument("--blank-card", default="C4")
    a = ap.parse_args(argv)
    e6dir, out = Path(a.e6).resolve(), Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    e6 = json.loads((e6dir / "e6.json").read_text(encoding="utf-8"))
    if e6.get("deck_provider") != "gateway" or not e6.get("e6_pass"):
        raise SystemExit("只用平台正式卡组、已通过的 E6 排练")
    main_row = next(r for r in e6["rows"] if r.get("video") and r["card"] == "C1" and r["fix"] == "correct")
    video = Path(main_row["video"])
    run_tag = f"run{main_row['run']:02d}-C1-correct"
    tl = main_row["timeline"]
    wrong_png = sorted(e6dir.glob("freezes/run*-C1-wrong-*-effect_end.png"))[0]
    blank_png = sorted(e6dir.glob(f"freezes/run*-{a.blank_card}-blank-*-reveal.png"))[0]
    summary_png = e6dir / "frames" / run_tag / sorted(p.name for p in (e6dir / "frames" / run_tag).glob("*-summary-final.png"))[0]

    work = out / "work"
    work.mkdir(exist_ok=True)
    rel = lambda p: str(Path(p).resolve().relative_to(DEV))   # 相对 dev/
    lag = measure_lag(video, tl, work)
    L = lag["lag"]

    t_load, t_push = _t(tl, "loading"), _t(tl, "play1", True, "push")
    t_check = _t(tl, "play1", True, "check")
    t_reveal = _t(tl, "flipping", True, "reveal")
    t_choose, t_play2 = _t(tl, "choosing"), _t(tl, "play2")
    t_eff = _t(tl, "play2", True, "effect_end")
    t_check_end, t_reveal_end, t_eff_end = _next(tl, t_check), _next(tl, t_reveal), _next(tl, t_eff)
    vdur = ffprobe_duration(video)
    t_end = vdur - L - 0.1

    end_png, panel_png = work / "end-card.png", work / "panel-zoom.png"
    make_end_card(end_png)
    make_panel_zoom(summary_png, panel_png)
    # (镜号, 输入, 起, 止, 字幕键, 末帧延长秒)；视频输入的起止是时间线秒数，加 lag 换成录屏时间
    pieces = [
        ("1", "main", 0.0, t_load, None, 0.0),
        ("3-4", "main", t_load, t_push, "synthetic", 0.0),
        ("5", "main", t_push, t_check, None, 0.0),
        ("6", "main", t_check, t_check_end, "check", 0.0),
        ("6-7", "main", t_check_end, t_reveal, None, 0.0),
        ("7", "main", t_reveal, t_reveal_end, "reveal", 0.0),
        ("7-8", "main", t_reveal_end, t_choose, None, 0.0),
        ("8", "main", t_choose, t_play2, None, 0.0),
        ("8", "main", t_play2, t_eff_end, "fix_correct", 0.0),
        ("8", "wrong", 0.0, 6.0, "fix_wrong", 0.0),
        ("9", "main", t_eff_end, t_end, None, 6.0),
        ("10", "blank", 0.0, 10.0, "blank", 0.0),
        ("11", "panel", 0.0, 4.0, None, 0.0),          # 面板第二行就是平台固定表述，不再加字幕
        ("11", "end", 0.0, 5.0, None, 0.0),
    ]
    stills = {"wrong": wrong_png, "blank": blank_png, "panel": panel_png, "end": end_png}
    args = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video)]
    idx = {"main": 0}
    for k, p in stills.items():
        idx[k] = len(idx)
        args += ["-loop", "1", "-framerate", str(FPS), "-t", "12", "-i", str(p)]
    cap_dir = out / "captions"
    cap_dir.mkdir(exist_ok=True)
    caps = {}
    for i, pc in enumerate(pieces):
        if pc[4]:
            p = cap_dir / f"cap-{i:02d}-{pc[4]}.png"
            caps[i] = (len(idx) + len(caps), make_caption(CAPTIONS[pc[4]], p))
            args += ["-i", str(p)]
    fl, cuts, t_out = [], [], 0.0
    for i, (shot, src, s, e, cap, hold) in enumerate(pieces):
        off = L if src == "main" else 0.0
        s2, e2 = max(0.0, s + off), e + off
        chain = f"[{idx[src]}:v]trim=start={s2:.3f}:end={e2:.3f},setpts=PTS-STARTPTS,fps={FPS},scale={W}:{H},setsar=1"
        if hold:
            chain += f",tpad=stop_mode=clone:stop_duration={hold}"
        chain += f",format=yuv420p[p{i}]"
        fl.append(chain)
        last = f"p{i}"
        if cap:
            ci, (cx, cy) = caps[i]
            fl.append(f"[{last}][{ci}:v]overlay={cx}:{cy}[c{i}]")
            last = f"c{i}"
        dur = e2 - s2 + hold
        cuts.append({"piece": i, "shot": shot, "src": "main_video" if src == "main" else rel(stills[src]),
                     "start": round(s2, 3), "end": round(e2, 3), "hold_last_frame": hold, "seconds": round(dur, 3),
                     "out_start": round(t_out, 3), "caption": CAPTIONS.get(cap) if cap else None, "label": last})
        t_out += dur
    fl.append("".join(f"[{c['label']}]" for c in cuts) + f"concat=n={len(cuts)}:v=1:a=0,format=yuv420p[out]")
    mp4 = out / "正式卡组演示-画面素材-不含第2镜.mp4"
    enc = ["-r", str(FPS), "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
    args += ["-filter_complex", ";".join(fl), "-map", "[out]", *enc, str(mp4)]
    (work / "ffmpeg-args.json").write_text(json.dumps(args, ensure_ascii=False, indent=1), encoding="utf-8")
    subprocess.run(args, check=True)

    insert_at = cuts[1]["out_start"]          # 第 1 镜之后、第 3 镜之前
    seg1, seg2 = out / "片段-镜1-开场.mp4", out / "片段-镜3至11.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp4), "-t", f"{insert_at:.3f}", *enc, str(seg1)], check=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{insert_at:.3f}", "-i", str(mp4), *enc, str(seg2)], check=True)

    chk = self_check(out, mp4, work)
    chk["with_shot2_reserve_seconds"] = round(chk["seconds"] + SHOT2_RESERVE, 2)
    chk["with_shot2_le_180"] = chk["with_shot2_reserve_seconds"] <= 180.0
    chk["segments_seconds"] = [round(ffprobe_duration(seg1), 2), round(ffprobe_duration(seg2), 2)]
    rep = {
        "note": "正式卡组演示视频的画面素材：无配音，不含第 2 镜（本人现场上报的实时调用，待本人录制后插入）",
        "e6": {"dir": rel(e6dir), "deck": e6["deck"], "snapshot": e6dir.name.replace("e6-", ""), "passed": f"{e6['passed']}/{e6['runs']}",
               "external_request_attempts": e6["external_request_attempts"], "seconds": e6["seconds"]},
        "sources": {"main_video": {"path": rel(video), "sha256": sha(video), "run": main_row["run"], "card": "C1", "fix": "correct",
                                   "seconds": round(vdur, 2)},
                    "wrong_effect_end": {"path": rel(wrong_png), "sha256": sha(wrong_png)},
                    "blank_reveal": {"path": rel(blank_png), "sha256": sha(blank_png)},
                    "summary_final_for_panel_zoom": {"path": rel(summary_png), "sha256": sha(summary_png), "crop": PANEL_CROP}},
        "lag": lag,
        "shot2": {"insert_at_seconds": insert_at, "reserve_seconds": SHOT2_RESERVE,
                  "how": "本人录好第 2 镜后，依次拼接「片段-镜1-开场」「第 2 镜」「片段-镜3至11」"},
        "mp4": mp4.name, "segments": [seg1.name, seg2.name], "cuts": cuts, "end_card": END_LINES, "check": chk,
    }
    (out / "video.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"lag": L, **chk}, ensure_ascii=False))
    return 0 if chk["le_180"] and chk["with_shot2_le_180"] and chk["intro_moving"] else 1


def self_check(out: Path, mp4: Path, work: Path) -> dict:
    from PIL import Image
    dur = ffprobe_duration(mp4)
    fdir = out / "check-frames"
    if fdir.exists():
        shutil.rmtree(fdir)
    fdir.mkdir()
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp4), "-vf", "fps=2", "-frames:v", "9",
                    str(fdir / "intro-%02d.png")], check=True)
    hs = [hashlib.sha256(Image.open(p).convert("RGB").tobytes()).hexdigest()[:12] for p in sorted(fdir.glob("intro-*.png"))]
    changed = sum(1 for x, y in zip(hs, hs[1:]) if x != y)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp4), "-vf", "fps=1/4", str(fdir / "every4s-%03d.png")],
                   check=True)
    frames = sorted(fdir.glob("every4s-*.png"))
    cols = 6
    lst = work / "_list.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in frames))
    sheet = out / "contact-sheet.png"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-vf",
                    f"scale=320:-1,tile={cols}x{(len(frames) + cols - 1) // cols}:padding=6:color=0x0b1020",
                    "-frames:v", "1", str(sheet)], check=True)
    lst.unlink()
    return {"seconds": round(dur, 2), "le_180": dur <= 180.0, "intro_frames": len(hs), "intro_changed_pairs": changed,
            "intro_moving": changed == len(hs) - 1, "contact_sheet": sheet.name}


if __name__ == "__main__":
    sys.exit(main())
