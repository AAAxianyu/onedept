"""场景文件与 E1 条目的语义校验（Schema 之外：引用是否存在于工厂与场景中）。"""
from __future__ import annotations

import json
from pathlib import Path

from pydantic import ValidationError

from ..factory import Factory, load_factory
from .models import E1Item, FAllOf, Scene

ENTITY_KEY_TYPES = {"shift", "operator", "maintenance_induced", "utility", "environment", "changeover"}


def _walk_factors(f):
    yield f
    if isinstance(f, FAllOf):
        for g in f.factors:
            yield from _walk_factors(g)


def semantic_errors(scene: Scene, fac: Factory | None = None) -> list[str]:
    fac = fac or load_factory()
    errs: list[str] = []
    eq_or_line = set(fac.equipment) | set(fac.lines) | {"*"}
    streams = {s.stream_id: s for s in scene.streams}
    lots = {m.lot: m for m in scene.materials}
    if len(streams) != len(scene.streams):
        errs.append("stream_id 重复")
    if len(lots) != len(scene.materials):
        errs.append("lot 重复")

    def chk_eq(items, where):
        for it in items:
            if it not in eq_or_line:
                errs.append(f"{where}: 未知设备或产线 {it!r}")

    def chk_day(rng, where):
        if rng[0] > rng[1] or rng[1] >= scene.days or rng[0] < 0:
            errs.append(f"{where}: 日期范围 {rng} 无效（场景共 {scene.days} 天）")

    for i, o in enumerate(scene.production.overrides):
        chk_eq(o.equipment, f"production.overrides[{i}]")
        chk_day(o.days, f"production.overrides[{i}]")
    for i, o in enumerate(scene.roster.overrides):
        op = fac.operators.get(o.code)
        if not op:
            errs.append(f"roster.overrides[{i}]: 未知代号 {o.code}")
        elif (o.role == "operator") != (op["role"] == "operator"):
            errs.append(f"roster.overrides[{i}]: {o.code} 的角色是 {op['role']}")
        if o.role == "operator":
            if not o.equipment:
                errs.append(f"roster.overrides[{i}]: operator 需要 equipment")
            chk_eq(o.equipment, f"roster.overrides[{i}]")
        chk_day(o.days, f"roster.overrides[{i}]")
    for s in scene.streams:
        w = f"streams[{s.stream_id}]"
        chk_day(s.days, w)
        if s.kind == "utility_alarm":
            for a in s.assets:
                if a not in fac.assets:
                    errs.append(f"{w}: utility_alarm 的 assets 须为公用设施编号，{a!r} 不是")
        else:
            chk_eq(s.assets, w)
        if s.kind == "pm_service":
            exp = fac.expand_scope(s.assets)
            for e in exp:
                if s.component not in fac.components_for(e):
                    errs.append(f"{w}: 设备 {e} 没有部件 {s.component!r}")
        if s.kind == "param_change":
            if not s.component or s.component not in fac.params:
                errs.append(f"{w}: param_change 需要 component=参数编号（factory params），{s.component!r} 无效")
        for j, ev in enumerate(s.schedule):
            if ev.day >= scene.days:
                errs.append(f"{w}.schedule[{j}]: day 超出场景天数")
    for m in scene.materials:
        chk_eq(m.equipment, f"materials[{m.lot}]")
        for r in m.days:
            chk_day(r, f"materials[{m.lot}]")
    rc_ids = set()
    for rc in scene.root_causes:
        w = f"root_causes[{rc.rc_id}]"
        if rc.rc_id in rc_ids:
            errs.append(f"{w}: rc_id 重复")
        rc_ids.add(rc.rc_id)
        chk_eq(rc.effect.equipment, w + ".effect")
        chk_eq(rc.answer.scope.equipment, w + ".answer.scope")
        eff_eq = fac.expand_scope(rc.effect.equipment)
        eff_types = {fac.equipment[e]["type"] for e in eff_eq}
        for mid in rc.effect.modes:
            m = fac.modes.get(mid)
            if not m:
                errs.append(f"{w}.effect: 未知故障模式 {mid!r}")
            elif m.equipment_type not in eff_types:
                errs.append(f"{w}.effect: 模式 {mid} 不属于受影响设备的类型")
        for f in _walk_factors(rc.factor):
            k = f.kind
            if k == "operator_on_duty" and (f.operator not in fac.operators or fac.operators[f.operator]["role"] != "operator"):
                errs.append(f"{w}.factor: 未知操作人 {f.operator}")
            if k == "technician_recent_repair" and (f.technician not in fac.operators or fac.operators[f.technician]["role"] != "technician"):
                errs.append(f"{w}.factor: 未知维修人 {f.technician}")
            if k == "lot_in_use" and f.lot not in lots:
                errs.append(f"{w}.factor: materials 中没有批次 {f.lot}")
            if k in ("after_event", "service_overdue") and f.stream not in streams:
                errs.append(f"{w}.factor: 没有 stream {f.stream}")
            if k == "service_overdue" and f.stream in streams and streams[f.stream].kind != "pm_service":
                errs.append(f"{w}.factor: service_overdue 须引用 pm_service 类 stream")
            if k == "ambient" and not any(a.variable == f.variable for a in scene.ambient):
                errs.append(f"{w}.factor: 场景 ambient 未定义 {f.variable}")
        if rc.effect.trigger_prob is not None and rc.factor.kind != "after_event":
            errs.append(f"{w}.effect: trigger_prob 只能配 after_event 因素")
        # 关键取值与类型一致性
        a = rc.answer
        if a.type == "shift" and a.key not in fac.shifts:
            errs.append(f"{w}.answer: shift 的 key 须为班次代码 A/B/C")
        if a.type == "operator" and (a.key not in fac.operators or fac.operators[a.key]["role"] != "operator"):
            errs.append(f"{w}.answer: operator 的 key 须为操作人代号")
        if a.type == "maintenance_induced" and (a.key not in fac.operators or fac.operators[a.key]["role"] != "technician"):
            errs.append(f"{w}.answer: maintenance_induced 的 key 须为维修人代号")
        if a.type == "utility" and a.key not in fac.assets:
            errs.append(f"{w}.answer: utility 的 key 须为公用设施编号")
        if a.type == "environment" and a.key not in ("temperature", "humidity"):
            errs.append(f"{w}.answer: environment 的 key 须为 temperature 或 humidity")
        if a.type == "changeover" and a.key != "changeover":
            errs.append(f"{w}.answer: changeover 的 key 固定为 changeover")
        if a.type == "material_lot" and a.key not in lots:
            errs.append(f"{w}.answer: material_lot 的 key 须为场景 materials 中的 lot")
        if a.type == "maintenance_interval" and a.key not in fac.modes:
            errs.append(f"{w}.answer: maintenance_interval 的 key 须为故障模式编号 mode_id，如 PR.lube")
        if a.type == "process_change" and a.key not in fac.params:
            errs.append(f"{w}.answer: process_change 的 key 须为参数编号，如 IM.hold_time")
        if a.type == "other" and not a.judge_hint:
            errs.append(f"{w}.answer: type=other 需要 judge_hint")
        if rc.visibility in ("spoken_only", "mixed") and not rc.clues:
            errs.append(f"{w}: visibility={rc.visibility} 需要 clues（否则侦探无从得知）")
        if not set(fac.expand_scope(rc.answer.scope.equipment)) & set(eff_eq):
            errs.append(f"{w}: answer.scope 与 effect.equipment 没有交集")
        # 可见性与记录开关一致：structured 要求因素在结构化记录里看得见；spoken_only 要求看不见
        logged_flags = []
        for f in _walk_factors(rc.factor):
            if f.kind == "lot_in_use" and f.lot in lots:
                logged_flags.append(("批次", lots[f.lot].logged))
            elif f.kind in ("after_event", "service_overdue") and f.stream in streams:
                logged_flags.append((f"事件流 {f.stream}", streams[f.stream].logged))
            elif f.kind == "ambient":
                amb = [a for a in scene.ambient if a.variable == f.variable]
                if amb:
                    logged_flags.append(("环境读数", amb[0].logged))
            elif f.kind == "technician_recent_repair":
                logged_flags.append(("维修人记录", scene.roster.repairer_logged))
        if rc.visibility == "structured":
            for what, lg in logged_flags:
                if not lg:
                    errs.append(f"{w}: visibility=structured，但{what}设为不记录（logged=false）")
        if rc.visibility == "spoken_only":
            for what, lg in logged_flags:
                if lg:
                    errs.append(f"{w}: visibility=spoken_only，但{what}仍进入结构化记录（logged=true）")
            if any(f.kind in ("shift", "operator_on_duty", "always") for f in _walk_factors(rc.factor)) and \
                    not any(f.kind in ("lot_in_use", "after_event", "ambient", "service_overdue", "technician_recent_repair")
                            for f in _walk_factors(rc.factor)):
                errs.append(f"{w}: 班次、当班操作人总是记录在案，单靠这类因素不能设 spoken_only")
    for fx in scene.fixes:
        for t in fx.targets:
            if t not in rc_ids:
                errs.append(f"fixes[{fx.fix_id}]: targets 引用了不存在的 {t}")
        if fx.side_effect:
            chk_eq(fx.side_effect.equipment, f"fixes[{fx.fix_id}].side_effect")
            for mid in fx.side_effect.modes:
                if mid not in fac.modes:
                    errs.append(f"fixes[{fx.fix_id}].side_effect: 未知故障模式 {mid}")
    if scene.root_causes:
        if not any(f.correct for f in scene.fixes):
            errs.append("有根因的场景至少需要 1 条 correct=true 的整改")
        if not any(not f.correct for f in scene.fixes):
            errs.append("有根因的场景至少需要 1 条 correct=false 的整改（看似合理但错）")
    for mid in scene.report_style.extra_symptom_phrases:
        if mid not in fac.modes:
            errs.append(f"report_style.extra_symptom_phrases: 未知故障模式 {mid}")
    return errs


