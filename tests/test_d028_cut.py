"""D-028：演示视频成片（tools/video/cut_final.py）。数字自检、排布、--check-only，以及用合成素材的整片干跑。
不调平台；整片干跑用正弦波当旁白、测试图当第 2 镜（都是 mock），成片标「mock干跑-不作材料」。
"""
from __future__ import annotations

import copy
import json
import math
import random
import struct
import subprocess
import sys
import wave
from pathlib import Path

import pytest

DEV = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEV / "tools" / "video"))
import cut_final  # noqa: E402

NARR = DEV / "runs" / "video-formal-ui-20261224" / "narration.json"
DECK = DEV / "decks" / "formal-20261224"
E6 = DEV / "runs" / "e6-formal-ui-20261224"
WORKS = DEV.parent / "submission" / "作品说明.md"
CAPS = list(cut_final.CAPTIONS.values()) + [cut_final.SHOT2_CAPTION] + [x[0] for x in cut_final.END_LINES]
need = pytest.mark.skipif(not (NARR.exists() and DECK.exists()), reason="缺旁白台词或正式卡组")


def narr():
    return json.loads(NARR.read_text(encoding="utf-8"))


@need
def test_narration_numbers_all_resolve_to_deck_json():
    r = cut_final.check_numbers(narr(), DECK, WORKS, CAPS)
    assert r["ok"], r["problems"]
    checks = [c for ln in r["lines"] for c in ln["checks"]]
    assert len(checks) == 16 and all(c["ok"] for c in checks)
    by = {ln["id"]: ln for ln in r["lines"]}
    assert by["s07-1"]["tokens"] == ["2", "7", "0", "7", "1", "1", "6", "7", "0"]
    assert by["s10-1"]["tokens"] == ["2", "9", "24", "2"]
    assert all(not c["tokens"] and not c["cn_uncovered"] for c in r["captions"])


@need
def test_number_check_catches_wrong_undeclared_and_chinese_numbers():
    base = narr()
    n = copy.deepcopy(base)                      # 数错一个（声明也跟着改）：取值核对不过
    ln = next(x for x in n["lines"] if x["id"] == "s07-1")
    ln["text"] = ln["text"].replace("误报 6 条", "误报 5 条")
    next(d for d in ln["numbers"] if d["src"] == "C1@reveal:b2.fa")["v"] = "5"
    r = cut_final.check_numbers(n, DECK, WORKS, CAPS)
    assert not r["ok"] and any("C1@reveal:b2.fa" in p for p in r["problems"])
    n = copy.deepcopy(base)                      # 多念一个没声明的数字
    n["lines"][0]["text"] += "第 8 天。"
    assert any("不一致" in p for p in cut_final.check_numbers(n, DECK, WORKS, CAPS)["problems"])
    n = copy.deepcopy(base)                      # 汉字数字没声明
    n["lines"][0]["text"] += "三台设备停了。"
    assert any("汉字数字" in p for p in cut_final.check_numbers(n, DECK, WORKS, CAPS)["problems"])
    r = cut_final.check_numbers(base, DECK, WORKS, CAPS + ["误报 3 条", "模型 qwen3-tts-flash-realtime"])
    assert [p for p in r["problems"] if "字幕" in p] == ["字幕「误报 3 条」里有数字 ['3'] []（字幕不写数字）"]
    n = copy.deepcopy(base)                      # 出处写错
    next(x for x in n["lines"] if x["id"] == "s05-1")["numbers"][0]["src"] = "C1:moments.nope"
    assert any("取值失败" in p for p in cut_final.check_numbers(n, DECK, WORKS, CAPS)["problems"])


