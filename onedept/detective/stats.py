"""侦探的统计引擎：代码先算事实。

每晚从时间线读出截至当晚的记录（异常单、事件、暴露量），在最近窗口内对每个「因素水平 × 故障分组」
做按暴露量（运行小时）归一的对比：观察到的故障数 vs 按暴露量份额应有的故障数，精确二项检验（上尾），
再按当晚检验总数做 Bonferroni 校正。每个候选带编号（S01…）、引用的异常单与事件编号、可复算的数字。

因素维度（只用产品里看得见的记录）：班次、当班操作人、维修后复发（按维修人）、来料批次、公用设施报警后窗口、
换模后窗口、参数变更前后、保养间隔（距上次保养天数）、环境读数高低、口语线索聚类（含批次号、人名等实体）。
具体维度清单不对场景编写者公开。
"""
from __future__ import annotations

import datetime as dt
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from ..factory import Factory, load_factory, normalize_alias
from ..timeline import store
from ..timeline.db import CST, DB

SLOT_MIN = 480  # 一个班 8 小时
SLOT_SHIFT = ("C", "A", "B")  # 一天内第 0/1/2 个班
LOT_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{0,6}\d{0,4}-?\d{3,6}[A-Za-z]?)(?![A-Za-z0-9])")
MATERIAL_WORDS = ("料", "批", "粒料", "焊丝", "刀片", "冷却液", "切削液", "备件", "来料", "原料")


def binom_sf(k: int, n: int, p: float) -> float:
    """P(X ≥ k)，X ~ Binomial(n, p)，对数空间逐项求和（小 p 值不丢精度）。"""
    if k <= 0:
        return 1.0
    if k > n:
        return 0.0
    p = min(max(p, 1e-15), 1 - 1e-15)
    lp, lq = math.log(p), math.log(1 - p)
    terms = [math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * lp + (n - i) * lq
             for i in range(k, n + 1)]
    m = max(terms)
    return min(1.0, math.exp(m) * sum(math.exp(t - m) for t in terms))


@dataclass
class F:
    """一次故障（来自异常单）。t 为距基准日 0 点的分钟数。"""
    tid: str
    equipment: str
    category: str | None
    mode: str | None
    t: int
    reported_t: int
    end_t: int | None
    reporter: str | None
    repairer: str | None
    text: str
    clues: list


@dataclass
class Candidate:
    sid: str
    dim: str
    cause_type: str
    cause_key: str
    scope: list[str]
    categories: list[str]
    observed: int
    expected: float
    rr: float
    p: float
    p_adj: float = 1.0
    in_exposure: float = 0.0
    total_exposure: float = 0.0
    n_group: int = 0
    tickets: list[str] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    desc: str = ""
    min_p: float = 1.0             # 该检验可能达到的最小 p 值（Tarone 校正用）
    interpreted: bool = True       # 口语线索聚类没有实体时为 False（只交给模型解读）
    samples: list[str] = field(default_factory=list)

    def public(self) -> dict:
        return {"sid": self.sid, "dim": self.dim, "cause_type": self.cause_type, "cause_key": self.cause_key,
                "scope": self.scope, "categories": self.categories, "observed": self.observed,
                "expected": round(self.expected, 2), "rate_ratio": round(self.rr, 2) if self.rr != float("inf") else None,
                "p": float(f"{self.p:.3g}"), "p_adj": float(f"{self.p_adj:.3g}"),
                "in_exposure_h": round(self.in_exposure, 1), "total_exposure_h": round(self.total_exposure, 1),
                "n_group": self.n_group, "tickets": self.tickets[:12], "events": self.events[:8],
                "desc": self.desc, "interpreted": self.interpreted, "samples": self.samples[:4]}