def e1_semantic_errors(item: E1Item, fac: Factory | None = None) -> list[str]:
    fac = fac or load_factory()
    errs = []
    ex = item.expected
    if ex.equipment and ex.equipment not in fac.equipment:
        errs.append(f"{item.item_id}: 未知设备 {ex.equipment}")
    if ex.component:
        if not ex.equipment:
            errs.append(f"{item.item_id}: 给了 component 却没有 equipment")
        elif ex.component not in fac.components_for(ex.equipment):
            errs.append(f"{item.item_id}: 设备 {ex.equipment} 没有部件 {ex.component}")
    if ex.needs_followup and not ex.followup_field:
        errs.append(f"{item.item_id}: needs_followup=true 需要 followup_field")
    if item.input.reporter and item.input.reporter not in fac.operators:
        errs.append(f"{item.item_id}: 未知上报人 {item.input.reporter}")
    if ex.safety and ex.urgency and ex.urgency != "high":
        errs.append(f"{item.item_id}: safety=true 时 urgency 必须为 high")
    return errs


def load_scene(path: str | Path) -> Scene:
    return Scene.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))


def validate_scene_file(path: str | Path) -> tuple[Scene | None, list[str]]:
    try:
        sc = load_scene(path)
    except ValidationError as e:
        return None, [f"Schema: {x['loc']}: {x['msg']}" for x in e.errors()]
    except json.JSONDecodeError as e:
        return None, [f"JSON 解析失败: {e}"]
    return sc, semantic_errors(sc)


