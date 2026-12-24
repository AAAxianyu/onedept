"""泄漏检查：模拟生成的上报文本与结构化标签不得直接说出根因。

硬性不通过（fail）：
  1. 任一上报文本、核查回报、事件标签出现场景级或根因级 leak_terms；
  2. 任一上报文本出现某根因的 summary 原文；
  3. 线索短语里同时出现因果连接词（因为、由于、导致……）与该根因的关键取值或别名。
提示（warn）：线索短语含因果连接词；线索短语直接写出关键取值（允许，但侦探会更容易，编写者自查）。
"""
from __future__ import annotations

import re

from ..contracts.judge import norm_key
from ..contracts.models import Scene
from .engine import SimRun, simulate

CAUSAL = re.compile(r"(因为|由于|导致|造成|引起|引发|根因|原因是|是因为|害得|搞得)")


def check_scene(scene: Scene, run: SimRun | None = None) -> dict:
    run = run or simulate(scene)
    fails: list[str] = []
    warns: list[str] = []
    scene_terms = [t for t in scene.leak_terms if t.strip()]
    texts = [(f.fkey, f.text) for f in run.failures]
    labels = [(f"stream:{s.stream_id}", s.label) for s in scene.streams]
    labels += [(f"lot:{m.lot}", m.material) for m in scene.materials]
    from .verify import DEFAULT_PHRASES
    ver_phr = []
    for k in DEFAULT_PHRASES:
        pool = (scene.verification.phrases or {}).get(k) or DEFAULT_PHRASES[k]
        ver_phr += [(f"verification:{k}", x) for x in pool]
    spoken = [(f"spoken:{s.stream_id}", p) for s in scene.streams if s.spoken for p in s.spoken.phrases]
    spoken += [(f"spoken:{m.lot}", p) for m in scene.materials if m.spoken for p in m.spoken.phrases]
    spoken += [("distractor", p) for p in scene.report_style.distractors]
    all_text = texts + labels + ver_phr + spoken
    for rc in scene.root_causes:
        terms = scene_terms + [t for t in rc.leak_terms if t.strip()]
        for (where, txt) in all_text:
            for term in terms:
                if term and term in txt:
                    fails.append(f"{where}: 出现禁止词「{term}」（{rc.rc_id}）")
            if rc.summary and len(rc.summary) >= 6 and rc.summary in txt:
                fails.append(f"{where}: 出现根因说明原文（{rc.rc_id}）")
        keys = [rc.answer.key] + rc.answer.aliases
        for p in (rc.clues.phrases if rc.clues else []):
            if CAUSAL.search(p):
                np_ = norm_key(p)
                if any(len(norm_key(k)) >= 2 and norm_key(k) in np_ for k in keys) or any(t and t in p for t in terms):
                    fails.append(f"线索短语「{p}」同时含因果连接词与根因取值（{rc.rc_id}）")
                else:
                    warns.append(f"线索短语「{p}」含因果连接词（{rc.rc_id}），请确认没有说出原因")
            np_ = norm_key(p)
            if any(len(norm_key(k)) >= 2 and norm_key(k) in np_ for k in keys):
                warns.append(f"线索短语「{p}」直接写出了关键取值（{rc.rc_id}）")
    if not scene.root_causes:
        for (where, txt) in all_text:
            for term in scene_terms:
                if term in txt:
                    fails.append(f"{where}: 出现禁止词「{term}」")
    n_clue = sum(1 for f in run.failures if f.clue_used)
    n_rc = sum(1 for f in run.failures if f.caused_by)
    return {
        "scene_id": scene.scene_id,
        "seed": run.seed,
        "reports": len(run.failures),
        "reports_caused_by_root_cause": n_rc,
        "reports_with_clue": n_clue,
        "pass": not fails,
        "fails": sorted(set(fails))[:200],
        "warnings": sorted(set(warns))[:200],
    }
