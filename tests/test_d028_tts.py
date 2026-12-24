"""D-028：台词批量语音合成（tools/video/tts_lines.py）。全部对本地假 WebSocket 服务，不连平台。"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import struct
import sys
import threading
import wave
from pathlib import Path

import pytest

DEV = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEV / "tools" / "video"))
import tts_lines  # noqa: E402

KEY = "gk_" + "TestOnly" * 3


class FakeTTS:
    """模拟平台的实时语音合成：按文本长度回 24 kHz 正弦波 PCM，分几段 delta；文本里的标记切换异常行为。"""

    def __init__(self):
        self.conns: list[dict] = []
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.port = None
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()
        self.ready.wait(10)

    def _run(self):
        asyncio.set_event_loop(self.loop)
        from websockets.asyncio.server import serve

        async def start():
            self.server = await serve(self.handler, "127.0.0.1", 0)
            self.port = self.server.sockets[0].getsockname()[1]
            self.ready.set()
        self.loop.run_until_complete(start())
        self.loop.run_forever()

    async def handler(self, ws):
        c = {"path": ws.request.path, "auth": ws.request.headers.get("Authorization"), "events": []}
        self.conns.append(c)
        if c["auth"] != f"Bearer {KEY}":
            await ws.send(json.dumps({"type": "error", "error": {"code": "invalid_api_key", "message": "bad key"}}))
            await ws.close()
            return
        await ws.send(json.dumps({"type": "session.created", "session": {"id": "sess_fake"}}))
        text = ""
        async for m in ws:
            ev = json.loads(m)
            c["events"].append(ev)
            if ev["type"] == "input_text_buffer.append":
                text += ev["text"]
            if ev["type"] == "session.finish":
                break
        if "#silent" in text:
            await asyncio.sleep(5)
            return
        if "#err" in text:
            await ws.send(json.dumps({"type": "error", "error": {"code": "bad_request", "message": f"echo {KEY}"}}))
            await ws.close()
            return
        if "#close" in text:
            await ws.close()
            return
        secs = 0.1 * len(text)
        n = int(secs * 24000)
        pcm = b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 220 * i / 24000))) for i in range(n))
        await ws.send(json.dumps({"type": "response.created", "response": {"id": "resp_fake"}}))
        step = 9600
        for i in range(0, len(pcm), step):
            await ws.send(json.dumps({"type": "response.audio.delta", "delta": base64.b64encode(pcm[i:i + step]).decode()}))
        usage = None if "#nousage" in text else (
            {"input_tokens": 9, "output_tokens_details": {"audio_tokens": round(secs * 12.5), "text_tokens": 0}}
            if "#details" in text else {"input_tokens": 9, "output_tokens": round(secs * 12.5), "total_tokens": 99})
        await ws.send(json.dumps({"type": "response.audio.done"}))
        await ws.send(json.dumps({"type": "response.done", "response": {"id": "resp_fake", "usage": usage}}))
        await ws.send(json.dumps({"type": "session.finished"}))

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}/aigateway/v1"

    def close(self):
        async def stop():
            self.server.close()
            await self.server.wait_closed()
        asyncio.run_coroutine_threadsafe(stop(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.t.join(10)


@pytest.fixture(scope="module")
def fake():
    f = FakeTTS()
    yield f
    f.close()


@pytest.fixture(autouse=True)
def _reset(fake):
    fake.conns.clear()


def lines_file(tmp_path, lines, defaults=None):
    p = tmp_path / "lines.json"
    p.write_text(json.dumps({"defaults": defaults or {"voice": "Ethan"}, "lines": lines}, ensure_ascii=False), encoding="utf-8")
    return p


def run(fake, tmp_path, lines, **kw):
    out = tmp_path / "out"
    logs = []
    man = tts_lines.run(tts_lines.load_lines(lines_file(tmp_path, lines)), out, key=KEY, base_url=fake.base,
                        max_cost=kw.pop("max_cost", 1.0), log=logs.append, **kw)
    return man, out, logs


def test_ws_url():
    assert tts_lines.ws_url("https://opencsg.com/aigateway/v1/") == "wss://opencsg.com/aigateway/v1/realtime?model=qwen3-tts-flash-realtime"
    assert tts_lines.ws_url("http://127.0.0.1:9/x") == "ws://127.0.0.1:9/x/realtime?model=qwen3-tts-flash-realtime"


def test_happy_path_writes_wavs_and_manifest(fake, tmp_path):
    man, out, logs = run(fake, tmp_path, [{"id": "n01", "text": "第一条台词。"},
                                          {"id": "n02", "text": "第二条，长一点的台词。", "voice": "Cherry", "instructions": "语速平稳"}])
    assert [c["path"] for c in fake.conns] == ["/aigateway/v1/realtime?model=qwen3-tts-flash-realtime"] * 2
    assert all(c["auth"] == f"Bearer {KEY}" for c in fake.conns)
    types = [[e["type"] for e in c["events"]] for c in fake.conns]
    assert types == [["session.update", "input_text_buffer.append", "session.finish"]] * 2
    s1, s2 = fake.conns[0]["events"][0]["session"], fake.conns[1]["events"][0]["session"]
    assert s1["voice"] == "Ethan" and s1["response_format"] == "pcm" and s1["sample_rate"] == 24000 and "instructions" not in s1
    assert s2["voice"] == "Cherry" and s2["instructions"] == "语速平稳"
    assert fake.conns[1]["events"][1]["text"] == "第二条，长一点的台词。"
    rows = {r["id"]: r for r in man["lines"]}
    for lid, text in (("n01", "第一条台词。"), ("n02", "第二条，长一点的台词。")):
        with wave.open(str(out / f"{lid}.wav"), "rb") as w:
            assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (24000, 1, 2)
            secs = w.getnframes() / 24000
        assert abs(secs - 0.1 * len(text)) < 0.01
        r = rows[lid]
        assert r["ok"] and r["seconds"] == pytest.approx(secs, abs=0.001)
        assert r["output_tokens"] == round(secs * 12.5) and r["cost_basis"] == "usage.output_tokens"
        assert r["cost_cny"] == pytest.approx(r["output_tokens"] * 110 / 1e6)
        assert r["usage"]["output_tokens"] == r["output_tokens"] and r["session_id"] == "sess_fake"
        assert r["events"][0] == "session.created" and r["events"][-1] == "session.finished"
    assert man["total"]["ok"] == 2 and man["total"]["output_tokens"] == sum(r["output_tokens"] for r in rows.values())
    assert man["this_run_cost_cny"] == pytest.approx(man["total"]["cost_cny"])
    text = (out / "tts-manifest.json").read_text(encoding="utf-8")
    assert KEY not in text and KEY not in "\n".join(logs) and "Bearer" not in text


def test_usage_details_and_missing_usage(fake, tmp_path):
    man, _, _ = run(fake, tmp_path, [{"id": "a", "text": "细分用量#details"}, {"id": "b", "text": "没有用量#nousage"}])
    a, b = man["lines"]
    assert a["output_tokens"] == round(0.1 * len("细分用量#details") * 12.5) and a["cost_basis"] == "usage.output_tokens"
    assert b["ok"] and b["cost_basis"] == "estimate_audio_seconds_x_12.5"
    assert b["output_tokens"] == round(b["seconds"] * 12.5)


def test_skip_existing_and_force(fake, tmp_path):
    lines = [{"id": "n01", "text": "第一条。"}, {"id": "n02", "text": "第二条。"}]
    run(fake, tmp_path, lines)
    assert len(fake.conns) == 2
    fake.conns.clear()
    man, _, logs = run(fake, tmp_path, lines)
    assert fake.conns == [] and all(r.get("skipped_existing") for r in man["lines"]) and man["this_run_cost_cny"] == 0
    man, _, _ = run(fake, tmp_path, [lines[0], {"id": "n02", "text": "第二条改了。"}])
    assert len(fake.conns) == 1 and fake.conns[0]["events"][1]["text"] == "第二条改了。"
    fake.conns.clear()
    run(fake, tmp_path, lines, force=True)
    assert len(fake.conns) == 2


def test_cost_cap_stops_before_next_line(fake, tmp_path):
    one = tts_lines.precheck_cost("第一条台词，十个字左右。")
    man, out, logs = run(fake, tmp_path, [{"id": "n01", "text": "第一条台词，十个字左右。"},
                                          {"id": "n02", "text": "第二条台词，十个字左右。"},
                                          {"id": "n03", "text": "第三条。"}], max_cost=one * 1.2)
    assert len(fake.conns) == 1
    ok = [r["id"] for r in man["lines"] if r.get("ok")]
    assert ok == ["n01"] and man["stopped"].startswith("花费上限")
    assert all(r["error"].startswith("未合成") for r in man["lines"][1:])
    assert not (out / "n02.wav").exists()


def test_error_is_redacted_and_retried(fake, tmp_path):
    man, out, logs = run(fake, tmp_path, [{"id": "bad", "text": "出错#err"}], retries=1)
    r = man["lines"][0]
    assert not r["ok"] and r["attempts"] == 2 and len(fake.conns) == 2
    assert "[KEY]" in r["error"] and KEY not in json.dumps(man) and KEY not in "\n".join(logs)
    assert not (out / "bad.wav").exists()


def test_closed_without_audio_and_timeout(fake, tmp_path):
    man, _, _ = run(fake, tmp_path, [{"id": "c", "text": "断开#close"}, {"id": "s", "text": "不回#silent"}],
                    retries=0, timeout=1.0)
    c, s = man["lines"]
    assert not c["ok"] and c["error"] == "没有音频" and c["events"][-1].startswith("END:closed")
    assert not s["ok"] and "没有消息" in s["error"] and s["events"][-1] == "END:timeout"


def test_wrong_key_rejected(fake, tmp_path):
    out = tmp_path / "o"
    man = tts_lines.run([{"id": "x", "text": "好", "voice": "Ethan", "instructions": None}], out, key="gk_wrong",
                        base_url=fake.base, max_cost=1, retries=0, log=lambda *_: None)
    assert not man["lines"][0]["ok"] and "invalid_api_key" in man["lines"][0]["error"]


def test_load_lines_validation(tmp_path):
    def bad(lines, defaults=None):
        with pytest.raises(SystemExit):
            tts_lines.load_lines(lines_file(tmp_path, lines, defaults))
    bad([{"id": "a", "text": "x"}, {"id": "a", "text": "y"}])
    bad([{"id": "a/b", "text": "x"}])
    bad([{"id": "a", "text": ""}])
    bad([{"id": "a", "text": "x"}], defaults={"note": "没有音色"})
    p = tmp_path / "list.json"
    p.write_text(json.dumps([{"id": "a", "text": "x", "voice": "Li", "shot": "2"}]), encoding="utf-8")
    assert tts_lines.load_lines(p) == [{"id": "a", "text": "x", "voice": "Li", "instructions": None}]


def test_silence_edges():
    pcm = b"\0\0" * 2400 + struct.pack("<h", 9000) * 4800 + b"\0\0" * 7200
    lead, tail = tts_lines.silence_edges(pcm)
    assert lead == pytest.approx(0.1, abs=0.021) and tail == pytest.approx(0.3, abs=0.021)
    assert tts_lines.spoken_chars("每晚 23:30，代码。") == 8


def test_cli_reads_config_env_and_hides_key(fake, tmp_path, monkeypatch, capsys):
    env = tmp_path / "x.env"
    env.write_text(f"OPC_GATEWAY_API_KEY={KEY}\nOPC_GATEWAY_BASE_URL={fake.base}\n", encoding="utf-8")
    monkeypatch.setenv("OPC_ENV_FILE", str(env))
    monkeypatch.delenv("OPC_GATEWAY_API_KEY", raising=False)
    monkeypatch.delenv("OPC_GATEWAY_BASE_URL", raising=False)
    lf = lines_file(tmp_path, [{"id": "n01", "text": "一条。"}, {"id": "n02", "text": "两条。"}])
    rc = tts_lines.main(["--lines", str(lf), "--out", str(tmp_path / "cli"), "--only", "n02"])
    out = capsys.readouterr()
    assert rc == 0 and len(fake.conns) == 1 and fake.conns[0]["events"][1]["text"] == "两条。"
    assert KEY not in out.out + out.err and (tmp_path / "cli" / "n02.wav").exists()
    assert tts_lines.main(["--lines", str(lf), "--out", str(tmp_path / "cli"), "--only", "zz"]) == 2


def test_cli_without_key_makes_no_connection(fake, tmp_path, monkeypatch):
    env = tmp_path / "none.env"
    env.write_text("", encoding="utf-8")
    monkeypatch.setenv("OPC_ENV_FILE", str(env))
    monkeypatch.delenv("OPC_GATEWAY_API_KEY", raising=False)
    monkeypatch.setenv("OPC_GATEWAY_BASE_URL", fake.base)
    lf = lines_file(tmp_path, [{"id": "n01", "text": "一条。"}])
    assert tts_lines.main(["--lines", str(lf), "--out", str(tmp_path / "o")]) == 2
    assert fake.conns == []