def load_e1_items(path: str | Path) -> list[E1Item]:
    """E1 条目文件为 JSONL（每行一条）或 JSON 数组。"""
    p = Path(path)
    txt = p.read_text(encoding="utf-8").strip()
    if not txt:
        return []
    if txt.startswith("["):
        rows = json.loads(txt)
    else:
        rows = [json.loads(l) for l in txt.splitlines() if l.strip()]
    return [E1Item.model_validate(r) for r in rows]


def validate_e1_file(path: str | Path) -> tuple[list[E1Item], list[str]]:
    p = Path(path)
    errs: list[str] = []
    items: list[E1Item] = []
    txt = p.read_text(encoding="utf-8").strip()
    rows = json.loads(txt) if txt.startswith("[") else [json.loads(l) for l in txt.splitlines() if l.strip()]
    ids = set()
    for i, r in enumerate(rows):
        try:
            it = E1Item.model_validate(r)
        except ValidationError as e:
            errs += [f"第 {i + 1} 条 Schema: {x['loc']}: {x['msg']}" for x in e.errors()]
            continue
        if it.item_id in ids:
            errs.append(f"item_id 重复: {it.item_id}")
        ids.add(it.item_id)
        errs += e1_semantic_errors(it)
        if it.input.audio_file and not (p.parent / it.input.audio_file).exists():
            errs.append(f"{it.item_id}: 音频文件不存在 {it.input.audio_file}")
        items.append(it)
    return items, errs