class Snapshot:
    """截至某晚（until，不含）的可观测记录，预处理成数组便于计算。"""

    def __init__(self, db: DB, until_iso: str, fac: Factory | None = None, window_days: int = 21):
        self.fac = fac or load_factory()
        self.until_iso = until_iso
        self.tickets = store.list_tickets(db, until=until_iso)
        self.events = store.list_events(db, until=until_iso)
        until_date = until_iso[:10]
        self.exposure = store.list_exposure(db, until_date=until_date)
        dates = [x["date"] for x in self.exposure] + [t["reported_at"][:10] for t in self.tickets]
        self.base = dt.date.fromisoformat(min(dates)) if dates else dt.date.fromisoformat(until_date)
        self.base_dt = dt.datetime.combine(self.base, dt.time(0, 0), tzinfo=CST)
        self.t_end = self.minutes(until_iso)
        self.n_days = max(1, math.ceil(self.t_end / 1440))
        self.window_days = window_days
        self.t_lo = max(0, self.t_end - window_days * 1440)
        n_slots = self.n_days * 3
        self.run: dict[str, list[float]] = {e: [0.0] * n_slots for e in self.fac.equipment}
        self.op: dict[str, list[str | None]] = {e: [None] * n_slots for e in self.fac.equipment}
        for x in self.exposure:
            d = (dt.date.fromisoformat(x["date"]) - self.base).days
            if not 0 <= d < self.n_days or x["equipment"] not in self.run:
                continue
            k = d * 3 + SLOT_SHIFT.index(x["shift"])
            self.run[x["equipment"]][k] = float(x["run_hours"])
            self.op[x["equipment"]][k] = x.get("operator")
        self.fails: list[F] = []
        for t in self.tickets:
            if not t.get("equipment"):
                continue
            etype = self.fac.equipment[t["equipment"]]["type"]
            prefix = next(m.mode_id.split(".")[0] for m in self.fac.modes.values() if m.equipment_type == etype)
            mode = f"{prefix}.{t['component']}" if t.get("component") else None
            start = t.get("started_at") or t["reported_at"]
            self.fails.append(F(
                tid=t["id"], equipment=t["equipment"], category=t.get("fault_category"), mode=mode,
                t=self.minutes(start), reported_t=self.minutes(t["reported_at"]),
                end_t=self.minutes(t["ended_at"]) if t.get("ended_at") else None,
                reporter=t.get("reporter"), repairer=t.get("repairer"), text=t.get("text") or "",
                clues=t.get("clues") or []))
        self.fails.sort(key=lambda f: f.t)
        self.win_fails = [f for f in self.fails if f.t >= self.t_lo]

    def minutes(self, iso: str) -> int:
        return int((dt.datetime.fromisoformat(iso) - self.base_dt).total_seconds() // 60)

    def slot_of(self, t: int) -> int:
        return t // SLOT_MIN

    def run_between(self, e: str, t0: int, t1: int) -> float:
        """设备 e 在 [t0, t1) 内的运行小时。按公开约定（scene-format §2）设备在班次开始时开机、连续运行，
        所以每班的运行时段近似为 [班次开始, 班次开始 + 运行小时)。"""
        t0, t1 = max(t0, 0), min(t1, self.n_days * 1440)
        if t1 <= t0:
            return 0.0
        arr = self.run[e]
        total = 0.0
        s = t0 // SLOT_MIN
        while s * SLOT_MIN < t1 and s < len(arr):
            a = s * SLOT_MIN
            b = a + arr[s] * 60.0
            lo, hi = max(t0, a), min(t1, b)
            if hi > lo:
                total += (hi - lo) / 60.0
            s += 1
        return total

    def window_run(self, e: str) -> float:
        return self.run_between(e, self.t_lo, self.t_end)


# ------------------------------------------------------------------ 分组

def groups(fac: Factory, equipment_pool: list[str] | None = None, cross: bool = True) -> list[tuple[str, list[str], str | None]]:
    """(分组名, 设备列表, 故障大类或 None)。按设备类型整体、类型 × 大类；池里有两类以上设备时，
    另加跨类型的整体与各大类（全厂停电、供气这类跨设备类型的因素靠它）。"""
    out = []
    pool = equipment_pool or list(fac.equipment)
    by_type: dict[str, list[str]] = defaultdict(list)
    for e in pool:
        by_type[fac.equipment[e]["type"]].append(e)
    for t, eqs in by_type.items():
        out.append((f"{fac.types[t]['name']}", eqs, None))
        cats = sorted({m.category for m in fac.modes.values() if m.equipment_type == t})
        for c in cats:
            out.append((f"{fac.types[t]['name']}·{fac.categories[c]['name']}", eqs, c))
    if cross and len(by_type) >= 2:
        name = "全厂" if len(pool) == len(fac.equipment) else "相关设备"
        out.append((name, list(pool), None))
        cats = sorted({m.category for m in fac.modes.values() if m.equipment_type in by_type})
        for c in cats:
            if sum(1 for t in by_type if any(m.category == c and m.equipment_type == t for m in fac.modes.values())) >= 2:
                out.append((f"{name}·{fac.categories[c]['name']}", list(pool), c))
    return out


def _in_group(f: F, eqs: set[str], cat: str | None) -> bool:
    return f.equipment in eqs and (cat is None or f.category == cat)


def _test(cands: list, dim, ctype, ckey, eqs, cat, in_fails: list[F], in_exp: float, tot_exp: float,
          group_fails: list[F], desc: str, events: list[str] | None = None, min_obs: int = 4) -> None:
    """记录一次检验（无论显著与否，都计入检验总数）。"""
    n = len(group_fails)
    O = len(in_fails)
    if n == 0 or tot_exp <= 0 or in_exp <= 0 or in_exp >= tot_exp:
        cands.append(1.0)  # 不可检验，只计数
        return
    share = in_exp / tot_exp
    min_p = share ** n
    cands.append(min_p)  # 先按「做了一次检验」记下最小可达 p；形成候选时再替换
    if O < min_obs:
        return
    expected = n * share
    rr = (O / in_exp) / ((n - O) / (tot_exp - in_exp)) if n > O else float("inf")
    if rr <= 1.0:
        return
    p = binom_sf(O, n, share)
    affected = sorted({f.equipment for f in in_fails})
    cats = sorted({f.category for f in in_fails if f.category}) if cat is None else [cat]
    cands[-1] = Candidate(sid="", dim=dim, cause_type=ctype, cause_key=ckey, scope=affected, categories=cats,
                          observed=O, expected=expected, rr=rr, p=p, in_exposure=in_exp, total_exposure=tot_exp,
                          n_group=n, tickets=[f.tid for f in in_fails], events=events or [],
                          desc=desc.format(O=O, exp=expected, rr=min(rr, 99.0), n=n, share=100 * share), min_p=min_p)


# ------------------------------------------------------------------ 各维度

def dim_shift(s: Snapshot, cands: list) -> None:
    for gname, eqs, cat in groups(s.fac):
        eset = set(eqs)
        gf = [f for f in s.win_fails if _in_group(f, eset, cat)]
        tot = sum(s.window_run(e) for e in eqs)
        for k, code in enumerate(SLOT_SHIFT):
            inf = [f for f in gf if (f.t // SLOT_MIN) % 3 == k]
            ine = sum(sum(s.run[e][i] for i in range(len(s.run[e])) if i % 3 == k and s.t_lo <= i * SLOT_MIN < s.t_end)
                      for e in eqs)
            name = s.fac.shifts[code]["name"]
            _test(cands, "shift", "shift", code, eqs, cat, inf, ine, tot, gf,
                  f"{gname}：{name}故障 {{O}} 次，按{name}运行小时份额 {{share:.0f}}% 应约 {{exp:.1f}} 次，每小时故障率为其他班次的 {{rr:.1f}} 倍")


def dim_operator(s: Snapshot, cands: list) -> None:
    for gname, eqs, cat in groups(s.fac, cross=False):
        eset = set(eqs)
        gf = [f for f in s.win_fails if _in_group(f, eset, cat)]
        if not gf:
            continue
        tot = sum(s.window_run(e) for e in eqs)
        ops = Counter()
        exp_by_op: dict[str, float] = defaultdict(float)
        for e in eqs:
            for i, o in enumerate(s.op[e]):
                if o and s.t_lo <= i * SLOT_MIN < s.t_end:
                    exp_by_op[o] += s.run[e][i]
        if len(exp_by_op) < 2:
            continue
        for o, ine in exp_by_op.items():
            inf = [f for f in gf if s.op[f.equipment][min(f.t // SLOT_MIN, len(s.op[f.equipment]) - 1)] == o]
            _test(cands, "operator", "operator", o, eqs, cat, inf, ine, tot, gf,
                  f"{gname}：{o} 当班时故障 {{O}} 次，按其当班运行小时份额 {{share:.0f}}% 应约 {{exp:.1f}} 次，每小时故障率为他人当班的 {{rr:.1f}} 倍")


def dim_repairer(s: Snapshot, cands: list, within_h: int = 72) -> None:
    """维修后复发：按「最近一次维修是谁做的、且在 within_h 小时内」分段。"""
    seg_exp: dict[tuple[str, str], float] = defaultdict(float)
    seg_fail: dict[str, list[F]] = defaultdict(list)
    for e in s.fac.equipment:
        fs = [f for f in s.fails if f.equipment == e]
        repairs = sorted([(f.end_t, f.repairer) for f in fs if f.end_t is not None and f.repairer and f.end_t < s.t_end])
        if not repairs:
            continue
        for i, (end, who) in enumerate(repairs):
            nxt = repairs[i + 1][0] if i + 1 < len(repairs) else s.t_end
            a, b = max(end, s.t_lo), min(end + within_h * 60, nxt, s.t_end)
            if b > a:
                seg_exp[(e, who)] += s.run_between(e, a, b)
            for f in fs:
                if a <= f.t < b:
                    seg_fail[who].append(f)
    techs = {w for (_, w) in seg_exp}
    if len(techs) < 2:
        return
    # 对照组是「其他维修人修后的同样时段」，不是全部时间：故障本身会扎堆（任何原因都会让「修后不久又坏」变多），
    # 只有某人修后比别人修后更容易再坏，才算维修引入的迹象。
    for gname, eqs, cat in groups(s.fac):
        eset = set(eqs)
        tot = sum(v for (e, _w), v in seg_exp.items() if e in eset)
        gf = [f for w in techs for f in seg_fail[w] if _in_group(f, eset, cat) and f.t >= s.t_lo]
        for w in sorted(techs):
            ine = sum(v for (e, ww), v in seg_exp.items() if ww == w and e in eset)
            inf = [f for f in seg_fail[w] if _in_group(f, eset, cat) and f.t >= s.t_lo]
            _test(cands, "repairer", "maintenance_induced", w, eqs, cat, inf, ine, tot, gf,
                  f"{gname}：{w} 修后 {within_h} 小时内再坏 {{O}} 次；按各维修人修后同样时段的运行小时，{w} 占 "
                  f"{{share:.0f}}%，应约 {{exp:.1f}} 次（{{rr:.1f}} 倍）")


def _lot_usage(s: Snapshot) -> dict[str, list[tuple[int, int, str, str]]]:
    """设备 → [(开始分钟, 结束分钟, 批次, 事件编号)]，来自 material_change 结构化事件。"""
    by_e: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
    for ev in s.events:
        if ev["kind"] == "material_change" and ev.get("asset") in s.fac.equipment and ev["attrs"].get("lot"):
            by_e[ev["asset"]].append((s.minutes(ev["ts"]), ev["attrs"]["lot"], ev["id"]))
    out = {}
    for e, lst in by_e.items():
        lst.sort()
        segs = []
        for i, (t, lot, vid) in enumerate(lst):
            end = lst[i + 1][0] if i + 1 < len(lst) else s.t_end
            segs.append((t, end, lot, vid))
        out[e] = segs
    return out


def dim_lot(s: Snapshot, cands: list) -> None:
    usage = _lot_usage(s)
    if not usage:
        return
    lots = sorted({seg[2] for segs in usage.values() for seg in segs})
    if len(lots) < 2:
        return
    for gname, eqs, cat in groups(s.fac, [e for e in usage]):
        eset = set(eqs)
        gf = [f for f in s.win_fails if _in_group(f, eset, cat)]
        # 只在有批次记录的时段里比较
        tracked = [(e, a, b, lot, vid) for e in eqs for (a, b, lot, vid) in usage.get(e, [])]
        tot = sum(s.run_between(e, max(a, s.t_lo), b) for e, a, b, _, _ in tracked)
        gf = [f for f in gf if any(e == f.equipment and a <= f.t < b for e, a, b, _, _ in tracked)]
        for lot in lots:
            segs = [(e, a, b, vid) for e, a, b, l, vid in tracked if l == lot]
            if not segs:
                continue
            ine = sum(s.run_between(e, max(a, s.t_lo), b) for e, a, b, _ in segs)
            inf = [f for f in gf if any(e == f.equipment and a <= f.t < b for e, a, b, _ in segs)]
            _test(cands, "lot", "material_lot", lot, eqs, cat, inf, ine, tot, gf,
                  f"{gname}：使用批次 {lot} 期间故障 {{O}} 次，按其使用时段运行小时份额 {{share:.0f}}% 应约 {{exp:.1f}} 次（{{rr:.1f}} 倍）",
                  events=[vid for *_, vid in segs])


def dim_after_event(s: Snapshot, cands: list) -> None:
    """公用设施报警后窗口（作用于其服务设备）；换模后窗口（作用于本设备）。"""
    fac = s.fac
    # 公用设施报警：按（设施, 标签）分组
    alarms: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
    changeovers: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for ev in s.events:
        t = s.minutes(ev["ts"])
        if t < s.t_lo - 240:
            continue
        if ev["kind"] == "utility_alarm" and ev.get("asset") in fac.assets:
            alarms[(ev["asset"], ev["label"])].append((t, ev["id"]))
        elif ev["kind"] == "changeover" and ev.get("asset") in fac.equipment:
            changeovers[ev["asset"]].append((t, ev["id"]))
    for (asset, label), evs in alarms.items():
        served = fac.expand_scope(fac.assets[asset]["serves"])
        for W in (30, 60, 120):
            win = W + 15  # 上报延迟容差
            for gname, eqs, cat in groups(fac, served):
                eset = set(eqs)
                gf = [f for f in s.win_fails if _in_group(f, eset, cat)]
                tot = sum(s.window_run(e) for e in eqs)
                ine = 0.0
                # 合并重叠窗口，避免重复计暴露
                ivs = _merge([(t, t + win) for t, _ in evs])
                for e in eqs:
                    for a, b in ivs:
                        ine += s.run_between(e, max(a, s.t_lo), min(b, s.t_end))
                inf = [f for f in gf if any(a < f.t <= b for a, b in ivs)]
                used = sorted({vid for t, vid in evs if any(t < f.t <= t + win for f in inf)})
                _test(cands, f"after_alarm_{W}", "utility", asset, eqs, cat, inf, ine, tot, gf,
                      f"{gname}：{asset}「{label}」后 {W} 分钟内故障 {{O}} 次，这些时段只占运行小时 {{share:.1f}}%，应约 {{exp:.1f}} 次（{{rr:.1f}} 倍）",
                      events=used)
    for W in (120, 480):
        eqs_all = sorted(changeovers)
        if not eqs_all:
            break
        for gname, eqs, cat in groups(fac, eqs_all):
            eset = set(eqs)
            gf = [f for f in s.win_fails if _in_group(f, eset, cat)]
            tot = sum(s.window_run(e) for e in eqs)
            ine, inf, used = 0.0, [], set()
            for e in eqs:
                ivs = _merge([(t, t + W) for t, _ in changeovers[e]])
                ine += sum(s.run_between(e, max(a, s.t_lo), min(b, s.t_end)) for a, b in ivs)
                for f in gf:
                    if f.equipment == e and any(a < f.t <= b for a, b in ivs):
                        inf.append(f)
                        used.update(vid for t, vid in changeovers[e] if t < f.t <= t + W)
            _test(cands, f"after_changeover_{W}", "changeover", "changeover", eqs, cat, inf, ine, tot, gf,
                  f"{gname}：换模后 {W // 60} 小时内故障 {{O}} 次，这些时段只占运行小时 {{share:.1f}}%，应约 {{exp:.1f}} 次（{{rr:.1f}} 倍）",
                  events=sorted(used))


def dim_param_change(s: Snapshot, cands: list) -> None:
    by_e: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
    for ev in s.events:
        if ev["kind"] == "param_change" and ev.get("asset") in s.fac.equipment:
            by_e[ev["asset"]].append((s.minutes(ev["ts"]), ev["attrs"].get("param_id") or "", ev["id"]))
    for e, lst in by_e.items():
        for t, pid, vid in lst:
            if not pid:
                continue
            lo = max(0, t - 21 * 1440)
            fs = [f for f in s.fails if f.equipment == e and lo <= f.t < s.t_end]
            for cat in [None] + sorted({f.category for f in fs if f.category}):
                gf = [f for f in fs if cat is None or f.category == cat]
                tot = s.run_between(e, lo, s.t_end)
                ine = s.run_between(e, t, s.t_end)
                inf = [f for f in gf if f.t >= t]
                pname = s.fac.params.get(pid, {}).get("name", pid)
                _test(cands, "param_change", "process_change", pid, [e], cat, inf, ine, tot, gf,
                      f"{e}：{pname}变更后故障 {{O}} 次，按变更后运行小时份额 {{share:.0f}}% 应约 {{exp:.1f}} 次（{{rr:.1f}} 倍）",
                      events=[vid])


def dim_service(s: Snapshot, cands: list) -> None:
    """距上次保养天数：保养周期后段与前段的故障率对比（同一部件对应的故障模式，以及做该保养的设备各故障大类）。"""
    pm: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
    for ev in s.events:
        if ev["kind"] == "pm_service" and ev.get("asset") in s.fac.equipment and ev["attrs"].get("component"):
            pm[(ev["asset"], ev["attrs"]["component"])].append((s.minutes(ev["ts"]), ev["id"]))
    by_mode: dict[str, list[tuple[str, list[tuple[int, str]]]]] = defaultdict(list)
    for (e, comp), lst in pm.items():
        m = s.fac.modes.get(comp) if comp in s.fac.modes else s.fac.mode_for(e, comp)
        if m:
            by_mode[m.mode_id].append((e, sorted(lst)))
    for mode_id, items in by_mode.items():
        intervals = [b[0] - a[0] for _, lst in items for a, b in zip(lst, lst[1:])]
        if not intervals:
            continue
        med = sorted(intervals)[len(intervals) // 2]
        eqs = [e for e, _ in items]
        mode = s.fac.modes[mode_id]
        targets = [(f"{mode_id}", lambda f: f.mode == mode_id, mode.category)]
        for gname, geqs, cat in groups(s.fac, eqs, cross=False):
            targets.append((gname, (lambda c: (lambda f: c is None or f.category == c))(cat), cat))
        for frac in (0.5, 0.7):
            cut = med * frac
            segs = []
            for e, lst in items:
                for i, (t, vid) in enumerate(lst):
                    end = lst[i + 1][0] if i + 1 < len(lst) else s.t_end
                    a, b = max(t, s.t_lo), min(end, s.t_end)
                    if b > a:
                        segs.append((e, t, a, b, vid))
            tot = sum(s.run_between(e, a, b) for e, t, a, b, _ in segs)
            late_exp = sum(s.run_between(e, max(a, t + int(cut)), b) for e, t, a, b, _ in segs)
            for tname, sel, cat in targets:
                gf, late, used = [], [], set()
                for e, t, a, b, vid in segs:
                    for f in s.win_fails:
                        if f.equipment == e and a <= f.t < b and sel(f):
                            gf.append(f)
                            if f.t >= t + cut:
                                late.append(f)
                                used.add(vid)
                _test(cands, "service", "maintenance_interval", mode_id, eqs, cat, late, late_exp, tot, gf,
                      f"{tname}：距上次{mode.component_name}保养超过 {cut / 1440:.1f} 天后故障 {{O}} 次，"
                      f"按这些时段运行小时份额 {{share:.0f}}% 应约 {{exp:.1f}} 次（{{rr:.1f}} 倍）",
                      events=sorted(used))


def dim_ambient(s: Snapshot, cands: list) -> None:
    readings: dict[str, dict[int, tuple[float, str]]] = defaultdict(dict)
    for ev in s.events:
        if ev["kind"] == "ambient_reading" and ev["attrs"].get("variable"):
            k = s.minutes(ev["ts"]) // SLOT_MIN
            readings[ev["attrs"]["variable"]][k] = (float(ev["attrs"]["value"]), ev["id"])
    for var, by_slot in readings.items():
        vals = sorted(v for k, (v, _) in by_slot.items() if s.t_lo <= k * SLOT_MIN < s.t_end)
        if len(vals) < 9:
            continue
        hi_th, lo_th = vals[int(len(vals) * 2 / 3)], vals[int(len(vals) / 3)]
        name = "温度" if var == "temperature" else "湿度"
        for side, th in (("高", hi_th), ("低", lo_th)):
            slots = {k for k, (v, _) in by_slot.items() if (v >= th if side == "高" else v <= th)
                     and s.t_lo <= k * SLOT_MIN < s.t_end}
            ev_ids = [by_slot[k][1] for k in sorted(slots)]
            for gname, eqs, cat in groups(s.fac):
                eset = set(eqs)
                gf = [f for f in s.win_fails if _in_group(f, eset, cat) and (f.t // SLOT_MIN) in by_slot]
                tot = sum(s.run[e][k] for e in eqs for k in by_slot if s.t_lo <= k * SLOT_MIN < s.t_end and k < len(s.run[e]))
                ine = sum(s.run[e][k] for e in eqs for k in slots if k < len(s.run[e]))
                inf = [f for f in gf if (f.t // SLOT_MIN) in slots]
                _test(cands, f"ambient_{side}", "environment", var, eqs, cat, inf, ine, tot, gf,
                      f"{gname}：车间{name}偏{side}（{'≥' if side == '高' else '≤'}{th}）的班次故障 {{O}} 次，按这些班次运行小时份额 {{share:.0f}}% 应约 {{exp:.1f}} 次（{{rr:.1f}} 倍）",
                      events=ev_ids[:8])


# ------------------------------------------------------------------ 口语线索

UTILITY_WORDS = {"air": ("空压机", "气压", "供气", "气管", "气泵", "气源", "压缩空气"),
                 "cooling_water": ("冷却水", "冷水机", "水温", "冷却塔"),
                 "power": ("停电", "电压", "跳电", "灯闪", "跳了一下电", "电源", "配电")}
ENV_WORDS = {"temperature": ("热", "冷", "升温", "降温", "温度", "气温"),
             "humidity": ("潮", "湿", "结露", "下雨", "水汽")}


def _clue_tokens(f: F, fac: Factory) -> list[tuple[str, str, str]]:
    """(类别, 归一取值, 原文) — 来自上报时抽取的线索，加上文本里的批次号样式。"""
    out = []
    for c in f.clues:
        kind = c.get("kind") or "other"
        if kind == "symptom":
            continue
        v = str(c.get("value") or c.get("text") or "").strip()
        if not v:
            continue
        if kind == "person" and fac.operators.get(v.upper(), {}).get("role") == "equipment_officer":
            continue  # 「设备员，……」是称呼对方，不是线索
        out.append((kind, normalize_alias(v), c.get("text") or v))
    eq_norm = {normalize_alias(a) for e in fac.equipment.values() for a in e["aliases"]}
    for m in LOT_RE.finditer(f.text):
        tok = m.group(1)
        if not re.search(r"\d{3,}", tok):
            continue
        if normalize_alias(tok) in eq_norm or re.match(r"^(OP|MT|EQ)\d", tok.upper()):
            continue
        out.append(("material", normalize_alias(tok), tok))
    return out


def interpret_clue(kind: str, value: str, fac: Factory, scope: list[str] | None = None) -> tuple[str, str] | None:
    """有实体的线索给出（类型, 规范取值）；含糊的（如只说「空压机」而范围对应两台）返回 None，交给模型解读。"""
    v = normalize_alias(value)
    m = re.match(r"^(OP\d{2}|MT\d{2})$", v)
    if m and m.group(1) in fac.operators:
        role = fac.operators[m.group(1)]["role"]
        return ("operator" if role == "operator" else "maintenance_induced", m.group(1))
    for a in fac.assets.values():
        if normalize_alias(a["id"]) == v or normalize_alias(a["name"]) == v:
            return ("utility", a["id"])
    if kind == "material" and re.search(r"\d{3,}", v):
        return ("material_lot", value)
    for pid, p in fac.params.items():
        if p["name"] in value:
            return ("process_change", pid)
    if any(w in value for w in ("换模", "换型", "首件")):
        return ("changeover", "changeover")
    if kind in ("utility", "other"):
        for ukind, words in UTILITY_WORDS.items():
            if any(w in value for w in words):
                sc = set(scope or [])
                cand = [a["id"] for a in fac.assets.values() if a["kind"] == ukind and
                        (not sc or sc <= set(fac.expand_scope(a["serves"])))]
                if len(cand) == 1:
                    return ("utility", cand[0])
                return None
    if kind == "environment":
        hits = [var for var, words in ENV_WORDS.items() if any(w in value for w in words)]
        if len(hits) == 1:
            return ("environment", hits[0])
    return None


def _bigrams(s: str) -> set[str]:
    return {s[i:i + 2] for i in range(len(s) - 1)} or {s}


@dataclass
class ClueCluster:
    kind: str
    value: str
    raw: str
    items: list[tuple[F, str]]


def cluster_clues(s: Snapshot) -> list[ClueCluster]:
    """同类线索按归一取值聚类；措辞相近（字二元组 Jaccard ≥ 0.5）的合并。用全部历史（截至当晚）。"""
    exact: dict[tuple[str, str], list[tuple[F, str]]] = defaultdict(list)
    for f in s.fails:
        seen = set()
        for kind, v, raw in _clue_tokens(f, s.fac):
            if (kind, v) in seen or not v:
                continue
            seen.add((kind, v))
            exact[(kind, v)].append((f, raw))
    clusters: list[ClueCluster] = []
    for (kind, v), items in sorted(exact.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        bg = _bigrams(v)
        target = None
        for c in clusters:
            if c.kind != kind:
                continue
            cb = _bigrams(c.value)
            if len(bg & cb) / max(1, len(bg | cb)) >= 0.5:
                target = c
                break
        if target is None:
            raw = Counter(r for _, r in items).most_common(1)[0][0]
            clusters.append(ClueCluster(kind, v, raw, list(items)))
        else:
            have = {f.tid for f, _ in target.items}
            target.items += [(f, r) for f, r in items if f.tid not in have]
    for c in clusters:
        c.items.sort(key=lambda fr: fr[0].t)
    return clusters


def _entity_clue(c: ClueCluster, fac: Factory) -> bool:
    """人名代号、批次号这类实体线索（不会来自症状说法）。"""
    if c.kind == "person":
        return bool(re.match(r"^(OP|MT)\d{2}$", c.value))
    return c.kind == "material" and bool(re.search(r"\d{3,}", c.value))


def dim_clues(s: Snapshot, cands: list) -> None:
    """口语线索两种检验：
    1) 时间：某条线索出现以后，提到它的那几台设备（整体及线索单里最多的故障大类）每运行小时故障率是否上升
       （与出现前最多 21 天比）——症状说法里自带的词从一开始就在，不会通过这项；
    2) 集中（只对人名代号、批次号这类实体线索）：提到它的单是否集中在某类设备上，超出该类设备在全部单里的占比。
    """
    fac = s.fac
    n_win = len(s.win_fails)
    if not n_win:
        return
    type_share = Counter(fac.equipment[f.equipment]["type"] for f in s.win_fails)
    for c in cluster_clues(s):
        in_win = [(f, r) for f, r in c.items if f.t >= s.t_lo]
        if len(in_win) < 2:
            continue
        if len(in_win) > 0.5 * n_win:  # 几乎每张单都有的说法，不是线索
            continue
        eq_count = Counter(f.equipment for f, _ in in_win)
        scope = sorted(e for e, k in eq_count.items() if k >= 2) or sorted(eq_count)
        interp = interpret_clue(c.kind, c.value if c.kind != "material" else c.raw, fac, scope)
        tix = [f.tid for f, _ in in_win]
        top_cats = [k for k, _ in Counter(f.category for f, _ in in_win if f.category).most_common(2)]
        samples = [f.text[:80] for f, _ in in_win[:4]]
        ctype = interp[0] if interp else "other"
        ckey = interp[1] if interp else c.raw
        t0 = c.items[0][0].t
        pre = max(0, t0 - 21 * 1440)
        first = c.items[0][0].tid
        if t0 - pre >= 3 * 1440:
            tot = sum(s.run_between(e, pre, s.t_end) for e in scope)
            ine = sum(s.run_between(e, t0, s.t_end) for e in scope)
            for cat in [None] + top_cats:
                gf = [f for f in s.fails if f.equipment in scope and pre <= f.t < s.t_end and f.tid != first
                      and (cat is None or f.category == cat)]
                inf = [f for f in gf if f.t >= t0]
                cname = "" if cat is None else f"·{fac.categories[cat]['name']}"
                before = len(cands)
                _test(cands, "clue", ctype, ckey, scope, cat, inf, ine, tot, gf,
                      f"口语线索「{c.raw}」（{c.kind}）自 {_day(s, t0)} 起出现在 {len(c.items)} 张单里（近 {s.window_days} 天 "
                      f"{len(in_win)} 张，涉及 {'、'.join(scope)}）；这些设备{cname}在它出现后故障 {{O}} 次，"
                      f"按运行小时份额 {{share:.0f}}% 应约 {{exp:.1f}} 次（{{rr:.1f}} 倍）")
                if len(cands) > before and isinstance(cands[-1], Candidate):
                    x = cands[-1]
                    x.scope, x.tickets, x.samples, x.interpreted = scope, tix, samples, bool(interp)
        if _entity_clue(c, fac) and len(in_win) >= 3:
            by_type = Counter(fac.equipment[f.equipment]["type"] for f, _ in in_win)
            etype, k = by_type.most_common(1)[0]
            base = type_share[etype] / n_win
            if base >= 1.0:
                continue
            nc = len(in_win)
            cands.append(base ** nc)
            if k < 3:
                continue
            p = binom_sf(k, nc, base)
            rr = (k / nc) / base
            if rr <= 1.0:
                continue
            in_type = [f for f, _ in in_win if fac.equipment[f.equipment]["type"] == etype]
            sc = sorted({f.equipment for f in in_type})
            cands[-1] = Candidate(
                sid="", dim="clue_conc", cause_type=ctype, cause_key=ckey, scope=sc,
                categories=[x for x, _ in Counter(f.category for f in in_type if f.category).most_common(2)],
                observed=k, expected=nc * base, rr=rr, p=p, n_group=nc, tickets=[f.tid for f in in_type],
                interpreted=bool(interp), samples=[f.text[:80] for f in in_type[:4]], min_p=base ** nc,
                desc=(f"口语线索「{c.raw}」近 {s.window_days} 天出现在 {nc} 张单里，其中 {k} 张在{fac.types[etype]['name']}"
                      f"（全部单里{fac.types[etype]['name']}只占 {100 * base:.0f}%）"))


def _day(s: Snapshot, t: int) -> str:
    return (s.base + dt.timedelta(days=t // 1440)).isoformat()


def _merge(ivs: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[list[int]] = []
    for a, b in sorted(ivs):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


DIMENSIONS = (dim_shift, dim_operator, dim_repairer, dim_lot, dim_after_event, dim_param_change, dim_service,
              dim_ambient, dim_clues)


def tarone_m(min_ps: list[float], alpha: float = 0.05) -> int:
    """Tarone 校正：只把「有可能显著」的检验计入多重比较次数。返回最小的 k，使 min_p ≤ α/k 的检验数 ≤ k。"""
    ps = sorted(min_ps)
    for k in range(1, len(ps) + 1):
        cnt = 0
        th = alpha / k
        for x in ps:
            if x <= th:
                cnt += 1
            else:
                break
        if cnt <= k:
            return k
    return max(1, len(ps))


def compute_candidates(s: Snapshot, include_clues: bool = True) -> tuple[list[Candidate], int]:
    """返回 (按校正后 p 排序的候选, 当晚有效检验数)。同一（类型, 关键取值）只保留最强的一条。

    多重比较：Bonferroni，检验数按 Tarone 法只计「有可能显著」的检验（数据太少、不可能显著的不计）。
    """
    raw: list = []
    for fn in DIMENSIONS:
        if fn is dim_clues and not include_clues:
            continue
        fn(s, raw)
    min_ps = [x.min_p if isinstance(x, Candidate) else float(x) for x in raw]
    m = tarone_m(min_ps)
    s.n_tests_total = len(raw)
    cands = [c for c in raw if isinstance(c, Candidate)]
    for c in cands:
        c.p_adj = min(1.0, c.p * m)
    cands.sort(key=lambda c: (c.p_adj, -c.observed))
    best: dict[tuple[str, str], Candidate] = {}
    for c in cands:
        k = (c.cause_type, normalize_alias(c.cause_key))
        if c.cause_type == "other":
            k = ("other", c.dim + normalize_alias(c.cause_key))
        if k not in best:
            best[k] = c
    out = sorted(best.values(), key=lambda c: (c.p_adj, -c.observed))
    for i, c in enumerate(out, 1):
        c.sid = f"S{i:02d}"
    return out, m


def compute_trends(s: Snapshot, recent_days: int = 7, top: int = 6) -> list[Candidate]:
    """近期上升（只作线索交给模型，不直接当原因）：每台设备、每类设备及其各大类，最近 recent_days 天的
    每运行小时故障率与窗口内更早时段对比。单独一组做多重比较校正，编号 R01…，不计入 S 候选的检验数。"""
    t_mid = s.t_end - recent_days * 1440
    if t_mid <= s.t_lo + 3 * 1440:
        return []
    by_tid = {f.tid: f for f in s.win_fails}
    raw: list = []
    grp = groups(s.fac, cross=False) + [(e, [e], None) for e in s.fac.equipment]
    for gname, eqs, cat in grp:
        eset = set(eqs)
        gf = [f for f in s.win_fails if _in_group(f, eset, cat)]
        tot = sum(s.window_run(e) for e in eqs)
        ine = sum(s.run_between(e, t_mid, s.t_end) for e in eqs)
        inf = [f for f in gf if f.t >= t_mid]
        _test(raw, "trend", "other", f"{gname}近{recent_days}天故障率上升", eqs, cat, inf, ine, tot, gf,
              f"{gname}：近 {recent_days} 天故障 {{O}} 次，按这段运行小时份额 {{share:.0f}}% 应约 {{exp:.1f}} 次（{{rr:.1f}} 倍）")
    m = tarone_m([x.min_p if isinstance(x, Candidate) else float(x) for x in raw])
    out = [c for c in raw if isinstance(c, Candidate)]
    for c in out:
        c.p_adj = min(1.0, c.p * m)
        c.interpreted = False
        c.samples = [by_tid[t].text[:80] for t in c.tickets[-5:] if t in by_tid]
    out.sort(key=lambda c: (c.p_adj, -c.observed))
    out = out[:top]
    for i, c in enumerate(out, 1):
        c.sid = f"R{i:02d}"
    return out
