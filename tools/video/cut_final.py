"""演示视频成片（D-028）：镜1 → 第 2 镜 → 镜3至11，配平台语音合成的旁白，按镜对齐，响度约 -16 LUFS。

    .venv/bin/python tools/video/cut_final.py --e6 runs/e6-formal-ui-20261224 \\
        --narration runs/video-formal-ui-20261224/narration.json --tts runs/video-tts-<日期> \\
        --shot2 runs/video-shot2-<日期> --out runs/video-final-<日期>
    .venv/bin/python tools/video/cut_final.py --check-only [--narration …] [--shot2 …] [--tts …]   # 只核数字与估时长

- 只剪辑、混音，不录制、不起应用、不调平台。画面素材：
  - 镜1、镜3至11：同一次最终 E6 排练（平台正式卡组回放）的录屏与定格截图，切法同 cut_formal.py，
    只是把「推送」「效果」两段从定格起止处拆开，好在定格处多停；
  - 第 2 镜：record_shot2.py 的片段（假麦克风播放工人配音，页面实时调用产品服务；片段自带字幕与配音音轨）。
- 旁白：narration.json 每条台词归一个镜段（shot），tts_lines.py 合成的 wav 逐条放进去：镜段开头空 0.3 秒，
  条与条之间空 0.35 秒（可用 delay 再加），结尾留 0.4 秒。旁白比画面长时，在该镜段的定格处（结尾卡、静帧、
  定格截图或末帧）多停，不加新数字；有定格的镜段，旁白要在定格（含多停）之内念完，不拖到下一个画面。
  第 2 镜：before_record 放在点录音之前（不够就把片段第一帧多停），after_voice 放在配音结束之后，after_ticket
  放在建单出现之后（不够就把片段末帧多停）。工人配音与旁白不重叠（自检）。
- 混音：旁白轨与工人配音轨各自按测得的综合响度调到 -16 / -17 LUFS，混合后再整体调到 -16 LUFS，峰值限幅 -1 dBFS；
  成片 48 kHz 立体声 AAC。video.json 里写测得的综合响度、真峰值与响度范围（loudnorm 第一遍测量）。
- 结尾说明卡加「旁白与配音为 AI 合成（平台语音合成模型 qwen3-tts-flash-realtime）」。
- 数字自检：每条旁白里的阿拉伯数字按顺序在 numbers 里声明出处，逐个到卡组 JSON 取值核对
  （`C1:路径` 取卡片 JSON 字段；`C1:路径|len` 取列表长度；`C1@reveal:系统.first/fa` 按时间机器翻牌页同一规则
  从卡片 JSON 算：整改决定日之前第一次「建议核查」且命中的天数、没命中的建议去重条数；`works:文字` 在作品说明里找）。
  汉字数字（一二两三…）必须落在 non_data_numerals 声明过的词里（每个写明为什么不是数据）。
  字幕、第 2 镜字幕、结尾卡里的数字同样核对（型号里的数字如 qwen3 不算）。
- 自检：成片 ≤ 180 秒；第 2 镜不重叠；数字自检通过；第 2 镜字幕帧与结尾卡帧在成片里看得到（与字幕图、结尾卡图逐像素接近）；
  前 4 秒画面在动；每 4 秒抽一帧拼缩略图总览。任何一项不过，退出码为 1。
- 第 2 镜片段的 provider 不是 gateway，或旁白不是平台语音合成（清单里的模型不对、哈希对不上），要加 --allow-mock，
  成片文件名带「mock干跑-不作材料」，全片右上角加角标。
- 输出目录里留剪辑清单、混音轨、抽帧与 video.json，思考对话验收前不删。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEV = HERE.parents[1]
PROJECT = DEV.parent
sys.path.insert(0, str(HERE))
from cut_formal import CAPTIONS, PANEL_CROP, _next, _t, make_panel_zoom, measure_lag, self_check  # noqa: E402
from record_fallback import FPS, H, W, _font, ffprobe_duration  # noqa: E402

TTS_MODEL = "qwen3-tts-flash-realtime"
SHOT2_CAPTION = "工人口述为 AI 合成配音；转写与建单为平台实时调用"
END_LINES = [
    ("一人设备部 · 演示视频", 40, "E7ECF5"),
    ("每张牌事先在平台上跑完；开头那条语音上报是实时调用", 26, "8A97B2"),
    ("车间是合成的；根因由独立会话埋入，侦探事先不知道答案", 26, "8A97B2"),
    ("演示卡为挑选的例子，总体数字见测试表", 26, "8A97B2"),
    ("旁白与配音为 AI 合成（平台语音合成模型 qwen3-tts-flash-realtime）", 26, "FFCF70"),
    ("经 OpenCSG AI Gateway 调用平台模型（平台指向以主办方通知为准）", 26, "5FD4F2"),
]
MOCK_BADGE = "mock 干跑 · 不作材料"
LEAD, GAP, TAIL = 0.3, 0.35, 0.4          # 镜段开头空白、条间空白、结尾留白（秒）
SHOT2_GAP = 0.25                            # 第 2 镜：配音结束 / 建单出现之后再等多久开口
NARR_LUFS, WORKER_LUFS, TARGET_LUFS = -16.0, -17.0, -16.0
LIMIT = 0.891                               # -1 dBFS
SEG_ORDER = ["1", "2", "3-4", "5", "6", "7", "8a", "8b", "8c", "9", "10", "11"]
CN_NUM = "〇零一二两三四五六七八九十百千万亿"
NUM_RE = re.compile(r"(?<![A-Za-z0-9.])\d+(?:[.:]\d+)?(?![A-Za-z0-9])")
SYSTEMS = ("detective", "b1", "b2", "b3")


def sha(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def rel(p: Path) -> str:
    p = Path(p).resolve()
    return str(p.relative_to(DEV)) if p.is_relative_to(DEV) else p.name


# ---------------------------------------------------------------- 数字自检
def reveal_stats(card: dict) -> dict:
    """与时间机器 tm.js 的 revealStats() 同一规则：整改决定日之前（空白局为全程），每个系统第一次「建议核查」
    且命中的天数（first），以及没命中的建议按 类型|键 去重的条数（fa）。"""
    D = card["days"] if card.get("blank") else card["decision_day"]
    out = {}
    for s in SYSTEMS:
        first, fa = None, set()
        for r in card["nights"].get(s) or []:
            if r["n"] >= D:
                break
            for h in r["hyps"]:
                if not h.get("rec"):
                    continue
                if h.get("hit") and h["hit"] != "pending":
                    if first is None:
                        first = r["n"]
                elif h.get("hit") is None:
                    fa.add(f"{h['type']}|{h['key']}")
        out[s] = {"first": first, "fa": len(fa)}
    return out


def _walk(obj, path: str):
    for part in [p for p in re.split(r"\.(?![^\[]*\])", path) if p]:
        m = re.fullmatch(r"(\w+)?((?:\[[^\]]+\])*)", part)
        if not m:
            raise KeyError(part)
        key, sels = m.group(1), re.findall(r"\[([^\]]+)\]", m.group(2))
        if key is not None:
            obj = obj[int(key)] if isinstance(obj, list) and key.isdigit() else obj[key]
        for s in sels:
            if "=" in s:
                k, v = s.split("=", 1)
                obj = next(x for x in obj if str(x.get(k)) == v)
            else:
                obj = obj[int(s)]
    return obj


def resolve(src: str, deck_dir: Path, works_text: str, cache: dict):
    """出处 → 值。C1:路径 / C1:路径|len / C1@reveal:系统.字段 / works:文字。"""
    if src.startswith("works:"):
        needle = src[len("works:"):]
        return next((ln for ln in works_text.splitlines() if needle in ln), None)
    head, path = src.split(":", 1)
    use_len = path.endswith("|len")
    path = path[:-4] if use_len else path
    card_id, _, calc = head.partition("@")
    if card_id not in cache:
        f = deck_dir / ("deck.json" if card_id == "deck" else f"{card_id}.json")
        cache[card_id] = json.loads(f.read_text(encoding="utf-8"))
    obj = cache[card_id]
    if calc == "reveal":
        obj = reveal_stats(obj)
    elif calc:
        raise KeyError(f"不认识的计算：{calc}")
    v = _walk(obj, path)
    return len(v) if use_len else v


def _num_eq(token: str, value) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        try:
            return abs(float(token) - float(value)) < 1e-9
        except ValueError:
            return False
    if isinstance(value, str):
        return re.search(r"(?<![\d.])" + re.escape(token) + r"(?![\d])", value) is not None
    return False


def uncovered_cn(text: str, phrases: list[str]) -> list[str]:
    """不在声明过的非数据词里的汉字数字（返回带上下文的片段）。"""
    covered = [False] * len(text)
    for ph in sorted(phrases, key=len, reverse=True):
        for m in re.finditer(re.escape(ph), text):
            for i in range(m.start(), m.end()):
                covered[i] = True
    return [text[max(0, i - 3): i + 4] for i, c in enumerate(text) if c in CN_NUM and not covered[i]]


def check_numbers(narr: dict, deck_dir: Path, works: Path, captions: list[str]) -> dict:
    works_text = works.read_text(encoding="utf-8") if works.exists() else ""
    phrases = [x["phrase"] for x in narr.get("non_data_numerals", [])]
    cache: dict = {}
    rows, bad = [], []
    for ln in narr["lines"]:
        toks = NUM_RE.findall(ln["text"])
        decl = ln.get("numbers") or []
        row = {"id": ln["id"], "tokens": toks, "declared": [d["v"] for d in decl], "checks": [],
               "cn_uncovered": uncovered_cn(ln["text"], phrases)}
        if [d["v"] for d in decl] != toks:
            bad.append(f"{ln['id']}：台词里的数字 {toks} 与声明 {[d['v'] for d in decl]} 不一致")
        for d in decl:
            try:
                val = resolve(d["src"], deck_dir, works_text, cache)
                ok = _num_eq(d["v"], val)
            except (KeyError, IndexError, StopIteration, TypeError, ValueError, FileNotFoundError) as e:
                val, ok = f"取值失败：{type(e).__name__} {e}", False
            row["checks"].append({"v": d["v"], "src": d["src"], "value": val if not isinstance(val, str) or len(val) < 120
                                  else val[:120] + "…", "ok": ok})
            if not ok:
                bad.append(f"{ln['id']}：{d['v']} ← {d['src']} 取到 {val!r}")
        if row["cn_uncovered"]:
            bad.append(f"{ln['id']}：汉字数字没有声明 {row['cn_uncovered']}")
        rows.append(row)
    cap_rows = []
    for c in captions:
        toks, cn = NUM_RE.findall(c), uncovered_cn(c, phrases)
        cap_rows.append({"text": c, "tokens": toks, "cn_uncovered": cn})
        if toks or cn:
            bad.append(f"字幕「{c}」里有数字 {toks} {cn}（字幕不写数字）")
    return {"ok": not bad, "problems": bad, "lines": rows, "captions": cap_rows,
            "rule": "旁白数字按顺序声明出处并到卡组 JSON 取值核对；汉字数字只允许出现在声明过的非数据词里；字幕不写数字"}


# ---------------------------------------------------------------- 时长与排布
def spoken_chars(text: str) -> int:
    return sum(1 for c in text if c.isalnum())


def plan_segment(lines: list[dict], durs: dict, picture_until_anchor: float) -> dict:
    t, place = LEAD, []
    for ln in lines:
        t += float(ln.get("delay") or 0)
        place.append({"id": ln["id"], "start": round(t, 3), "end": round(t + durs[ln["id"]], 3)})
        t += durs[ln["id"]] + GAP
    need = (t - GAP + TAIL) if lines else 0.0
    return {"placements": place, "need": round(need, 3), "extra_hold": round(max(0.0, need - picture_until_anchor), 3)}


def plan_shot2(lines: list[dict], durs: dict, times: dict, clip_s: float) -> dict:
    """第 2 镜：录音前 / 配音后 / 建单后三处放旁白。返回首帧多停、末帧多停与排布（时间按多停后的片段计）。"""
    before = [x for x in lines if x.get("at") == "before_record"]
    t, place = LEAD, []
    for ln in before:
        place.append({"id": ln["id"], "start": round(t, 3), "end": round(t + durs[ln["id"]], 3)})
        t += durs[ln["id"]] + GAP
    pre = max(0.0, (t - GAP + 0.3) - times["click_record"]) if before else 0.0
    sh = {k: v + pre for k, v in times.items()}
    prev_end = (t - GAP) if before else 0.0
    for ln in [x for x in lines if x.get("at") in ("after_voice", "after_ticket")]:
        anchor = sh["voice_end"] if ln["at"] == "after_voice" else sh["voice_row_shown"]
        s = max(anchor + SHOT2_GAP, prev_end + GAP)
        place.append({"id": ln["id"], "start": round(s, 3), "end": round(s + durs[ln["id"]], 3)})
        prev_end = s + durs[ln["id"]]
    odd = [x["id"] for x in lines if x.get("at") not in ("before_record", "after_voice", "after_ticket")]
    if odd:
        raise SystemExit(f"第 2 镜台词要写 at（before_record / after_voice / after_ticket）：{odd}")
    post = max(0.0, prev_end + TAIL - (clip_s + pre))
    voice = (sh["rec_started"], sh["voice_end"])
    overlap = [p["id"] for p in place if p["start"] < voice[1] and p["end"] > voice[0]]
    return {"placements": place, "pre_hold": round(pre, 3), "post_hold": round(post, 3), "times": sh,
            "worker_voice": [round(voice[0], 3), round(voice[1], 3)], "overlap_with_worker": overlap,
            "seconds": round(clip_s + pre + post, 3)}


NOMINAL_SHOT2 = {"times": {"click_record": 2.8, "rec_started": 3.07, "voice_end": 10.51, "uploading": 10.85,
                           "transcript_shown": 13.6, "voice_row_shown": 13.65}, "seconds": 16.65,
                 "note": "估算用：lead 3 秒、配音 7.44 秒（配音候选-Li）、转写加建单约 2.8 秒（Q-047 平台实测量级）"}


# ---------------------------------------------------------------- 画面
def make_end_card(path: Path) -> None:
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (W, H), (10, 16, 32))
    d = ImageDraw.Draw(im)
    y = 170
    for text, size, col in END_LINES:
        f = _font(size)
        tw = d.textlength(text, font=f)
        d.text(((W - tw) / 2, y), text, font=f, fill=tuple(int(col[i:i + 2], 16) for i in (0, 2, 4)))
        y += size + 34
    im.save(path)


def make_caption(text: str, path: Path) -> tuple[int, int]:
    from record_fallback import make_caption as mc
    return mc(text, path)


def make_badge(text: str, path: Path) -> tuple[int, int]:
    from record_shot2 import make_badge as mb
    return mb(text, path)


def pieces_for(tl: list[dict], t_end: float) -> list[dict]:
    """镜段 → 画面片段。hold=True 的片段是该镜段多停的位置（片段末帧）；fit=True 表示旁白须在这个片段结束前念完。"""
    t_load, t_push = _t(tl, "loading"), _t(tl, "play1", True, "push")
    t_check = _t(tl, "play1", True, "check")
    t_reveal = _t(tl, "flipping", True, "reveal")
    t_choose, t_play2 = _t(tl, "choosing"), _t(tl, "play2")
    t_eff = _t(tl, "play2", True, "effect_end")
    t_push_end, t_check_end, t_reveal_end, t_eff_end = _next(tl, t_push), _next(tl, t_check), _next(tl, t_reveal), _next(tl, t_eff)
    P = lambda seg, src, s, e, cap=None, base=0.0, hold=False, kind="": dict(seg=seg, src=src, s=s, e=e, cap=cap,
                                                                             base_hold=base, hold=hold, kind=kind)
    return [
        P("1", "main", 0.0, t_load, hold=True, kind="开场末帧"),
        P("2", "shot2", 0.0, 0.0, kind="第 2 镜片段"),
        P("3-4", "main", t_load, t_push, "synthetic", hold=True, kind="快进末帧（备用，正常不需要）"),
        P("5", "main", t_push, t_push_end, hold=True, kind="推送定格"),
        P("5", "main", t_push_end, t_check),
        P("6", "main", t_check, t_check_end, "check", hold=True, kind="核查定格"),
        P("6", "main", t_check_end, t_reveal),
        P("7", "main", t_reveal, t_reveal_end, "reveal", hold=True, kind="翻牌定格"),
        P("7", "main", t_reveal_end, t_choose),
        P("8a", "main", t_choose, t_play2),
        P("8a", "main", t_play2, t_eff, "fix_correct", hold=True, kind="快进末帧（备用）"),
        P("8b", "main", t_eff, t_eff_end, "fix_correct", hold=True, kind="效果定格"),
        P("8c", "wrong", 0.0, 6.0, "fix_wrong", hold=True, kind="静帧"),
        P("9", "main", t_eff_end, t_end, base=6.0, hold=True, kind="月度小结末帧"),
        P("10", "blank", 0.0, 10.0, "blank", hold=True, kind="静帧"),
        P("11", "panel", 0.0, 4.0),
        P("11", "end", 0.0, 5.0, hold=True, kind="结尾卡"),
    ]


# ---------------------------------------------------------------- 音频
def loudness(path: Path) -> dict:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af",
                        "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
                       capture_output=True, text=True, check=True)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", r.stderr, re.S)
    d = json.loads(m.group(0))
    return {"integrated_lufs": float(d["input_i"]), "true_peak_dbtp": float(d["input_tp"]), "lra_lu": float(d["input_lra"])}


def build_track(items: list[tuple[Path, float]], total: float, out: Path) -> None:
    """把若干音频按起点放进一条 48 kHz 单声道轨，长度 total。"""
    args = ["ffmpeg", "-y", "-loglevel", "error"]
    fl = []
    for i, (p, t) in enumerate(items):
        args += ["-i", str(p)]
        ms = max(0, int(round(t * 1000)))
        fl.append(f"[{i}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=mono,adelay={ms}:all=1[a{i}]")
    fl.append("".join(f"[a{i}]" for i in range(len(items))) +
              f"amix=inputs={len(items)}:normalize=0:dropout_transition=0,apad=whole_dur={total:.3f},atrim=0:{total:.3f}[out]")
    args += ["-filter_complex", ";".join(fl), "-map", "[out]", "-c:a", "pcm_s16le", str(out)]
    subprocess.run(args, check=True)


def mix(narr_wav: Path, worker_wav: Path | None, out: Path, work: Path) -> dict:
    ln = loudness(narr_wav)
    gains = {"narration_db": round(NARR_LUFS - ln["integrated_lufs"], 2)}
    rep = {"narration_measured": ln}
    inputs = ["-i", str(narr_wav)]
    fl = [f"[0:a]volume={gains['narration_db']}dB[n]"]
    if worker_wav:
        lw = loudness(worker_wav)
        rep["worker_measured"] = lw
        gains["worker_db"] = round(WORKER_LUFS - lw["integrated_lufs"], 2)
        inputs += ["-i", str(worker_wav)]
        fl += [f"[1:a]volume={gains['worker_db']}dB[w]", "[n][w]amix=inputs=2:normalize=0:dropout_transition=0[m]"]
    else:
        fl.append("[n]anull[m]")
    fl.append(f"[m]alimiter=limit={LIMIT}:level=false[o]")
    pre = work / "audio-premix.wav"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *inputs, "-filter_complex", ";".join(fl), "-map", "[o]",
                    "-c:a", "pcm_s16le", str(pre)], check=True)
    lp = loudness(pre)
    gains["final_db"] = round(TARGET_LUFS - lp["integrated_lufs"], 2)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(pre), "-af",
                    f"volume={gains['final_db']}dB,alimiter=limit={LIMIT}:level=false,aformat=channel_layouts=stereo",
                    "-ar", "48000", "-c:a", "pcm_s16le", str(out)], check=True)
    rep.update(premix_measured=lp, gains=gains, final_measured=loudness(out),
               targets={"narration_lufs": NARR_LUFS, "worker_lufs": WORKER_LUFS, "final_lufs": TARGET_LUFS,
                        "limit_dbfs": -1.0})
    return rep


# ---------------------------------------------------------------- 自检：标注帧
def frame_at(mp4: Path, t: float, png: Path) -> Path:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", str(mp4), "-frames:v", "1", str(png)],
                   check=True)
    return png


def region_diff(frame: Path, ref: Path, xy: tuple[int, int], k: int = 4) -> float:
    """标注在不在：把标注图（带透明度）再叠一次到帧的对应区域上，与原区域比（都缩小 k 倍去掉压缩噪声）。
    标注已经在画面上时，再叠一次几乎不变（差值小）；不在时差值大。与底色无关。"""
    from PIL import Image, ImageChops
    r = Image.open(ref).convert("RGBA")
    x, y = xy
    reg = Image.open(frame).convert("RGB").crop((x, y, x + r.width, y + r.height)).convert("RGBA")
    comp = Image.alpha_composite(reg, r)
    sz = (max(1, r.width // k), max(1, r.height // k))
    a, b = reg.convert("RGB").resize(sz, Image.BOX), comp.convert("RGB").resize(sz, Image.BOX)
    h = ImageChops.difference(a, b).convert("L").histogram()
    return round(sum(i * n for i, n in enumerate(h)) / max(1, sum(h)), 2)


ANNOT_MAX = 20.0          # 实测：标注在 0.7–12，不在 19–48；另取一帧没有该标注的画面作对照，要比它小 10 以上


# ---------------------------------------------------------------- 主流程
def load_tts(tts_dir: Path, ids: list[str]) -> tuple[dict, dict]:
    man = json.loads((tts_dir / "tts-manifest.json").read_text(encoding="utf-8"))
    rows = {r["id"]: r for r in man.get("lines", [])}
    durs, prov = {}, {"model": man.get("model"), "platform": True, "problems": []}
    for i in ids:
        r, wav = rows.get(i), tts_dir / f"{i}.wav"
        if not wav.exists():
            raise SystemExit(f"缺旁白 wav：{wav}")
        durs[i] = round(ffprobe_duration(wav), 3)
        if man.get("model") != TTS_MODEL or not r or not r.get("ok") or r.get("sha256") != sha(wav):
            prov["platform"] = False
            prov["problems"].append(i)
    prov["cost_cny"] = man.get("total", {}).get("cost_cny")
    prov["output_tokens"] = man.get("total", {}).get("output_tokens")
    return durs, prov


def estimate_durs(narr: dict) -> dict:
    cps = float(narr.get("chars_per_second_estimate") or 5.5)
    return {ln["id"]: round(spoken_chars(ln["text"]) / cps, 3) for ln in narr["lines"]}


def layout(narr: dict, durs: dict, piece_secs: dict, shot2_times: dict, shot2_secs: float) -> dict:
    """各镜段的排布与多停。piece_secs：镜段 → [(片段秒数, hold, fit)]。"""
    by_seg: dict[str, list] = {s: [] for s in SEG_ORDER}
    for ln in narr["lines"]:
        if ln["shot"] not in by_seg:
            raise SystemExit(f"{ln['id']} 的镜段 {ln['shot']} 不认识（可用：{SEG_ORDER}）")
        by_seg[ln["shot"]].append(ln)
    segs, t = {}, 0.0
    for s in SEG_ORDER:
        if s == "2":
            p = plan_shot2(by_seg[s], durs, shot2_times, shot2_secs)
            p["start"] = round(t, 3)
            segs[s] = p
            t += p["seconds"]
            continue
        parts = piece_secs[s]
        upto = 0.0
        for secs, hold, _ in parts:
            upto += secs
            if hold:
                break
        p = plan_segment(by_seg[s], durs, upto)
        p["picture"] = round(sum(x[0] for x in parts), 3)
        p["seconds"] = round(p["picture"] + p["extra_hold"], 3)
        p["start"] = round(t, 3)
        segs[s] = p
        t += p["seconds"]
    return {"segments": segs, "total": round(t, 3)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--e6", default="runs/e6-formal-ui-20261224")
    ap.add_argument("--narration", default="runs/video-formal-ui-20261224/narration.json")
    ap.add_argument("--tts", default=None, help="tts_lines.py 的输出目录（每条 <id>.wav 与 tts-manifest.json）")
    ap.add_argument("--shot2", default=None, help="record_shot2.py 的输出目录（shot2.json 与片段）")
    ap.add_argument("--out", default=None)
    ap.add_argument("--deck-dir", default=None, help="卡组目录，缺省按 e6.json 的 deck 找 decks/<deck>")
    ap.add_argument("--works", default=str(PROJECT / "submission" / "作品说明.md"))
    ap.add_argument("--blank-card", default="C4")
    ap.add_argument("--check-only", action="store_true", help="只核数字、估时长，不出片")
    ap.add_argument("--allow-mock", action="store_true", help="允许 mock 的第 2 镜或非平台旁白（只用于干跑）")
    ap.add_argument("--x264-preset", default="medium")
    a = ap.parse_args(argv)
    dev = lambda p: (DEV / p) if not Path(p).is_absolute() else Path(p)
    e6dir, narr_path = dev(a.e6).resolve(), dev(a.narration).resolve()
    narr = json.loads(narr_path.read_text(encoding="utf-8"))
    e6 = json.loads((e6dir / "e6.json").read_text(encoding="utf-8"))
    deck_dir = dev(a.deck_dir) if a.deck_dir else DEV / "decks" / e6["deck"]
    captions = [CAPTIONS[k] for k in CAPTIONS] + [SHOT2_CAPTION] + [x[0] for x in END_LINES]
    nums = check_numbers(narr, deck_dir, Path(a.works), captions)
    main_row = next(r for r in e6["rows"] if r.get("video") and r["card"] == "C1" and r["fix"] == "correct")
    tl = main_row["timeline"]
    video = Path(main_row["video"])
    if not video.is_absolute():
        video = DEV / video

    shot2 = None
    if a.shot2:
        s2dir = dev(a.shot2).resolve()
        shot2 = json.loads((s2dir / "shot2.json").read_text(encoding="utf-8"))
        shot2["_dir"] = s2dir
        if not shot2.get("ok") or "clip" not in shot2:
            raise SystemExit("第 2 镜没有成功的片段（shot2.json 里 ok 不是 true）")
    s2_times = shot2["clip"]["times"] if shot2 else NOMINAL_SHOT2["times"]
    s2_secs = shot2["clip"]["seconds"] if shot2 else NOMINAL_SHOT2["seconds"]

    if a.tts:
        durs, tts_prov = load_tts(dev(a.tts).resolve(), [ln["id"] for ln in narr["lines"]])
    else:
        durs, tts_prov = estimate_durs(narr), {"platform": False, "estimate": True}

    # 画面片段时长：估算阶段用上次测得的 lag 0.13 秒（只影响第 9 镜末尾），出片时用这次测得的 lag 重算
    vdur = ffprobe_duration(video)

    def lay_for(lag_s: float):
        pcs_ = pieces_for(tl, vdur - lag_s - 0.1)
        secs: dict[str, list] = {}
        for pc in pcs_:
            if pc["seg"] != "2":
                secs.setdefault(pc["seg"], []).append((pc["e"] - pc["s"] + pc["base_hold"], pc["hold"], True))
        return pcs_, layout(narr, durs, secs, s2_times, s2_secs)
    pcs, lay = lay_for(0.13)
    summary = {"numbers_ok": nums["ok"], "number_problems": nums["problems"], "total_seconds": lay["total"],
               "le_180": lay["total"] <= 180.0, "durations": "平台语音合成实测" if a.tts else "按 %.1f 字/秒估" %
               float(narr.get("chars_per_second_estimate") or 5.5),
               "shot2": "record_shot2 实录" if shot2 else NOMINAL_SHOT2["note"],
               "holds": {s: (v.get("extra_hold") if s != "2" else {"pre": v["pre_hold"], "post": v["post_hold"]})
                         for s, v in lay["segments"].items()},
               "shot2_overlap": lay["segments"]["2"]["overlap_with_worker"]}
    if a.check_only:
        print(json.dumps(summary, ensure_ascii=False, indent=1))
        return 0 if nums["ok"] and summary["le_180"] and not summary["shot2_overlap"] else 1
    if not (a.tts and shot2 and a.out):
        raise SystemExit("出片要 --tts、--shot2、--out")
    if not nums["ok"]:
        print("\n".join(nums["problems"]), file=sys.stderr)
        raise SystemExit("数字自检没过，不出片")
    mock = shot2.get("provider") != "gateway" or not tts_prov["platform"]
    if mock and not a.allow_mock:
        raise SystemExit(f"第 2 镜 provider={shot2.get('provider')}，旁白平台合成={tts_prov['platform']}：不是平台产物，"
                         "只用于干跑时加 --allow-mock")

    out = dev(a.out).resolve()
    work = out / "work"
    work.mkdir(parents=True, exist_ok=True)
    lag = measure_lag(video, tl, work)
    L = lag["lag"]
    pcs, lay = lay_for(L)
    summary["total_seconds"] = lay["total"]
    wrong_png = sorted(e6dir.glob("freezes/run*-C1-wrong-*-effect_end.png"))[0]
    blank_png = sorted(e6dir.glob(f"freezes/run*-{a.blank_card}-blank-*-reveal.png"))[0]
    run_tag = f"run{main_row['run']:02d}-C1-correct"
    summary_png = sorted((e6dir / "frames" / run_tag).glob("*-summary-final.png"))[0]
    end_png, panel_png = work / "end-card.png", work / "panel-zoom.png"
    make_end_card(end_png)
    make_panel_zoom(summary_png, panel_png)
    s2dir = shot2["_dir"]
    clip = s2dir / shot2["clip"]["path"]
    stills = {"wrong": wrong_png, "blank": blank_png, "panel": panel_png, "end": end_png}

    # 每个镜段多停多少：加在该镜段 hold 片段的末帧
    seg_extra = {s: v.get("extra_hold", 0.0) for s, v in lay["segments"].items() if s != "2"}
    s2p = lay["segments"]["2"]
    args = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-i", str(clip)]
    idx = {"main": 0, "shot2": 1}
    for k, p in stills.items():
        idx[k] = len(idx)
        args += ["-loop", "1", "-framerate", str(FPS), "-t", "30", "-i", str(p)]
    cap_dir = out / "captions"
    cap_dir.mkdir(exist_ok=True)
    caps, n_in = {}, len(idx)
    for i, pc in enumerate(pcs):
        if pc["cap"]:
            p = cap_dir / f"cap-{i:02d}-{pc['cap']}.png"
            caps[i] = (n_in + len(caps), make_caption(CAPTIONS[pc["cap"]], p), p)
            args += ["-i", str(p)]
    badge_in = None
    if mock:
        bpng = work / "badge-mock.png"
        bxy = make_badge(MOCK_BADGE, bpng)
        badge_in = n_in + len(caps)
        args += ["-loop", "1", "-framerate", str(FPS), "-i", str(bpng)]
    fl, cuts, t_out = [], [], 0.0
    held = set()
    for i, pc in enumerate(pcs):
        if pc["src"] == "shot2":
            chain = f"[1:v]fps={FPS},scale={W}:{H},setsar=1"
            if s2p["pre_hold"]:
                chain += f",tpad=start_mode=clone:start_duration={s2p['pre_hold']:.3f}"
            if s2p["post_hold"]:
                chain += f",tpad=stop_mode=clone:stop_duration={s2p['post_hold']:.3f}"
            dur = s2p["seconds"]
            s2_, e2_ = 0.0, shot2["clip"]["seconds"]
        else:
            off = L if pc["src"] == "main" else 0.0
            s2_, e2_ = max(0.0, pc["s"] + off), pc["e"] + off
            hold = pc["base_hold"]
            if pc["hold"] and pc["seg"] not in held:
                hold += seg_extra.get(pc["seg"], 0.0)
                held.add(pc["seg"])
            chain = f"[{idx[pc['src']]}:v]trim=start={s2_:.3f}:end={e2_:.3f},setpts=PTS-STARTPTS,fps={FPS},scale={W}:{H},setsar=1"
            if hold:
                chain += f",tpad=stop_mode=clone:stop_duration={hold:.3f}"
            dur = e2_ - s2_ + hold
        chain += f",format=yuv420p[p{i}]"
        fl.append(chain)
        last = f"p{i}"
        if i in caps:
            ci, (cx, cy), _ = caps[i]
            fl.append(f"[{last}][{ci}:v]overlay={cx}:{cy}[c{i}]")
            last = f"c{i}"
        cuts.append({"piece": i, "segment": pc["seg"], "src": {"main": "main_video", "shot2": rel(clip)}.get(pc["src"])
                     or rel(stills[pc["src"]]), "start": round(s2_, 3), "end": round(e2_, 3),
                     "seconds": round(dur, 3), "out_start": round(t_out, 3), "kind": pc["kind"],
                     "caption": CAPTIONS.get(pc["cap"]) if pc["cap"] else (SHOT2_CAPTION if pc["src"] == "shot2" else None),
                     "label": last})
        t_out += dur
    total = round(t_out, 3)
    fl.append("".join(f"[{c['label']}]" for c in cuts) + f"concat=n={len(cuts)}:v=1:a=0,format=yuv420p[cv]")
    if mock:
        fl.append(f"[cv][{badge_in}:v]overlay={bxy[0]}:{bxy[1]}:shortest=1[out]")
    else:
        fl.append("[cv]null[out]")

    # 镜段起点（按实际片段时长重算，和 layout 一致）
    seg_start = {}
    for c in cuts:
        seg_start.setdefault(c["segment"], c["out_start"])
    tts_dir = dev(a.tts).resolve()
    narr_items, placements = [], []
    text_of = {ln["id"]: ln["text"] for ln in narr["lines"]}
    for s in SEG_ORDER:
        for p in lay["segments"][s]["placements"]:
            g = seg_start[s] + p["start"]
            narr_items.append((tts_dir / f"{p['id']}.wav", g))
            placements.append({"id": p["id"], "segment": s, "start": round(g, 3), "end": round(seg_start[s] + p["end"], 3),
                               "text": text_of[p["id"]]})
    narr_wav, worker_wav, final_wav = work / "narration-track.wav", work / "worker-track.wav", work / "audio-final.wav"
    build_track(narr_items, total, narr_wav)
    s2_audio = work / "shot2-audio.wav"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(clip), "-vn", "-ac", "1", "-ar", "48000",
                    "-c:a", "pcm_s16le", str(s2_audio)], check=True)
    build_track([(s2_audio, seg_start["2"] + s2p["pre_hold"])], total, worker_wav)
    audio = mix(narr_wav, worker_wav, final_wav, work)

    name = "演示视频-成片" + ("-mock干跑-不作材料" if mock else "") + ".mp4"
    mp4 = out / name
    args += ["-i", str(final_wav), "-filter_complex", ";".join(fl), "-map", "[out]", "-map", f"{len(idx) + len(caps) + (1 if mock else 0)}:a",
             "-t", f"{total:.3f}", "-r", str(FPS), "-c:v", "libx264", "-preset", a.x264_preset, "-crf", "20",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart", str(mp4)]
    (work / "ffmpeg-args.json").write_text(json.dumps(args, ensure_ascii=False, indent=1), encoding="utf-8")
    subprocess.run(args, check=True)

    chk = self_check(out, mp4, work)
    fdir = out / "check-frames"
    s2_mid = seg_start["2"] + s2p["pre_hold"] + shot2["clip"]["seconds"] / 2
    end_cut = next(c for c in cuts if c["src"] == rel(end_png))
    f_s2 = frame_at(mp4, s2_mid, fdir / "annot-shot2-caption.png")
    f_end = frame_at(mp4, end_cut["out_start"] + 1.0, fdir / "annot-end-card.png")
    f_neg = frame_at(mp4, seg_start["5"] + 1.0, fdir / "annot-control-shot5.png")     # 对照：推送定格，没有这两处标注
    cap_png = s2dir / "work" / shot2["clip"].get("caption_png", "cap-shot2.png")
    cxy = tuple(shot2["clip"]["caption_xy"])
    d_s2, d_end = region_diff(f_s2, cap_png, cxy), region_diff(f_end, end_png, (0, 0))
    n_s2, n_end = region_diff(f_neg, cap_png, cxy), region_diff(f_neg, end_png, (0, 0))
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                       "stream=codec_type,codec_name,width,height,sample_rate,channels", "-of", "json",
                                       str(mp4)], capture_output=True, text=True, check=True).stdout)["streams"]
    worker = [round(seg_start["2"] + x, 3) for x in s2p["worker_voice"]]
    overl = [p["id"] for p in placements if p["start"] < worker[1] and p["end"] > worker[0]]
    chk.update({
        "streams": probe,
        "h264_aac_1280x720": {(s["codec_type"], s["codec_name"]) for s in probe} == {("video", "h264"), ("audio", "aac")}
        and any(s.get("width") == W and s.get("height") == H for s in probe),
        "numbers_ok": nums["ok"],
        "shot2_no_overlap": not overl, "shot2_overlap_ids": overl,
        "annot_shot2_caption_diff": d_s2, "annot_shot2_caption_control": n_s2,
        "annot_shot2_caption_ok": d_s2 < ANNOT_MAX and n_s2 - d_s2 > 10,
        "annot_end_card_diff": d_end, "annot_end_card_control": n_end,
        "annot_end_card_ok": d_end < ANNOT_MAX and n_end - d_end > 10,
        "loudness_final": audio["final_measured"],
        "loudness_within_1lu": abs(audio["final_measured"]["integrated_lufs"] - TARGET_LUFS) <= 1.0,
        "mock": mock,
    })
    passed = all(chk[k] for k in ("le_180", "intro_moving", "h264_aac_1280x720", "numbers_ok", "shot2_no_overlap",
                                  "annot_shot2_caption_ok", "annot_end_card_ok", "loudness_within_1lu"))
    chk["passed"] = passed
    rep = {
        "note": "演示视频成片（D-028）：旁白与工人配音为平台语音合成（AI 合成），第 2 镜转写与建单为页面实时调用产品服务" +
                ("；本次为 mock 干跑，不作材料" if mock else ""),
        "mp4": mp4.name, "seconds": total,
        "e6": {"dir": rel(e6dir), "deck": e6["deck"], "main_video": {"path": rel(video), "sha256": sha(video)}},
        "lag": lag,
        "shot2": {"dir": rel(s2dir), "provider": shot2.get("provider"), "transcript": shot2.get("transcript"),
                  "ticket": shot2.get("ticket"), "row": shot2.get("row"), "asr": shot2.get("asr"),
                  "clip": {"path": rel(clip), "sha256": sha(clip), "seconds": shot2["clip"]["seconds"]},
                  "pre_hold": s2p["pre_hold"], "post_hold": s2p["post_hold"], "worker_voice_global": worker},
        "narration": {"file": rel(narr_path), "sha256": sha(narr_path), "tts_dir": rel(tts_dir), "tts": tts_prov,
                      "placements": placements},
        "segments": {s: {k: v for k, v in lay["segments"][s].items() if k != "placements"} for s in SEG_ORDER},
        "audio": audio, "numbers": nums, "cuts": cuts, "end_card": END_LINES, "check": chk,
    }
    (out / "video.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"mp4": str(mp4), "seconds": total, "passed": passed, "mock": mock,
                      "loudness": audio["final_measured"], "holds": summary["holds"]}, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
