"""基线 B1：统计透视（不用模型、不按运行小时归一）。

模拟「设备员打开透视表」：最近 14 天的异常单按班次、上报人、上一次维修人、在用批次、设备类型 × 故障模式、
公用设施报警后 / 换模后 / 参数变更后、环境读数高低分组做原始计数，取超出该维度平均水平最多的几项作为假设。
不读口语线索，不读侦探的核查任务。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from ..detective import stats as S
from ..detective.engine import default_action, night_ts, until_of
from ..detective.validate import check_proposals, hyp_key
from ..factory import Factory, load_factory
from ..tasks import workflow as wf
from ..timeline.db import DB

WINDOW_DAYS = 14


@dataclass
class Cell:
    cause_type: str
    cause_key: str
    scope: list[str]
    count: int
    expected: float
    tickets: list[str]
    events: list[str] = field(default_factory=list)
    desc: str = ""

    @property
    def excess(self) -> float:
        return self.count - self.expected


def _by_type(fac: Factory) -> dict[str, list[str]]:
    out: dict[str, list[str]] = defaultdict(list)
    for e, v in fac.equipment.items():
        out[v["type"]].append(e)
    return out


def _level_cells(ctype: str, groups: dict[str, list[S.F]], label: str, tname: str) -> list[Cell]:
    if len(groups) < 2:
        return []
    mean = sum(len(v) for v in groups.values()) / len(groups)
    out = []
    for k, fs in groups.items():
        out.append(Cell(ctype, k, sorted({f.equipment for f in fs}), len(fs), mean, [f.tid for f in fs],
                        desc=f"{tname}近 {WINDOW_DAYS} 天按{label}计数：{k} {len(fs)} 次，各{label}平均 {mean:.1f} 次"))
    return out


def pivot_cells(snap: S.Snapshot, fac: Factory, window_days: int = WINDOW_DAYS) -> list[Cell]:
    t_lo = max(0, snap.t_end - window_days * 1440)
    fails = [f for f in snap.fails if f.t >= t_lo]
    cells: list[Cell] = []
    for etype, eqs in _by_type(fac).items():
        tf = [f for f in fails if f.equipment in eqs]
        if not tf:
            continue
        tname = fac.types[etype]["name"]
        by_shift: dict[str, list[S.F]] = {c: [] for c in S.SLOT_SHIFT}
        for f in tf:
            by_shift[S.SLOT_SHIFT[(f.t // S.SLOT_MIN) % 3]].append(f)
        cells += _level_cells("shift", by_shift, "班次", tname)
        by_rep: dict[str, list[S.F]] = defaultdict(list)
        for f in tf:
            if f.reporter and fac.operators.get(f.reporter, {}).get("role") == "operator":
                by_rep[f.reporter].append(f)
        cells += _level_cells("operator", by_rep, "上报人", tname)
        by_mode: dict[str, list[S.F]] = {m.mode_id: [] for m in fac.modes.values() if m.equipment_type == etype}
        for f in tf:
            if f.mode in by_mode:
                by_mode[f.mode].append(f)
        cells += _level_cells("maintenance_interval", by_mode, "故障模式", tname)
    # 上一次维修人（72 小时内）
    by_prev: dict[str, list[S.F]] = defaultdict(list)
    for e in fac.equipment:
        fs = [f for f in snap.fails if f.equipment == e]
        for i, f in enumerate(fs):
            if f.t < t_lo:
                continue
            prev = [g for g in fs[:i] if g.end_t is not None and g.repairer and g.end_t <= f.t]
            if prev and f.t - prev[-1].end_t <= 72 * 60:
                by_prev[prev[-1].repairer].append(f)
    cells += _level_cells("maintenance_induced", by_prev, "上一次维修人", "全厂")
    # 在用批次（有记录的）
    usage = S._lot_usage(snap)
    by_lot: dict[str, list[S.F]] = defaultdict(list)
    lot_events: dict[str, list[str]] = defaultdict(list)
    for e, segs in usage.items():
        for a, b, lot, vid in segs:
            lot_events[lot].append(vid)
            by_lot[lot] += [f for f in fails if f.equipment == e and a <= f.t < b]
    for c in _level_cells("material_lot", by_lot, "在用批次", "有批次记录的设备"):
        c.events = lot_events[c.cause_key][:3]
        cells.append(c)
    # 事件后 2 小时（按日历时间比例估计「应有」次数）
    span = max(1, snap.t_end - t_lo)
    ev_groups: dict[tuple[str, str], list[tuple[int, str, str]]] = defaultdict(list)
    for ev in snap.events:
        t = snap.minutes(ev["ts"])
        if t < t_lo - 120:
            continue
        if ev["kind"] == "utility_alarm" and ev.get("asset") in fac.assets:
            ev_groups[("utility", ev["asset"])].append((t, ev["id"], ev["asset"]))
        elif ev["kind"] == "changeover" and ev.get("asset") in fac.equipment:
            ev_groups[("changeover", "changeover")].append((t, ev["id"], ev["asset"]))
        elif ev["kind"] == "param_change" and ev.get("asset") in fac.equipment and ev["attrs"].get("param_id"):
            ev_groups[("process_change", ev["attrs"]["param_id"])].append((t, ev["id"], ev["asset"]))
    for (ctype, key), evs in ev_groups.items():
        if ctype == "utility":
            eqs = fac.expand_scope(fac.assets[key]["serves"])
            ivs = S._merge([(t, t + 120) for t, _, _ in evs])
            hit = [f for f in fails if f.equipment in eqs and any(a < f.t <= b for a, b in ivs)]
            frac = sum(min(b, snap.t_end) - max(a, t_lo) for a, b in ivs if b > t_lo) / span
            base = [f for f in fails if f.equipment in eqs]
            label = f"{key} 报警后 2 小时内"
        elif ctype == "changeover":
            eqs = sorted({a for _, _, a in evs})
            hit, frac_sum, base = [], 0.0, []
            for e in eqs:
                ivs = S._merge([(t, t + 120) for t, _, a in evs if a == e])
                hit += [f for f in fails if f.equipment == e and any(a < f.t <= b for a, b in ivs)]
                frac_sum += sum(min(b, snap.t_end) - max(a, t_lo) for a, b in ivs if b > t_lo) / span
                base += [f for f in fails if f.equipment == e]
            frac = frac_sum / max(1, len(eqs))
            label = "换模后 2 小时内"
        else:
            eqs = sorted({a for _, _, a in evs})
            t0 = min(t for t, _, _ in evs)
            base = [f for f in fails if f.equipment in eqs]
            hit = [f for f in base if f.t >= t0]
            frac = (snap.t_end - max(t0, t_lo)) / span
            label = f"{key} 变更后"
        if not base or frac <= 0 or frac >= 1:
            continue
        exp = len(base) * frac
        cells.append(Cell(ctype, key, sorted({f.equipment for f in hit}) or eqs, len(hit), exp, [f.tid for f in hit],
                          [vid for _, vid, _ in evs][:3],
                          desc=f"近 {WINDOW_DAYS} 天{label}故障 {len(hit)} 次，这些时段占 {100 * frac:.0f}% 的时间，平均分布应约 {exp:.1f} 次"))
    # 环境读数高低（按班次三分位）
    by_var: dict[str, dict[int, tuple[float, str]]] = defaultdict(dict)
    for ev in snap.events:
        if ev["kind"] == "ambient_reading" and ev["attrs"].get("variable"):
            k = snap.minutes(ev["ts"]) // S.SLOT_MIN
            if k * S.SLOT_MIN >= t_lo:
                by_var[ev["attrs"]["variable"]][k] = (float(ev["attrs"]["value"]), ev["id"])
    for var, slots in by_var.items():
        vals = sorted(v for v, _ in slots.values())
        if len(vals) < 9:
            continue
        th = vals[int(len(vals) * 2 / 3)]
        hi_slots = {k for k, (v, _) in slots.items() if v >= th}
        hit = [f for f in fails if (f.t // S.SLOT_MIN) in hi_slots]
        exp = len([f for f in fails if (f.t // S.SLOT_MIN) in slots]) * len(hi_slots) / len(slots)
        cells.append(Cell("environment", var, sorted({f.equipment for f in hit}), len(hit), exp, [f.tid for f in hit],
                          [slots[k][1] for k in sorted(hi_slots)][:3],
                          desc=f"近 {WINDOW_DAYS} 天读数偏高的班次故障 {len(hit)} 次，按班次数平均应约 {exp:.1f} 次"))
    return cells


def b1_proposals(cells: list[Cell], fac: Factory, max_n: int = 3) -> tuple[list[dict], dict[str, dict]]:
    ranked = sorted([c for c in cells if c.count >= 3 and c.excess >= 2], key=lambda c: (-c.excess, -c.count))
    out, stats, seen = [], {}, set()
    for c in ranked:
        k = hyp_key(c.cause_type, c.cause_key)
        if k in seen:
            continue
        seen.add(k)
        sid = f"P{len(out) + 1:02d}"
        stats[sid] = {"scope": c.scope, "p_adj": None}
        ratio = c.count / max(c.expected, 0.1)
        conf = "high" if ratio >= 3 and c.count >= 8 else ("medium" if ratio >= 2 and c.count >= 5 else "low")
        out.append({"cause_type": c.cause_type, "cause_key": c.cause_key,
                    "scope": {"equipment": c.scope, "fault_categories": []}, "statement": c.desc,
                    "evidence_stats": [sid], "evidence_events": c.tickets[:6] + c.events[:3],
                    "confidence": conf, "recommend_check": conf != "low",
                    "check_action": default_action(c.cause_type, c.cause_key, fac)})
        if len(out) >= max_n:
            break
    return out, stats


def run_night(db: DB, *, night_date: str, fac: Factory | None = None, scene_id: str = "", night: int = 0) -> dict:
    fac = fac or load_factory()
    until = until_of(night_date)
    snap = S.Snapshot(db, until, fac)
    cells = pivot_cells(snap, fac)
    proposals, stats = b1_proposals(cells, fac)
    lots = [ev["attrs"]["lot"] for ev in snap.events if ev["kind"] == "material_change" and ev["attrs"].get("lot")]
    checked = check_proposals(proposals, db=db, until=until, fac=fac, stats=stats, known_lots=lots,
                              refuted=set(), gate_by_stats=False)
    record = {"schema_version": "nightrecord/1", "scene_id": scene_id, "system": "b1", "night": night,
              "date": night_date, "hypotheses": [], "raw_citations": checked.raw_citations,
              "raw_citations_valid": checked.raw_citations_valid, "status": "ok", "error": None, "calls": []}
    for rank, h in enumerate(checked.hypotheses, 1):
        row = wf.add_hypothesis(db, night_date=night_date, rank=rank, system="b1", visible_until=until,
                                ts=night_ts(night_date), **h)
        record["hypotheses"].append({"hyp_id": row["id"], "rank": rank, **h})
    return {"record": record, "drops": checked.drops, "n_candidates": len(cells), "n_tests": 0}
