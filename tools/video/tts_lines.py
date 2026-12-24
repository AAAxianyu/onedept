"""台词批量语音合成（D-028）：经 OpenCSG AI Gateway 的 WebSocket 实时接口调平台语音合成模型，逐条出 wav。

用法（在 dev/ 下；要 Key，由思考对话运行）：
  OPC_ENV_FILE=.env.local .venv/bin/python tools/video/tts_lines.py \\
      --lines runs/video-formal-ui-20261224/narration.json --out runs/video-tts-<日期> [--max-cost 0.3] [--only n01,n02] [--force]

- 台词清单 JSON：`{"defaults": {"voice": "Ethan"}, "lines": [{"id", "text", "voice"?, "instructions"?}, ...]}`，
  也可以直接是 lines 列表。其他字段（镜号、数字出处等）本脚本不看。
- 协议同百炼实时语音合成：`wss://<OPC_GATEWAY_BASE_URL 换成 wss>/realtime?model=qwen3-tts-flash-realtime`，
  发 session.update → input_text_buffer.append → session.finish；收 response.audio.delta（24 kHz 16 位单声道 PCM），
  response.done 里有 usage，收到 session.finished 结束。
- Key 按 onedept 的配置读：进程环境优先，其次 OPC_ENV_FILE 指向的文件（OPC_GATEWAY_API_KEY、OPC_GATEWAY_BASE_URL）。
  Key 只放在请求头里；屏幕输出与清单都不含 Key（错误信息里出现也替换成 [KEY]）。
- 花费：按输出 token × 110 元/百万估（--price 可改）。usage 里没有输出 token 时按音频时长 × 12.5 token/秒估，
  清单里写明依据。--max-cost 是本次运行的上限（元）：每条开始前按字数保守预估，加上已花超过上限就停，后面的不合成。
- 已有 wav 的台词默认跳过（不重复花钱），--force 重做；--only 只做指定 id。
- 输出：每条 `<id>.wav`，以及 `tts-manifest.json`（每条的音色、文本、时长、sha256、usage、花费、事件类型序列）。
  有一条失败或因上限停下，退出码为 1。
- 依赖 websockets（requirements-materials.txt，阿里云源安装）。--pylib 可额外指一个装了 websockets 的目录。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import sys
import time
import uuid
import wave
from pathlib import Path

DEV = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(DEV))

from onedept import config  # noqa: E402

MODEL = "qwen3-tts-flash-realtime"
PRICE_PER_M = 110.0              # 元 / 百万输出 token（平台模型列表）
TOKENS_PER_SECOND = 12.5          # 没有 usage 时的估算：Qwen3-TTS 音频 token 12.5 个/秒
SAMPLE_RATE = 24000
PRECHECK_CHARS_PER_SECOND = 4.0   # 开始前的保守预估（实际约 5 字/秒，估慢一点等于估贵一点）
RECV_TIMEOUT = 40.0
USAGE_KEYS = ("input_tokens", "output_tokens", "total_tokens", "characters", "audio_tokens", "text_tokens")


def ws_url(base_url: str, model: str = MODEL) -> str:
    b = base_url.rstrip("/")
    if b.startswith("https://"):
        b = "wss://" + b[len("https://"):]
    elif b.startswith("http://"):
        b = "ws://" + b[len("http://"):]
    return f"{b}/realtime?model={model}"


def load_lines(path: Path) -> list[dict]:
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    defaults = {}
    if isinstance(d, dict):
        defaults = d.get("defaults") or {}
        d = d.get("lines")
    if not isinstance(d, list) or not d:
        raise SystemExit(f"[tts] {path} 里没有台词（lines 列表）")
    out, seen = [], set()
    for i, x in enumerate(d):
        lid, text = str(x.get("id") or "").strip(), str(x.get("text") or "").strip()
        voice = x.get("voice") or defaults.get("voice")
        if not lid or not text or not voice:
            raise SystemExit(f"[tts] 第 {i + 1} 条缺 id、text 或音色")
        if not all(c.isalnum() or c in "-_" for c in lid):
            raise SystemExit(f"[tts] id 只能用字母、数字、- 和 _：{lid!r}")
        if lid in seen:
            raise SystemExit(f"[tts] id 重复：{lid}")
        seen.add(lid)
        out.append({"id": lid, "text": text, "voice": voice,
                    "instructions": x.get("instructions") or defaults.get("instructions")})
    return out


def spoken_chars(text: str) -> int:
    """估时长用的字数：汉字、字母、数字各算一个，标点和空格不算。"""
    return sum(1 for c in text if c.isalnum())


def precheck_cost(text: str, price: float = PRICE_PER_M) -> float:
    secs = spoken_chars(text) / PRECHECK_CHARS_PER_SECOND + 1.0
    return secs * TOKENS_PER_SECOND * price / 1e6


def _clean_usage(u) -> dict:
    """usage 只留数字字段（含 *_details 里的数字），不留别的。"""
    out = {}
    if not isinstance(u, dict):
        return out
    for k, v in u.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = v
        elif isinstance(v, dict) and k.endswith("details"):
            sub = {kk: vv for kk, vv in v.items() if isinstance(vv, (int, float)) and not isinstance(vv, bool)}
            if sub:
                out[k] = sub
    return out


def output_tokens(usage: dict) -> int | None:
    if isinstance(usage.get("output_tokens"), (int, float)):
        return int(usage["output_tokens"])
    det = usage.get("output_tokens_details") or usage.get("output_token_details") or {}
    if isinstance(det.get("audio_tokens"), (int, float)):
        return int(det["audio_tokens"]) + int(det.get("text_tokens") or 0)
    if isinstance(usage.get("audio_tokens"), (int, float)):
        return int(usage["audio_tokens"])
    return None


def silence_edges(pcm: bytes, rate: int = SAMPLE_RATE, thresh: int = 500, win_s: float = 0.02) -> tuple[float, float]:
    """开头、结尾的静音秒数（20 毫秒窗口内峰值低于阈值算静音）。"""
    import array
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    n = max(1, int(rate * win_s))
    wins = [max((abs(x) for x in a[i:i + n]), default=0) for i in range(0, len(a), n)]
    loud = [i for i, p in enumerate(wins) if p >= thresh]
    if not loud:
        return round(len(a) / rate, 3), 0.0
    return round(loud[0] * n / rate, 3), round(max(0, len(a) - (loud[-1] + 1) * n) / rate, 3)


def _redact(s: str, key: str) -> str:
    s = str(s)
    return s.replace(key, "[KEY]") if key else s


async def synth_one(url: str, key: str, line: dict, timeout: float = RECV_TIMEOUT) -> dict:
    """合成一条，返回 {pcm, usage, events, error, ids}。不抛出（错误放在 error 里）。"""
    try:
        from websockets.asyncio.client import connect
        from websockets.exceptions import ConnectionClosed
    except ImportError:          # pragma: no cover
        raise SystemExit("[tts] 缺 websockets：pip install -i https://mirrors.aliyun.com/pypi/simple/ "
                         "-r requirements-materials.txt，或用 --pylib 指向装了它的目录")

    def eid() -> str:
        return "e" + uuid.uuid4().hex[:12]
    pcm, usage, events, error, ids = bytearray(), None, [], None, {}
    sess = {"mode": "server_commit", "voice": line["voice"], "response_format": "pcm", "sample_rate": SAMPLE_RATE,
            "language_type": "Chinese"}
    if line.get("instructions"):
        sess["instructions"] = line["instructions"]
    try:
        async with connect(url, additional_headers={"Authorization": f"Bearer {key}"}, open_timeout=20,
                           max_size=None) as ws:
            try:
                await ws.send(json.dumps({"event_id": eid(), "type": "session.update", "session": sess},
                                         ensure_ascii=False))
                await ws.send(json.dumps({"event_id": eid(), "type": "input_text_buffer.append", "text": line["text"]},
                                         ensure_ascii=False))
                await ws.send(json.dumps({"event_id": eid(), "type": "session.finish"}))
            except ConnectionClosed:
                # 服务端发完 error 就关连接（如 Key 不对）时，发送会先失败；已收到的消息仍在缓冲里，照常读出来取错误原因
                events.append("send:closed")
            while True:
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout)
                except asyncio.TimeoutError:
                    error = error or f"等了 {timeout:.0f} 秒没有消息"
                    events.append("END:timeout")
                    break
                except ConnectionClosed as e:
                    events.append(f"END:closed:{e.rcvd.code if e.rcvd else 'none'}")
                    break
                try:
                    ev = json.loads(msg)
                except (TypeError, ValueError):
                    events.append("non-json")
                    continue
                t = ev.get("type")
                if not events or events[-1] != t:
                    events.append(t)
                if t == "response.audio.delta":
                    pcm += base64.b64decode(ev.get("delta") or "")
                elif t == "response.done":
                    resp = ev.get("response") or {}
                    usage = resp.get("usage") if isinstance(resp, dict) else None
                    if resp.get("id"):
                        ids["response_id"] = str(resp["id"])[:80]
                elif t in ("session.created", "session.updated"):
                    sid = (ev.get("session") or {}).get("id")
                    if sid:
                        ids["session_id"] = str(sid)[:80]
                elif t == "error":
                    err = ev.get("error") or {}
                    error = f"{err.get('code') or err.get('type') or 'error'}: {err.get('message') or ''}"[:300]
                if t == "session.finished":
                    break
    except Exception as e:                       # 连接失败、握手被拒等
        error = error or f"{type(e).__name__}: {e}"[:300]
    return {"pcm": bytes(pcm), "usage": usage, "events": events, "error": _redact(error, key) if error else None,
            "ids": ids}


def write_wav(path: Path, pcm: bytes, rate: int = SAMPLE_RATE) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)


def wav_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as r:
        return r.getnframes() / float(r.getframerate())


def run(lines: list[dict], out: Path, *, key: str, base_url: str, max_cost: float, price: float = PRICE_PER_M,
        force: bool = False, retries: int = 1, timeout: float = RECV_TIMEOUT, log=print) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    url = ws_url(base_url)
    man_path = out / "tts-manifest.json"
    old = {}
    if man_path.exists():
        try:
            old = {x["id"]: x for x in json.loads(man_path.read_text(encoding="utf-8")).get("lines", [])}
        except (ValueError, KeyError, TypeError):
            old = {}
    spent, rows, stopped = 0.0, [], None
    for ln in lines:
        wav = out / f"{ln['id']}.wav"
        prev = old.get(ln["id"])
        if wav.exists() and not force and prev and prev.get("ok") and prev.get("text") == ln["text"] \
                and prev.get("voice") == ln["voice"] and prev.get("instructions") == ln.get("instructions"):
            rows.append({**prev, "skipped_existing": True})
            log(f"[tts] {ln['id']} 已有，跳过（--force 重做）")
            continue
        if stopped:
            rows.append({**ln, "ok": False, "error": f"未合成：{stopped}"})
            continue
        est = precheck_cost(ln["text"], price)
        if spent + est > max_cost:
            stopped = f"花费上限 {max_cost} 元：已花约 {spent:.4f} 元，这条预估 {est:.4f} 元"
            log(f"[tts] 停下：{stopped}")
            rows.append({**ln, "ok": False, "error": f"未合成：{stopped}"})
            continue
        attempts, res, t0 = 0, None, time.time()
        toks, cost, bases = 0, 0.0, []           # 本条所有尝试累计（失败的尝试也可能已计费）
        while attempts <= retries:
            attempts += 1
            res = asyncio.run(synth_one(url, key, ln, timeout))
            usage = _clean_usage(res["usage"])
            secs = len(res["pcm"]) / 2 / SAMPLE_RATE
            t_ = output_tokens(usage)
            bases.append("usage.output_tokens" if t_ is not None else "estimate_audio_seconds_x_12.5")
            if t_ is None:
                t_ = round(secs * TOKENS_PER_SECOND)
            toks += t_
            cost = round(cost + t_ * price / 1e6, 6)
            spent += t_ * price / 1e6
            if res["pcm"] and not res["error"]:
                break
            log(f"[tts] {ln['id']} 第 {attempts} 次失败：{res['error'] or '没有音频'}；事件 {res['events']}")
            if spent > max_cost:
                break
        row = {**ln, "model": MODEL, "attempts": attempts, "events": res["events"], **res["ids"],
               "usage": usage, "output_tokens": toks, "cost_cny": cost,
               "cost_basis": bases[0] if len(set(bases)) == 1 else "+".join(bases),
               "elapsed_s": round(time.time() - t0, 2)}
        if res["pcm"] and not res["error"]:
            write_wav(wav, res["pcm"])
            lead, tail = silence_edges(res["pcm"])
            row.update(ok=True, wav=wav.name, seconds=round(secs, 3), sha256=hashlib.sha256(wav.read_bytes()).hexdigest(),
                       lead_silence_s=lead, tail_silence_s=tail,
                       chars=spoken_chars(ln["text"]), chars_per_second=round(spoken_chars(ln["text"]) / max(secs - lead - tail, 0.1), 2))
            log(f"[tts] {ln['id']} {ln['voice']} {secs:.2f} 秒 · 输出 token {toks} · 约 {cost:.4f} 元")
        else:
            row.update(ok=False, error=res["error"] or "没有音频")
        rows.append(row)
        if spent > max_cost and not stopped:
            stopped = f"花费上限 {max_cost} 元：已花约 {spent:.4f} 元"
            log(f"[tts] 停下：{stopped}")
    done = [r for r in rows if r.get("ok")]
    man = {"note": "平台语音合成（D-028）；合成的声音，用在视频里须标明「AI 合成」",
           "model": MODEL, "endpoint": url.split("?")[0].split("://", 1)[-1].split("/", 1)[0] + "/…/realtime",
           "price_cny_per_million_output_tokens": price, "max_cost_cny": max_cost,
           "this_run_cost_cny": round(spent, 6),
           "total": {"lines": len(rows), "ok": len(done), "seconds": round(sum(r.get("seconds") or 0 for r in done), 2),
                     "output_tokens": sum(int(r.get("output_tokens") or 0) for r in rows),     # 含失败的尝试
                     "cost_cny": round(sum(float(r.get("cost_cny") or 0) for r in rows), 6)},
           "stopped": stopped, "lines": rows}
    text = json.dumps(man, ensure_ascii=False, indent=1)
    if key and key in text:                     # 双保险：清单里不能有 Key
        raise RuntimeError("清单里出现了 Key，未写出")
    man_path.write_text(text, encoding="utf-8")
    return man


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--lines", required=True, help="台词清单 JSON")
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-cost", type=float, default=0.3, help="本次运行花费上限（元），默认 0.3")
    ap.add_argument("--price", type=float, default=PRICE_PER_M, help="元 / 百万输出 token，默认 110")
    ap.add_argument("--only", default=None, help="只合成这些 id（逗号分隔）")
    ap.add_argument("--force", action="store_true", help="已有 wav 也重做")
    ap.add_argument("--retries", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=RECV_TIMEOUT)
    ap.add_argument("--pylib", default=None, help="额外的 Python 库目录（装了 websockets）")
    a = ap.parse_args(argv)
    if a.pylib:
        sys.path.insert(0, str(Path(a.pylib).resolve()))
    lines = load_lines(Path(a.lines))
    if a.only:
        want = {x.strip() for x in a.only.split(",") if x.strip()}
        missing = want - {x["id"] for x in lines}
        if missing:
            print(f"[tts] 清单里没有：{sorted(missing)}", file=sys.stderr)
            return 2
        lines = [x for x in lines if x["id"] in want]
    key = config.env("OPC_GATEWAY_API_KEY") or ""
    base = (config.env("OPC_GATEWAY_BASE_URL") or "").strip()
    if not key or not base:
        print("[tts] 未配置 OPC_GATEWAY_API_KEY 或 OPC_GATEWAY_BASE_URL（Key 只放 dev/.env.local，用 OPC_ENV_FILE 指过去）",
              file=sys.stderr)
        return 2
    print(f"[tts] {len(lines)} 条 · 模型 {MODEL} · 上限 {a.max_cost} 元")
    man = run(lines, Path(a.out), key=key, base_url=base, max_cost=a.max_cost, price=a.price, force=a.force,
              retries=a.retries, timeout=a.timeout)
    t = man["total"]
    print(f"[tts] 完成 {t['ok']}/{t['lines']} 条 · 音频 {t['seconds']} 秒 · 输出 token {t['output_tokens']} · "
          f"约 {t['cost_cny']:.4f} 元（本次运行 {man['this_run_cost_cny']:.4f} 元）· 清单 {Path(a.out) / 'tts-manifest.json'}")
    return 0 if t["ok"] == t["lines"] and not man["stopped"] else 1


if __name__ == "__main__":
    sys.exit(main())
