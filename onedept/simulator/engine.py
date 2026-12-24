"""合成车间模拟器（离散时间，10 分钟一格）。

- 场景文件 + 随机种子可复现；每台设备 × 每种故障模式各用一条独立随机流，每格固定消耗一次抽样，
  因此同一场景、同一种子下，整改前的事件完全相同，整改后也尽量共用随机数（便于 E3 对比）。
- 根因通过「因素成立 → 故障率乘数」或「事件后触发概率」作用于指定设备与故障模式；整改把对应根因的
  超额故障率按 residual 缩小，错误整改对根因无效（可带轻微副作用）。
- 输出分两层：truth（只给判题与核查回报用）与 observable（按天喂给产品入口的上报、结案、事件、暴露量）。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import math
import random
from dataclasses import dataclass, field

from ..contracts.models import FAllOf, Scene
from ..factory import Factory, load_factory

SLOT = 10  # 分钟
DAY = 1440
SHIFT_START = {"C": 0, "A": 480, "B": 960}
SHIFT_ORDER = ("C", "A", "B")


def shift_of(minute_of_day: int) -> str:
    if minute_of_day < 480:
        return "C"
    if minute_of_day < 960:
        return "A"
    return "B"


def sub_seed(*parts) -> int:
    h = hashlib.sha256("|".join(str(p) for p in parts).encode()).digest()
    return int.from_bytes(h[:8], "big")


@dataclass
class SimEvent:
    event_key: str          # 模拟器内部编号（不是产品编号）
    kind: str
    asset: str
    t: int                  # 距场景开始的分钟数
    label: str
    attrs: dict
    logged: bool
    stream_id: str | None = None


@dataclass
class SimFailure:
    fkey: str
    equipment: str
    mode_id: str
    category: str
    component: str
    t: int
    downtime: int
    reporter: str
    repairer: str
    caused_by: str | None      # rc_id 或 None
    stopped: bool
    text: str = ""
    report_delay: int = 0
    followup_answer: str | None = None
    omitted_equipment: bool = False
    clue_used: str | None = None
    mentions: list[str] = field(default_factory=list)


@dataclass
class ExposureRow:
    day: int
    shift: str
    equipment: str
    planned_hours: float
    run_hours: float
    output: int
    operator: str | None


@dataclass
class AppliedFix:
    fix_id: str
    t: int


class SimRun:
    def __init__(self, scene: Scene, fac: Factory, seed: int, strength: float, fixes: list[AppliedFix]):
        self.scene = scene
        self.fac = fac
        self.seed = seed
        self.strength = strength
        self.fixes = fixes
        self.failures: list[SimFailure] = []
        self.events: list[SimEvent] = []
        self.exposure: list[ExposureRow] = []
        self.ambient: dict[tuple[str, int, str], float] = {}

    # ---------- 日历 ----------
    def date_of(self, day: int) -> dt.date:
        return self.scene.start_date + dt.timedelta(days=day)

    def ts_of(self, t: int) -> dt.datetime:
        base = dt.datetime.combine(self.scene.start_date, dt.time(0, 0), tzinfo=dt.timezone(dt.timedelta(hours=8)))
        return base + dt.timedelta(minutes=t)

    def observable_day(self, day: int) -> dict:
        """当天可观测数据（按时间排序）。上报与结案分开，结案可能落在次日。"""
        lo, hi = day * DAY, (day + 1) * DAY
        reports = [f for f in self.failures if lo <= f.t + f.report_delay < hi]
        closures = [f for f in self.failures if lo <= f.t + f.downtime < hi]
        events = [e for e in self.events if e.logged and lo <= e.t < hi]
        exposure = [x for x in self.exposure if x.day == day]
        return {"reports": reports, "closures": closures, "events": events, "exposure": exposure}


def simulate(scene: Scene, *, seed: int | None = None, strength: float = 1.0,
             fixes: list[tuple[str, int]] | None = None, days: int | None = None,
             fac: Factory | None = None) -> SimRun:
    """fixes: [(fix_id, 生效分钟)]。strength ∈ [0, 1] 缩放根因效应（演示强度滑块）。"""
    from .text import compose_report  # 避免循环导入

    fac = fac or load_factory()
    seed = scene.seed if seed is None else seed
    n_days = min(days or scene.days, scene.days)
    run = SimRun(scene, fac, seed, strength, [AppliedFix(f, t) for f, t in (fixes or [])])
    fix_by_id = {f.fix_id: f for f in scene.fixes}
    for af in run.fixes:
        if af.fix_id not in fix_by_id:
            raise ValueError(f"未知整改 {af.fix_id}")

    production_eq = [e for e in fac.equipment if fac.equipment[e]["line"] != "UT"]
    utility_eq = [e for e in fac.equipment if fac.equipment[e]["line"] == "UT"]
    prod = scene.production
    fdef = fac.data["default_production"]
    hours_def = dict(fdef["hours"]) if prod.hours is None else dict(prod.hours)
    rest = fdef["rest_weekdays"] if prod.rest_weekdays is None else prod.rest_weekdays

    # ---------- 排班 ----------
    roster_def: dict[tuple[str, str], str] = {}
    for grp in fac.data["default_roster"]["operators"]:
        for e in grp["equipment"]:
            for s in ("A", "B", "C"):
                roster_def[(e, s)] = grp[s]
    tech_def = dict(fac.data["default_roster"]["technicians"])

    def operator_on(e: str, day: int, s: str) -> str:
        op = roster_def.get((e, s))
        for o in scene.roster.overrides:
            if o.role == "operator" and s in o.shifts and o.days[0] <= day <= o.days[1] and e in fac.expand_scope(o.equipment):
                op = o.code
        if op is None:  # 公用设施：由当班维修人上报
            op = technician_on(day, s)
        return op

    def technician_on(day: int, s: str) -> str:
        t = tech_def[s]
        for o in scene.roster.overrides:
            if o.role == "technician" and s in o.shifts and o.days[0] <= day <= o.days[1]:
                t = o.code
        return t

    # ---------- 暴露量（计划） ----------
    jit = random.Random(sub_seed(seed, "jitter"))
    planned: dict[tuple[int, str, str], float] = {}
    for d in range(n_days):
        wd = run.date_of(d).weekday()
        for s in SHIFT_ORDER:
            for e in production_eq:
                h = 0.0 if wd in rest else float(hours_def.get(s, 0.0))
                for o in prod.overrides:
                    if s in o.shifts and o.days[0] <= d <= o.days[1] and e in fac.expand_scope(o.equipment):
                        h = o.hours if o.hours is not None else h * o.factor
                if h > 0 and prod.jitter > 0:
                    h = h * (1 + jit.uniform(-prod.jitter, prod.jitter))
                planned[(d, s, e)] = round(max(0.0, min(8.0, h)), 2)
            for u in utility_eq:
                served = [x for x in fac.assets[u]["serves"] if x != "*"] or production_eq
                planned[(d, s, u)] = max(planned[(d, s, x)] for x in served)

    def running(e: str, t: int) -> bool:
        d, m = divmod(t, DAY)
        s = shift_of(m)
        h = planned.get((d, s, e), 0.0)
        return (m - SHIFT_START[s]) < h * 60

    # ---------- 环境读数 ----------
    for amb in scene.ambient:
        r = random.Random(sub_seed(seed, "ambient", amb.variable))
        for d in range(n_days):
            for s in SHIFT_ORDER:
                v = amb.start + amb.trend_per_day * d + amb.shift_offsets.get(s, 0.0) + r.gauss(0, amb.noise)
                run.ambient[(amb.variable, d, s)] = round(v, 1)
                if amb.logged:
                    run.events.append(SimEvent(f"amb-{amb.variable}-{d}-{s}", "ambient_reading", "WS",
                                               d * DAY + SHIFT_START[s] + 5, "车间温度" if amb.variable == "temperature" else "车间湿度",
                                               {"variable": amb.variable, "value": run.ambient[(amb.variable, d, s)]}, True))

    # ---------- 事件流 ----------
    stream_events: dict[str, list[SimEvent]] = {}
    for st in scene.streams:
        r = random.Random(sub_seed(seed, "stream", st.stream_id))
        evs: list[SimEvent] = []
        if st.kind == "utility_alarm":
            assets = list(st.assets)
        else:
            assets = fac.expand_scope(st.assets)
        lo, hi = st.days[0], min(st.days[1], n_days - 1)
        if st.rate is not None:
            for d in range(lo, hi + 1):
                for s in SHIFT_ORDER:
                    for a in assets:
                        h = planned.get((d, s, a), 0.0) if a in fac.equipment else max(
                            [planned.get((d, s, x), 0.0) for x in production_eq])
                        lam = st.rate.per_hour.get(s, 0.0) * h
                        k = _poisson(r, lam)
                        for _ in range(k):
                            m = SHIFT_START[s] + int(r.uniform(0, max(h, 0.01) * 60))
                            evs.append(SimEvent("", st.kind, a, d * DAY + m, st.label, {}, st.logged, st.stream_id))
        elif st.schedule:
            for ev in st.schedule:
                if ev.day > n_days - 1:
                    continue
                m = SHIFT_START[ev.shift] + (ev.minute if ev.minute is not None else int(r.uniform(0, 420)))
                for a in assets:
                    evs.append(SimEvent("", st.kind, a, ev.day * DAY + m, st.label, dict(ev.attrs), st.logged, st.stream_id))
        else:  # interval_days（保养）
            for a in assets:
                off = (sub_seed(seed, "pm-offset", st.stream_id, a) % 1000) / 1000.0
                tday = lo + off * st.interval_days
                while tday <= hi + 0.999:
                    d = int(tday)
                    if d > hi:
                        break
                    m = SHIFT_START["A"] + 30 + int(r.uniform(0, 300))
                    evs.append(SimEvent("", st.kind, a, d * DAY + m, st.label, {}, st.logged, st.stream_id))
                    tday += st.interval_days
        for ev in evs:
            if st.kind in ("pm_service",):
                ev.attrs.setdefault("component", st.component)
                ev.attrs.setdefault("technician", technician_on(ev.t // DAY, shift_of(ev.t % DAY)))
            if st.kind == "param_change":
                ev.attrs.setdefault("param_id", st.component)
        evs.sort(key=lambda x: (x.t, x.asset))
        for i, ev in enumerate(evs):
            ev.event_key = f"{st.stream_id}#{i}"
        stream_events[st.stream_id] = evs
        run.events.extend(evs)

    # 批次切换事件
    for lot in scene.materials:
        for rng in lot.days:
            if rng[0] > n_days - 1:
                continue
            for e in fac.expand_scope(lot.equipment):
                run.events.append(SimEvent(f"lot-{lot.lot}-{e}-{rng[0]}", "material_change", e,
                                           rng[0] * DAY + SHIFT_START["A"] + 20, f"{lot.material}换批",
                                           {"lot": lot.lot, "material": lot.material}, lot.logged))
    run.events.sort(key=lambda x: (x.t, x.kind, x.asset))

    def lot_in_use(lot_id: str, e: str, d: int) -> bool:
        for lot in scene.materials:
            if lot.lot == lot_id and e in fac.expand_scope(lot.equipment):
                return any(r_[0] <= d <= r_[1] for r_ in lot.days)
        return False

    # 事件时间索引（按 stream）
    stream_times: dict[str, list[tuple[int, str]]] = {k: [(e.t, e.asset) for e in v] for k, v in stream_events.items()}

    def recent_event(stream: str, t: int, window: int, e: str, same_asset: bool) -> bool:
        for (te, a) in reversed(stream_times.get(stream, [])):
            if te > t:
                continue
            if t - te > window:
                break
            if not same_asset or a == e:
                return True
        return False

    last_service: dict[tuple[str, str], int] = {}
    pm_by_stream: dict[str, dict[str, list[int]]] = {}
    for sid, evs in stream_events.items():
        st = next(s for s in scene.streams if s.stream_id == sid)
        if st.kind == "pm_service":
            per: dict[str, list[int]] = {}
            for ev in evs:
                per.setdefault(ev.asset, []).append(ev.t)
            pm_by_stream[sid] = per

    def days_since_service(stream: str, e: str, t: int) -> float:
        st = next(s for s in scene.streams if s.stream_id == stream)
        times = [x for x in pm_by_stream.get(stream, {}).get(e, []) if x <= t]
        if times:
            return (t - times[-1]) / DAY
        off = (sub_seed(seed, "pm-offset", stream, e) % 1000) / 1000.0
        # 场景开始前最近一次保养：距第 0 天 (1-off)*interval 天
        return t / DAY + (1 - off) * (st.interval_days or 30)

    last_repair: dict[str, tuple[int, str]] = {}

    def factor_true(f, e: str, t: int) -> bool:
        d, m = divmod(t, DAY)
        s = shift_of(m)
        k = f.kind
        if k == "always":
            return True
        if k == "shift":
            return s in f.shifts
        if k == "operator_on_duty":
            return operator_on(e, d, s) == f.operator
        if k == "technician_recent_repair":
            lr = last_repair.get(e)
            return bool(lr and lr[1] == f.technician and 0 <= t - lr[0] <= f.within_hours * 60)
        if k == "lot_in_use":
            return lot_in_use(f.lot, e, d)
        if k == "after_event":
            return recent_event(f.stream, t, f.within_minutes, e, f.same_asset)
        if k == "ambient":
            v = run.ambient.get((f.variable, d, s))
            if v is None:
                return False
            return v > f.above if f.above is not None else v < f.below
        if k == "service_overdue":
            return days_since_service(f.stream, e, t) > f.days_above
        if k == "all_of":
            return all(factor_true(g, e, t) for g in f.factors)
        raise ValueError(k)

    # ---------- 整改作用 ----------
    def rc_scale(rc_id: str, t: int) -> float:
        """根因超额效应的剩余比例（1 = 未整改）。"""
        sc = 1.0
        for af in run.fixes:
            fx = fix_by_id[af.fix_id]
            if t >= af.t and rc_id in fx.targets:
                sc = min(sc, fx.residual)
        return sc

    def base_factor(e: str, mode_id: str, t: int) -> float:
        f = 1.0
        for af in run.fixes:
            fx = fix_by_id[af.fix_id]
            if t >= af.t and fx.side_effect and mode_id in fx.side_effect.modes and e in fac.expand_scope(fx.side_effect.equipment):
                f *= fx.side_effect.factor
        return f

    rc_eq = {rc.rc_id: set(fac.expand_scope(rc.effect.equipment)) for rc in scene.root_causes}
    mult_rcs = [rc for rc in scene.root_causes if rc.effect.multiplier is not None]
    trig_rcs = [rc for rc in scene.root_causes if rc.effect.trigger_prob is not None]

    # 触发型根因：预先按事件生成「待发故障」
    pending: list[tuple[int, str, str, str]] = []  # (t, equipment, mode_id, rc_id)
    for rc in trig_rcs:
        r = random.Random(sub_seed(seed, "trigger", rc.rc_id))
        f = rc.factor
        for (te, a) in stream_times.get(f.stream, []):
            d = te // DAY
            if not (rc.active_days[0] <= d <= rc.active_days[1]) or d >= n_days:
                continue
            for e in sorted(rc_eq[rc.rc_id]):
                if f.same_asset and a != e:
                    continue
                u1, u2, u3 = r.random(), r.random(), r.random()
                p = rc.effect.trigger_prob * strength * rc_scale(rc.rc_id, te)
                if u1 < p:
                    modes = [m for m in rc.effect.modes if fac.modes[m].equipment_type == fac.equipment[e]["type"]]
                    if not modes:
                        continue
                    mid = modes[int(u2 * len(modes)) % len(modes)]
                    tt = te + 1 + int(u3 * max(1, f.within_minutes - 1))
                    pending.append((tt, e, mid, rc.rc_id))
    pending.sort()

    # ---------- 主循环 ----------
    eq_modes = {e: fac.modes_for_equipment(e) for e in fac.equipment}
    streams_rng = {(e, m.mode_id): random.Random(sub_seed(seed, "fail", e, m.mode_id)) for e in fac.equipment for m in eq_modes[e]}
    attr_rng = random.Random(sub_seed(seed, "attr"))
    dt_rng = random.Random(sub_seed(seed, "downtime"))
    down_until: dict[str, int] = {e: -1 for e in fac.equipment}
    pend_i = 0
    total_slots = n_days * DAY // SLOT
    fcount = 0

    def record_failure(e: str, mode_id: str, t: int, caused_by: str | None):
        nonlocal fcount
        mode = fac.modes[mode_id]
        sigma = math.log(max(mode.downtime_p90, mode.downtime_median + 1) / mode.downtime_median) / 1.2816
        dur = int(round(mode.downtime_median * math.exp(sigma * dt_rng.gauss(0, 1))))
        dur = max(5, min(600, dur))
        d, m = divmod(t, DAY)
        s = shift_of(m)
        stopped = dt_rng.random() < (0.25 if mode.category == "quality" else 0.75)
        fcount += 1
        fl = SimFailure(fkey=f"F{fcount:05d}", equipment=e, mode_id=mode_id, category=mode.category,
                        component=mode.component, t=t, downtime=dur, reporter=operator_on(e, d, s),
                        repairer=technician_on(d, s), caused_by=caused_by, stopped=stopped,
                        report_delay=int(dt_rng.uniform(1, 15)))
        run.failures.append(fl)
        down_until[e] = t + dur
        last_repair[e] = (t + dur, fl.repairer)

    for slot in range(total_slots):
        t = slot * SLOT
        d = t // DAY
        # 先处理落在本格的触发型故障
        while pend_i < len(pending) and pending[pend_i][0] < t + SLOT:
            tt, e, mid, rcid = pending[pend_i]
            pend_i += 1
            if running(e, tt) and tt >= down_until[e]:
                record_failure(e, mid, tt, rcid)
        for e in fac.equipment:
            is_run = running(e, t) and t >= down_until[e]
            for mode in eq_modes[e]:
                u = streams_rng[(e, mode.mode_id)].random()
                if not is_run:
                    continue
                base = mode.base_rate_per_kh / 1000.0 / 60.0 * SLOT * base_factor(e, mode.mode_id, t)
                excess_parts: list[tuple[str, float]] = []
                mult = 1.0
                for rc in mult_rcs:
                    if e not in rc_eq[rc.rc_id] or mode.mode_id not in rc.effect.modes:
                        continue
                    if not (rc.active_days[0] <= d <= rc.active_days[1]):
                        continue
                    if not factor_true(rc.factor, e, t):
                        continue
                    m_eff = 1 + (rc.effect.multiplier - 1) * strength * rc_scale(rc.rc_id, t)
                    excess_parts.append((rc.rc_id, m_eff))
                    mult *= m_eff
                p = base * mult
                if u < p:
                    caused = None
                    if excess_parts and attr_rng.random() >= 1.0 / mult:
                        # 超额部分按各根因 (乘数 - 1) 的比例归因
                        w = [me - 1 for _, me in excess_parts]
                        x = attr_rng.random() * sum(w)
                        for (rcid, _), wi in zip(excess_parts, w):
                            caused = rcid
                            if x < wi:
                                break
                            x -= wi
                    record_failure(e, mode.mode_id, t + int(u / max(p, 1e-12) * SLOT), caused)
                    is_run = False  # 一格内一台设备最多一次故障；其余模式照常消耗随机数

    # ---------- 实际运行小时（扣除停机） ----------
    for d in range(n_days):
        for s in SHIFT_ORDER:
            for e in fac.equipment:
                h = planned.get((d, s, e), 0.0)
                lo = d * DAY + SHIFT_START[s]
                hi = lo + int(h * 60)
                lost = 0
                for f in run.failures:
                    if f.equipment == e and f.t < hi and f.t + f.downtime > lo:
                        lost += min(hi, f.t + f.downtime) - max(lo, f.t)
                rh = round(max(0.0, h - lost / 60.0), 2)
                otype = fac.types[fac.equipment[e]["type"]]
                run.exposure.append(ExposureRow(d, s, e, h, rh, int(rh * otype["output_per_run_hour"]),
                                                operator_on(e, d, s) if (scene.roster.logged and fac.equipment[e]["line"] != "UT") else None))

    # ---------- 上报文本 ----------
    for f in run.failures:
        compose_report(run, f)
    return run


def _poisson(r: random.Random, lam: float) -> int:
    if lam <= 0:
        return 0
    L, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= r.random()
        if p <= L:
            return k
        k += 1