@need
def test_reveal_stats_same_rule_as_page():
    c1 = json.loads((DECK / "C1.json").read_text(encoding="utf-8"))
    c4 = json.loads((DECK / "C4.json").read_text(encoding="utf-8"))
    assert cut_final.reveal_stats(c1) == {"detective": {"first": 7, "fa": 0}, "b1": {"first": 7, "fa": 1},
                                          "b2": {"first": 1, "fa": 6}, "b3": {"first": 7, "fa": 0}}
    assert {k: v["fa"] for k, v in cut_final.reveal_stats(c4).items()} == {"detective": 2, "b1": 9, "b2": 24, "b3": 2}
    cache = {}
    assert cut_final.resolve("C1:moments.first_push.night", DECK, "", cache) == 7
    assert cut_final.resolve("C1:reveal.root_causes|len", DECK, "", cache) == 2
    assert cut_final.resolve("C1:nights.detective[n=7].hyps[id=H0016].stats.S01.observed", DECK, "", cache) == 5
    assert "23:30" in cut_final.resolve("works:每晚 23:30", DECK, "| 3 | 每晚 23:30 侦探运行 |", cache)


def test_uncovered_chinese_numerals():
    assert cut_final.uncovered_cn("同一张牌换成错的整改", ["同一张牌"]) == []
    assert cut_final.uncovered_cn("另一张牌有三条", ["另一张牌"]) == ["张牌有三条"]
    assert cut_final.NUM_RE.findall("qwen3 第 7 天 0.64 次 23:30 B2") == ["7", "0.64", "23:30"]


def test_plan_segment_holds_only_when_needed():
    lines = [{"id": "a"}, {"id": "b", "delay": 1.0}]
    p = cut_final.plan_segment(lines, {"a": 2.0, "b": 3.0}, picture_until_anchor=10.0)
    assert p["placements"] == [{"id": "a", "start": 0.3, "end": 2.3}, {"id": "b", "start": 3.65, "end": 6.65}]
    assert p["need"] == pytest.approx(7.05) and p["extra_hold"] == 0
    assert cut_final.plan_segment(lines, {"a": 2.0, "b": 3.0}, 5.0)["extra_hold"] == pytest.approx(2.05)


def test_plan_shot2_never_overlaps_worker_voice():
    lines = [{"id": "x", "at": "before_record"}, {"id": "y", "at": "after_voice"}, {"id": "z", "at": "after_ticket"}]
    rnd = random.Random(7)
    for _ in range(300):
        click = rnd.uniform(1.0, 4.0)
        rec = click + rnd.uniform(0.1, 0.5)
        vend = rec + rnd.uniform(2.0, 9.0)
        up = vend + rnd.uniform(0.0, 0.5)
        row = up + rnd.uniform(0.1, 6.0)
        times = {"click_record": click, "rec_started": rec, "voice_end": vend, "uploading": up,
                 "transcript_shown": row - 0.02, "voice_row_shown": row}
        durs = {"x": rnd.uniform(0.5, 5.0), "y": rnd.uniform(1.0, 6.0), "z": rnd.uniform(1.0, 9.0)}
        p = cut_final.plan_shot2(lines, durs, times, clip_s=row + 1.0)
        assert p["overlap_with_worker"] == []
        pl = {q["id"]: q for q in p["placements"]}
        sh = p["times"]
        assert pl["x"]["end"] <= sh["click_record"] - 0.29
        assert pl["y"]["start"] >= sh["voice_end"] + 0.24 and pl["z"]["start"] >= sh["voice_row_shown"] + 0.24
        assert pl["z"]["start"] >= pl["y"]["end"] + 0.34
        assert p["seconds"] >= pl["z"]["end"] + 0.39
    with pytest.raises(SystemExit):
        cut_final.plan_shot2([{"id": "q"}], {"q": 1.0}, times, 9.0)


@need
def test_check_only_cli(capsys):
    rc = cut_final.main(["--check-only"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["numbers_ok"] and out["le_180"] and out["shot2_overlap"] == []
    assert 120 < out["total_seconds"] <= 180


# ---------------------------------------------------------------- 整片干跑（合成素材）
def tone(path, secs, rate=24000, hz=200.0, lead=0.1):
    n0, n1 = int(lead * rate), int(max(0.1, secs - lead) * rate)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\0\0" * n0 + b"".join(struct.pack("<h", int(6000 * math.sin(2 * math.pi * hz * i / rate)))
                                              for i in range(n1)))
    return path


