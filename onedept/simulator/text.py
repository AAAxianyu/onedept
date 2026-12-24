"""把结构化故障改写成口语上报（模板法，全部标「合成」）。

句式变化：正序 / 倒装（症状在前）/ 省略设备 / 加口头语与方言词；线索短语只来自场景文件，
干扰短语来自场景文件的干扰池。模板不含任何根因说法；泄漏检查见 leak.py。
"""
from __future__ import annotations

import random
import re

from .engine import DAY, SimFailure, SimRun, sub_seed

OPENERS = ["", "", "", "跟你说一下，", "那个，", "喂，", "报修一下，", "设备员，", "麻烦登记一下，"]
DIALECT_OPENERS = ["哎，", "我跟你讲，", "乖乖，", "不得了，"]
CLOSERS = ["", "", "", "你过来看看吧。", "赶紧派人来。", "麻烦看一下。", "先这样。", "等你来。"]
DIALECT_CLOSERS = ["你快点过来望望。", "搞不好要停一阵子。", "晓得了吧。"]
STOPPED = ["机器停了。", "现在停着呢。", "停机了。", "已经停下来了。"]
RUNNING = ["还能转。", "先凑合跑着。", "还在生产。", "没停，带病跑着。"]
OMIT_EQ = ["我这台", "这边机器", "我这里", "这台"]
DIALECT_SUFFIX = ["，老是这样", "，蛮厉害的", "，一直这样", "，好几回了"]


def _pick(r: random.Random, xs: list[str]) -> str:
    return xs[int(r.random() * len(xs)) % len(xs)] if xs else ""


def _spoken_alias(r: random.Random, aliases: list[str]) -> str:
    good = [a for a in aliases if re.search(r"[一-鿿]", a) and "#" not in a]
    return _pick(r, good or aliases)


def compose_report(run: SimRun, f: SimFailure) -> None:
    sc, fac = run.scene, run.fac
    style = sc.report_style
    r = random.Random(sub_seed(run.seed, "text", f.fkey, f.equipment, f.mode_id, f.t))
    mode = fac.modes[f.mode_id]
    symptoms = list(mode.symptom_phrases) + list(style.extra_symptom_phrases.get(f.mode_id, []))
    symptom = _pick(r, symptoms)
    if r.random() < style.dialect_prob * 0.5:
        symptom = symptom + _pick(r, DIALECT_SUFFIX)
    alias = _spoken_alias(r, fac.equipment[f.equipment]["aliases"])
    dialect = r.random() < style.dialect_prob
    opener = _pick(r, DIALECT_OPENERS if dialect else OPENERS)
    closer = _pick(r, DIALECT_CLOSERS if dialect else CLOSERS)
    state = _pick(r, STOPPED if f.stopped else RUNNING) if r.random() < 0.6 else ""

    extras: list[str] = []
    # 根因线索
    rc = next((x for x in sc.root_causes if x.rc_id == f.caused_by), None)
    if rc and rc.clues and r.random() < rc.clues.prob:
        c = _pick(r, rc.clues.phrases)
        extras.append(c)
        f.clue_used = c
    elif not rc:
        pool = [p for x in sc.root_causes if x.clues for p in x.clues.phrases
                if f.equipment in fac.expand_scope(x.effect.equipment)]
        if pool and r.random() < style.false_clue_prob:
            c = _pick(r, pool)
            extras.append(c)
            f.clue_used = c
    # 事件流与批次的顺带提及
    for st in sc.streams:
        if not st.spoken:
            continue
        related = set(fac.expand_scope(st.assets)) if st.kind != "utility_alarm" else {
            x for a in st.assets for x in fac.expand_scope(fac.assets[a]["serves"])} | set(st.assets)
        if f.equipment not in related:
            continue
        near = any(e.stream_id == st.stream_id and 0 <= f.t - e.t <= st.spoken.within_minutes
                   and (st.kind == "utility_alarm" or e.asset == f.equipment) for e in run.events)
        if near and r.random() < st.spoken.prob:
            p = _pick(r, st.spoken.phrases)
            extras.append(p)
            f.mentions.append(p)
    d = f.t // DAY
    for lot in sc.materials:
        if lot.spoken and f.equipment in fac.expand_scope(lot.equipment) and any(a <= d <= b for a, b in lot.days):
            if r.random() < lot.spoken.prob:
                p = _pick(r, lot.spoken.phrases)
                extras.append(p)
                f.mentions.append(p)
    if style.distractors and r.random() < style.distractor_prob:
        extras.append(_pick(r, style.distractors))
    r.shuffle(extras)

    omit = r.random() < style.omit_equipment_prob
    f.omitted_equipment = omit
    eq_phrase = _pick(r, OMIT_EQ) if omit else alias
    form = r.random()
    if form < 0.55:          # 正序：设备 + 症状
        core = f"{eq_phrase}{symptom}"
    elif form < 0.85:        # 倒装：症状在前
        core = f"{symptom}，{eq_phrase}" + ("这边" if not omit else "")
    else:                    # 设备单独成句
        core = f"{eq_phrase}啊，{symptom}"
    parts = [opener + core + "。"]
    if state:
        parts.append(state)
    for x in extras:
        parts.append(x.rstrip("。") + "。")
    if closer:
        parts.append(closer)
    text = "".join(parts)
    text = re.sub(r"。。+", "。", text).replace("，。", "。")
    f.text = text
    if omit:
        f.followup_answer = _pick(r, ["是", "", "就是"]) + alias
