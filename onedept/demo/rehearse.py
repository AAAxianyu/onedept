"""E6 演示排练：无头浏览器按自动脚本连续跑时间机器单页，断网（只放行本机）回放。

    python -m onedept.demo.rehearse --deck dev-mock --runs 20 --out runs/e6-dev-mock-YYYYMMDD [--speed 1]
        [--frames-runs 5] [--video-run 0] [--decks-dir 目录] [--pitch] [--viewport 1280x720]

- 自己起一个应用进程（自动找空闲端口），结束时只终止这个 PID；数据目录用临时目录。
- 浏览器上下文拦截所有非 127.0.0.1 / localhost 的请求并计数：页面在「断网」下跑完才算回放可用。
- 每次运行用新的浏览器上下文，走 `?auto=1` 自动脚本（与讲者点按钮同一条代码路径），无人工干预。
- 卡与整改轮换：每张有根因的卡各跑「对的」「错的」，空白卡跑一次，按此顺序循环。
- 通过条件（每次）：`__tm.done` 为真、页面无报错（pageerror / console.error / 本机请求失败 / 页面自记错误）、
  用时 ≤ 180 秒、最终阶段为月度小结。E6 门槛：20 次中 ≥ 19 次通过；断网回放 100%（全部运行都在拦截外网下进行）。
- 开场 4 秒画面在动：开场 0.5 / 1.5 / 2.5 / 3.5 秒截图，逐对比较字节，并记录 document.getAnimations() 数。
- 前 `--frames-runs` 次在每次阶段变化与定格出现时截图，再用 ffmpeg 拼缩略图总览（供按缩略图与抽帧验收）。
- D-012 附件（前 `--frames-runs` 次）：开场前 4 秒每 0.25 秒一帧（`frames/<run>/intro/`，另拼 4×4 总览）；
  每个定格单独截图（`freezes/<run>-<序号>-<种类>.png`）并缩成 288×162 缩略图（`thumbs/`，另拼总览 `thumbs-sheet.png`）。
- `--pitch` 走路演模式（`&pitch=1`，默认视口改为 1280×720）；每个定格和第一晚侦探卡出现后量字号
  （定格主句、正文、翻牌 ✓ ✗ 与天数；线索板、侦探卡里可见文字的最小字号），记入 e6.json 并按 D-012 门槛判定。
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
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from .. import config

LOCAL_HOSTS = {"127.0.0.1", "localhost"}
MAX_SECONDS = 180.0
POLL = 0.2
THUMB = (288, 162)
# 路演模式字号门槛（D-012，1280×720）：定格主句 ≥ 32、正文 ≥ 20，线索板与侦探卡 ≥ 16
PITCH_MIN = {"freeze_what": 32, "freeze_sub": 20, "board": 16, "detective": 16}

MEASURE_JS = """() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const own = e => [...e.childNodes].some(n => n.nodeType === 3 && n.textContent.trim());
  const px = e => parseFloat(getComputedStyle(e).fontSize);
  const minIn = sel => { let m = null, who = null; document.querySelectorAll(sel).forEach(e => {
    if (!own(e) || !vis(e)) return; const f = px(e); if (m == null || f < m) { m = f; who = (e.className && e.className.baseVal != null ? e.tagName : e.className || e.tagName) + ':' + e.textContent.trim().slice(0, 12); } });
    return m == null ? null : {px: m, el: who}; };
  const one = sel => { const e = document.querySelector(sel); return e && vis(e) ? px(e) : null; };
  const s = window.__tm || {};
  return {kind: s.freezeKind || null, phase: s.phase, vw: innerWidth, vh: innerHeight,
    freeze_what: one('#freeze.on #fz .what'), freeze_sub: one('#freeze.on #fz .sub'), freeze_when: one('#freeze.on #fz .when'),
    reveal_mark: one('#freeze.on .rvRow .mk'), reveal_day_num: one('#freeze.on .rvRow .day b'), reveal_day: one('#freeze.on .rvRow .day'),
    reveal_fa_num: one('#freeze.on .rvRow .fa b'),
    pw_title: one('#freeze.on .pw .pwt'), pw_note: one('#freeze.on .pw .pwn'), pw_num: one('#freeze.on .pw .pwr b'),
    pw_separate: (() => { const p = document.querySelector('#freeze.on .pw'), q = document.querySelector('#freeze.on .prod');
      if (!p || !q) return null; const a = getComputedStyle(p), b = getComputedStyle(q.parentElement.parentElement);
      return a.backgroundColor !== b.backgroundColor && a.borderLeftStyle !== 'none'; })(),
    board_min: minIn('#board *'), detective_min: minIn('#det *')};
}"""


def schedule(cards: list[dict]) -> list[tuple[str, str | None]]:
    """按发牌顺序：有根因的卡先「对的」，空白卡一次；再按同顺序跑「错的」。"""
    first = [(c["card_id"], None if c["blank"] else "correct") for c in cards]
    second = [(c["card_id"], "wrong") for c in cards if not c["blank"]]
    return first + second


def start_server(data_dir: Path, decks_dir: Path | None) -> tuple[subprocess.Popen, int]:
    env = dict(os.environ, OPC_DATA_DIR=str(data_dir), PYTHONUNBUFFERED="1")
    if decks_dir:
        env["OPC_DECKS_DIR"] = str(decks_dir)
    p = subprocess.Popen([sys.executable, "-m", "onedept.web"], cwd=str(config.DEV_DIR), env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    t0 = time.time()
    while time.time() - t0 < 30:
        line = p.stdout.readline()
        if not line:
            if p.poll() is not None:
                raise RuntimeError("应用进程提前退出")
            continue
        if "实际端口" in line:
            port = int(line.split("实际端口")[1].split("；")[0].strip())
            return p, port
    p.terminate()
    raise RuntimeError("应用 30 秒内没有报告端口")


def wait_http(port: int, timeout: float = 20) -> None:
    import urllib.request
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/tm", timeout=2).read()
            return
        except Exception:
            time.sleep(0.3)
    raise RuntimeError("应用未就绪")


def run_once(browser, base: str, deck: str, card: str, fix: str | None, speed: float, *, frames_dir: Path | None,
             video_dir: Path | None, viewport=(1920, 1080), pitch: bool = False, freeze_dir: Path | None = None,
             run_tag: str = "") -> dict:
    ctx_kw = {"viewport": {"width": viewport[0], "height": viewport[1]}, "device_scale_factor": 1}
    if video_dir:
        ctx_kw["record_video_dir"] = str(video_dir)
        ctx_kw["record_video_size"] = {"width": min(1280, viewport[0]), "height": min(720, viewport[1])}
    ctx = browser.new_context(**ctx_kw)
    blocked: list[str] = []
    local_fail: list[str] = []

    def route(r):
        u = urlparse(r.request.url)
        if u.scheme in ("data", "blob") or (u.hostname or "") in LOCAL_HOSTS:
            return r.continue_()
        blocked.append(r.request.url)
        return r.abort("internetdisconnected")

    ctx.route("**/*", route)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None)
    page.on("requestfailed", lambda rq: local_fail.append(f"{rq.url} {rq.failure}")
            if (urlparse(rq.url).hostname or "") in LOCAL_HOSTS else None)
    q = f"deck={deck}&auto=1&card={card}&speed={speed:g}" + (f"&fix={fix}" if fix else "") + ("&pitch=1" if pitch else "")
    url = f"{base}/tm?{q}"
    timeline: list[dict] = []
    shots: list[str] = []
    motion = {"hashes": [], "animations": []}
    t0 = time.time()
    page.goto(url, wait_until="domcontentloaded")
    last = None
    # 开场：普通运行 0.5/1.5/2.5/3.5 秒 4 帧；带截图的运行前 4 秒每 0.25 秒一帧（D-012）
    marks = [round(0.25 * k, 2) for k in range(1, 17)] if frames_dir else [0.5, 1.5, 2.5, 3.5]
    intro_dir = frames_dir / "intro" if frames_dir else None
    if intro_dir:
        intro_dir.mkdir(parents=True, exist_ok=True)
    n_shot = 0
    n_freeze = 0
    done = False
    state: dict = {}
    fonts: list[dict] = []
    det_measured = False
    freeze_shots: list[str] = []
    while True:
        el = time.time() - t0
        if marks and el >= marks[0]:
            mk = marks.pop(0)
            png = page.screenshot()
            motion["hashes"].append(hashlib.sha256(png).hexdigest()[:12])
            motion["animations"].append(page.evaluate("document.getAnimations().length"))
            if intro_dir:
                p = intro_dir / f"intro-{mk:04.2f}s.png"
                p.write_bytes(png)
                shots.append(f"intro/{p.name}")
            while marks and time.time() - t0 >= marks[0] + 0.2:   # 截图慢于节拍时跳过过期的节拍，不补拍
                marks.pop(0)
            continue
        state = page.evaluate("""() => { const s = window.__tm; if (!s) return {phase: 'none'};
            return {phase: s.phase, frozen: s.frozen, kind: s.freezeKind, T: s.T, done: !!s.done, errors: s.errors || [],
                    nightShown: s.nightShown}; }""")
        if pitch and not det_measured and state["phase"] == "play1" and (state.get("nightShown") or -1) >= 1 \
                and not state.get("frozen"):
            fonts.append({"at": "play1", "t": round(el, 2), **page.evaluate(MEASURE_JS)})
            det_measured = True
        key = (state["phase"], state.get("frozen"), state.get("kind"))
        if key != last:
            timeline.append({"t": round(el, 2), "phase": state["phase"], "frozen": state.get("frozen"),
                             "kind": state.get("kind"), "T": round(state.get("T") or 0, 2)})
            last = key
            if state.get("frozen"):
                time.sleep(0.9)                                  # 等定格的淡入与缩放落定
                n_freeze += 1
                kind = state.get("kind") or "freeze"
                if pitch or freeze_dir:
                    fonts.append({"at": f"freeze:{kind}", "t": round(el, 2), **page.evaluate(MEASURE_JS)})
                if freeze_dir:
                    p = freeze_dir / f"{run_tag}-{n_freeze:02d}-{kind}.png"
                    page.screenshot(path=str(p))
                    freeze_shots.append(p.name)
            if frames_dir and state["phase"] not in ("none", "loading", "intro"):
                if not state.get("frozen"):
                    time.sleep(0.5)                              # 等过渡动画落定再截
                n_shot += 1
                tag = state["phase"] + (f"-freeze-{state.get('kind')}" if state.get("frozen") else "")
                p = frames_dir / f"{n_shot:02d}-{tag}-{el:05.1f}s.png"
                page.screenshot(path=str(p))
                shots.append(p.name)
        if state.get("done"):
            done = True
            break
        if el > MAX_SECONDS + 60:
            break
        time.sleep(POLL)
    dur = time.time() - t0
    if frames_dir and done:
        n_shot += 1
        p = frames_dir / f"{n_shot:02d}-summary-final.png"
        page.screenshot(path=str(p))
        shots.append(p.name)
    page_errors = list(state.get("errors") or [])
    try:
        freeze_log = page.evaluate("(window.__tm && window.__tm.freezeLog) || []")
    except Exception:
        freeze_log = []
    video = None
    if video_dir:
        vp = page.video.path() if page.video else None
        ctx.close()
        video = str(vp) if vp else None
    else:
        ctx.close()
    distinct = len(set(motion["hashes"]))
    ok = (done and not errors and not page_errors and not local_fail and dur <= MAX_SECONDS
          and state.get("phase") == "summary")
    return {"card": card, "fix": fix, "url": q, "ok": ok, "done": done, "seconds": round(dur, 1),
            "final_phase": state.get("phase"), "errors": errors[:10], "page_errors": page_errors[:10],
            "local_request_failures": local_fail[:10], "blocked_external": len(blocked),
            "blocked_external_sample": blocked[:5], "timeline": timeline,
            "intro_motion": {"distinct_frames_of_4": len(set(motion["hashes"][1::4] if len(motion["hashes"]) > 4
                                                             else motion["hashes"])),
                             "distinct_frames": distinct, "frames": len(motion["hashes"]),
                             "animations": motion["animations"]},
            "freeze_log": freeze_log, "freeze_shots": freeze_shots, "fonts": fonts,
            "frames": shots, "video": video}


def contact_sheet(frames_dir: Path, out: Path, cols: int = 4) -> bool:
    ff = shutil.which("ffmpeg")
    pngs = sorted(frames_dir.glob("*.png"))
    if not ff or not pngs:
        return False
    rows = (len(pngs) + cols - 1) // cols
    lst = frames_dir / "_list.txt"
    lst.write_text("".join(f"file '{p.name}'\n" for p in pngs))
    r = subprocess.run([ff, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst.name,
                        "-vf", f"scale=480:-1,tile={cols}x{rows}:padding=6:color=0x0b1020", "-frames:v", "1",
                        str(out.resolve())], cwd=str(frames_dir))
    lst.unlink(missing_ok=True)
    return r.returncode == 0


def thumbs(freeze_dir: Path, out_dir: Path, sheet: Path, cols: int = 4) -> list[str]:
    """每个定格截图缩成 288×162，再拼一张总览（按缩略图验收 ✓ ✗ 与天数是否读得出）。"""
    ff = shutil.which("ffmpeg")
    pngs = sorted(freeze_dir.glob("*.png"))
    if not ff or not pngs:
        return []
    out_dir.mkdir(parents=True, exist_ok=True)
    made = []
    for p in pngs:
        t = out_dir / p.name
        r = subprocess.run([ff, "-y", "-loglevel", "error", "-i", str(p), "-vf",
                            f"scale={THUMB[0]}:{THUMB[1]}:flags=area", str(t)])
        if r.returncode == 0:
            made.append(t.name)
    if made:
        rows = (len(made) + cols - 1) // cols
        lst = out_dir / "_list.txt"
        lst.write_text("".join(f"file '{n}'\n" for n in made))
        subprocess.run([ff, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst.name,
                        "-vf", f"tile={cols}x{rows}:padding=4:color=0x30384a", "-frames:v", "1", str(sheet.resolve())],
                       cwd=str(out_dir))
        lst.unlink(missing_ok=True)
    return made


def font_check(rows: list[dict]) -> dict:
    """路演模式字号（D-012 门槛）：所有定格的主句、正文，第一晚之后线索板与侦探卡里可见文字的最小字号。"""
    worst = {"freeze_what": None, "freeze_sub": None, "board": None, "detective": None}
    where = {}
    rev = {"mark": None, "day_num": None}

    def low(k, v, w):
        if v is not None and (worst[k] is None or v < worst[k]):
            worst[k] = v
            where[k] = w
    for r in rows:
        for f in r.get("fonts", []):
            tag = f"run{r['run']:02d} {f['at']}"
            if f["at"].startswith("freeze"):
                low("freeze_what", f.get("freeze_what"), tag)
                low("freeze_sub", f.get("freeze_sub"), tag)
                if f.get("reveal_mark"):
                    rev["mark"] = min(rev["mark"] or 1e9, f["reveal_mark"])
                    rev["day_num"] = min(rev["day_num"] or 1e9, f.get("reveal_day_num") or 1e9)
            else:
                low("board", (f.get("board_min") or {}).get("px"), f"{tag} {(f.get('board_min') or {}).get('el')}")
                low("detective", (f.get("detective_min") or {}).get("px"),
                    f"{tag} {(f.get('detective_min') or {}).get('el')}")
    ok = {k: (worst[k] is not None and worst[k] >= PITCH_MIN[k]) for k in PITCH_MIN}
    vw = next((f["vw"] for r in rows for f in r.get("fonts", [])), None)
    sc = THUMB[0] / vw if vw else None
    return {"thresholds_px": PITCH_MIN, "min_px": worst, "where": where, "pass": ok, "all_pass": all(ok.values()),
            "reveal_px": rev, "thumb_scale": round(sc, 4) if sc else None,
            "reveal_in_thumb_px": {k: round(v * sc, 1) for k, v in rev.items() if v and sc}}


def pw_check(rows: list[dict]) -> dict:
    """D-013：每个效果定格（effect / effect_end）右栏都有「平行世界」，与系统结论区底色不同、有分隔线；路演字号 ≥ 20。"""
    eff = [f for r in rows for f in r.get("fonts", []) if f["at"] in ("freeze:effect", "freeze:effect_end")]
    with_pw = [f for f in eff if f.get("pw_note") is not None]
    sep = [f for f in with_pw if f.get("pw_separate")]
    mins = {k: min((f[k] for f in with_pw if f.get(k) is not None), default=None) for k in ("pw_title", "pw_note", "pw_num")}
    return {"effect_freezes": len(eff), "with_parallel_world": len(with_pw), "visually_separate": len(sep),
            "min_px": mins, "pass": bool(eff) and len(with_pw) == len(eff) == len(sep)
            and all(v is not None and v >= 20 for v in mins.values())}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="E6 演示排练（无头、断网回放）")
    ap.add_argument("--deck", default="dev-mock")
    ap.add_argument("--decks-dir", default=None, help="卡组目录（缺省 dev/decks 或 OPC_DECKS_DIR）")
    ap.add_argument("--runs", type=int, default=20)
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--out", required=True)
    ap.add_argument("--frames-runs", type=int, default=0, help="前 N 次运行保存阶段截图与缩略图总览")
    ap.add_argument("--video-run", type=int, default=-1, help="第 k 次运行录屏（1280×720 webm）；-1 不录")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--pitch", action="store_true", help="路演模式（&pitch=1），默认视口 1280×720")
    ap.add_argument("--viewport", default=None, help="宽x高，缺省 1920x1080（--pitch 时 1280x720）")
    a = ap.parse_args(argv)
    vp = tuple(int(x) for x in (a.viewport or ("1280x720" if a.pitch else "1920x1080")).lower().split("x"))

    from playwright.sync_api import sync_playwright

    decks_dir = Path(a.decks_dir).resolve() if a.decks_dir else Path(config.env("OPC_DECKS_DIR") or (config.DEV_DIR / "decks"))
    deck = json.loads((decks_dir / a.deck / "deck.json").read_text(encoding="utf-8"))
    plan = schedule(deck["cards"])
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="opc66-e6-"))
    proc, port = start_server(tmp / "data", decks_dir if a.decks_dir else None)
    rows = []
    try:
        wait_http(port)
        base = f"http://127.0.0.1:{port}"
        print(f"[e6] 应用 PID {proc.pid} 端口 {port}；卡组 {a.deck}（provider={deck['provider']}）；{a.runs} 次，速度 {a.speed:g}×；"
              f"视口 {vp[0]}×{vp[1]}{'；路演模式' if a.pitch else ''}", flush=True)
        with sync_playwright() as pw:
            br = pw.chromium.launch(headless=not a.headed)
            for i in range(a.runs):
                card, fix = plan[i % len(plan)]
                fdir = out / "frames" / f"run{i + 1:02d}-{card}-{fix or 'blank'}" if i < a.frames_runs else None
                if fdir:
                    fdir.mkdir(parents=True, exist_ok=True)
                vdir = out / "video" if i == a.video_run else None
                zdir = out / "freezes" if i < a.frames_runs else None
                if zdir:
                    zdir.mkdir(parents=True, exist_ok=True)
                r = run_once(br, base, a.deck, card, fix, a.speed, frames_dir=fdir, video_dir=vdir, viewport=vp,
                             pitch=a.pitch, freeze_dir=zdir, run_tag=f"run{i + 1:02d}-{card}-{fix or 'blank'}")
                r["run"] = i + 1
                if fdir:
                    r["contact_sheet"] = str((out / f"sheet-run{i + 1:02d}.png").relative_to(out)) \
                        if contact_sheet(fdir, out / f"sheet-run{i + 1:02d}.png") else None
                    r["intro_sheet"] = str((out / f"intro-run{i + 1:02d}.png").relative_to(out)) \
                        if contact_sheet(fdir / "intro", out / f"intro-run{i + 1:02d}.png") else None
                rows.append(r)
                kinds = ",".join(f"{x['kind']}{'' if x.get('ms') is None else '/' + str(round(x['ms'] / 1000, 1)) + 's'}"
                                 for x in r["freeze_log"])
                print(f"[e6] {i + 1:02d} {card} {fix or 'blank':7s} {'OK ' if r['ok'] else 'FAIL'} {r['seconds']:6.1f}s "
                      f"外网拦截 {r['blocked_external']} 开场不同帧 {r['intro_motion']['distinct_frames_of_4']}/4 "
                      f"定格 {kinds} "
                      f"{'; '.join((r['errors'] + r['page_errors'] + r['local_request_failures'])[:2])}", flush=True)
            br.close()
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)
    made = thumbs(out / "freezes", out / "thumbs", out / "thumbs-sheet.png") if (out / "freezes").exists() else []
    n_ok = sum(r["ok"] for r in rows)
    rev = [x for r in rows for x in r["freeze_log"] if x["kind"] == "reveal"]
    secs = sorted(r["seconds"] for r in rows)
    summ = {
        "schema": "e6/1", "created": datetime.now().isoformat(timespec="seconds"), "deck": a.deck,
        "deck_provider": deck["provider"], "deck_created": deck.get("created"), "speed": a.speed, "runs": len(rows),
        "passed": n_ok, "threshold": "≥ 19/20 无人工干预跑完；断网回放 100%",
        "e6_pass": len(rows) >= 20 and n_ok >= 19 and all(r["done"] for r in rows if r["ok"]),
        "offline_replay_all_runs": all(r["ok"] for r in rows),
        "network": "浏览器上下文拦截一切非本机请求（等同断网，只保留本机应用）",
        "external_request_attempts": sum(r["blocked_external"] for r in rows),
        "seconds": {"min": secs[0] if secs else None, "median": secs[len(secs) // 2] if secs else None,
                    "max": secs[-1] if secs else None, "limit": MAX_SECONDS},
        "intro_motion_all": all(r["intro_motion"]["distinct_frames_of_4"] >= 3 for r in rows),
        "viewport": list(vp), "pitch": a.pitch,
        "reveal_freeze": {"runs_with_reveal": sum(any(x["kind"] == "reveal" for x in r["freeze_log"]) for r in rows),
                          "min_seconds": round(min(x.get("ms", 0) for x in rev) / 1000, 2) if rev else None,
                          "required_min_seconds": 3.0},
        "freeze_thumbs": {"size": list(THUMB), "count": len(made), "sheet": "thumbs-sheet.png" if made else None},
        "fonts": font_check(rows) if a.pitch else None,
        "parallel_world": pw_check(rows) if a.pitch else None,
        "note": {"gateway": "", "offline": "统计模式卡组：合成场景、未接平台模型；结果可进备用材料"}.get(
            deck["provider"], "mock 卡组只验证流程可靠性，画面里的数字不作材料"),
        "rows": rows,
    }
    (out / "e6.json").write_text(json.dumps(summ, ensure_ascii=False, indent=1), encoding="utf-8")
    if summ["fonts"]:
        print(f"[e6] 路演字号最小值 {summ['fonts']['min_px']} 门槛 {PITCH_MIN} → {summ['fonts']['pass']}；"
              f"翻牌 ✓✗ / 天数 在 288×162 缩略图里约 {summ['fonts']['reveal_in_thumb_px']} px", flush=True)
    print(f"[e6] 翻牌定格 {summ['reveal_freeze']}", flush=True)
    if summ.get("parallel_world"):
        print(f"[e6] 效果定格的平行世界栏 {summ['parallel_world']}", flush=True)
    print(f"[e6] 通过 {n_ok}/{len(rows)}；E6 判定 {'达标' if summ['e6_pass'] else '未达标'}；"
          f"断网回放全部可用 {summ['offline_replay_all_runs']}；外网请求尝试 {summ['external_request_attempts']} 次；"
          f"用时 {summ['seconds']}", flush=True)
    return 0 if summ["e6_pass"] or len(rows) < 20 else 1


if __name__ == "__main__":
    sys.exit(main())