def fake_tts(d: Path) -> Path:
    d.mkdir(parents=True)
    rows = []
    for ln in narr()["lines"]:
        secs = cut_final.spoken_chars(ln["text"]) / 5.0
        tone(d / f"{ln['id']}.wav", secs)
        rows.append({"id": ln["id"], "ok": True, "seconds": secs, "sha256": cut_final.sha(d / f"{ln['id']}.wav")})
    (d / "tts-manifest.json").write_text(json.dumps({"model": "sine-mock", "total": {"cost_cny": 0}, "lines": rows}),
                                         encoding="utf-8")
    return d


def fake_shot2(d: Path) -> Path:
    import record_shot2
    (d / "work").mkdir(parents=True)
    raw = d / "raw.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25",
                    "-t", "12", "-pix_fmt", "yuv420p", str(raw)], check=True)
    voice = tone(d / "voice.wav", 3.0, rate=16000, hz=330.0, lead=0.5)
    times = {"click_record": 2.8, "rec_started": 3.07, "voice_end": 6.07, "uploading": 6.4, "transcript_shown": 8.9,
             "voice_row_shown": 8.95}
    clip = record_shot2.cut_clip(raw, voice, d / "片段-第2镜.mp4", d / "work", start=0.0, end=12.0, voice_at=3.07, mock=True)
    (d / "shot2.json").write_text(json.dumps({"ok": True, "provider": "mock", "transcript": "合成测试句", "ticket": "T0001",
                                              "clip": {"path": "片段-第2镜.mp4", "seconds": 12.0, "times": times, **clip}},
                                             ensure_ascii=False), encoding="utf-8")
    return d


@pytest.mark.skipif(not (E6 / "e6.json").exists(), reason="缺 E6 排练目录")
@need
def test_render_mock_end_to_end(tmp_path):
    tts, s2 = fake_tts(tmp_path / "tts"), fake_shot2(tmp_path / "s2")
    argv = ["--tts", str(tts), "--shot2", str(s2), "--out", str(tmp_path / "final"), "--x264-preset", "ultrafast"]
    with pytest.raises(SystemExit, match="allow-mock"):
        cut_final.main(argv)
    assert cut_final.main(argv + ["--allow-mock"]) == 0
    rep = json.loads((tmp_path / "final" / "video.json").read_text(encoding="utf-8"))
    c = rep["check"]
    assert c["passed"] and c["mock"] and c["le_180"] and c["h264_aac_1280x720"] and c["shot2_no_overlap"]
    assert rep["mp4"] == "演示视频-成片-mock干跑-不作材料.mp4"
    mp4 = tmp_path / "final" / rep["mp4"]
    assert abs(cut_final.ffprobe_duration(mp4) - rep["seconds"]) < 0.2 and rep["seconds"] <= 180
    assert abs(c["loudness_final"]["integrated_lufs"] + 16) <= 1.0 and c["loudness_final"]["true_peak_dbtp"] <= -0.5
    assert c["annot_shot2_caption_ok"] and c["annot_end_card_ok"]
    a = next(s for s in c["streams"] if s["codec_type"] == "audio")
    assert a["sample_rate"] == "48000" and a["channels"] == 2
    # 镜段顺序：镜1 → 第 2 镜 → 镜3至11；旁白与工人配音不重叠
    segs = [x["segment"] for x in rep["cuts"]]
    assert segs[0] == "1" and segs[1] == "2" and segs[2] == "3-4" and segs[-1] == "11"
    w0, w1 = rep["shot2"]["worker_voice_global"]
    assert all(p["end"] <= w0 or p["start"] >= w1 for p in rep["narration"]["placements"])
    seg_end = {}
    for cut in rep["cuts"]:
        seg_end[cut["segment"]] = cut["out_start"] + cut["seconds"]
    for p in rep["narration"]["placements"]:                     # 每条旁白都在本镜段画面之内念完
        assert p["end"] <= seg_end[p["segment"]] + 1e-3, p
    assert (tmp_path / "final" / "contact-sheet.png").exists()
