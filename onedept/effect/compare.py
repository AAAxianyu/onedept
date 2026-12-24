"""整改效果：措施生效前后、同一口径（同设备范围、同故障大类）、按暴露量（运行小时）归一化，
与未整改的同类设备对照；过最小样本门槛才下结论，否则「数据不足，暂不下结论」。

检验：精确条件二项检验（给定前后合计次数，后段次数 ~ Binomial(n, 后段小时占比)），单侧看下降。
结论「下降」需同时满足：p < ALPHA；后段/前段故障率比 ≤ RATIO_MAX；且明显好于对照组（对照组比值 × 0.8 以下，
对照组数据不足时只看本组并注明）。界面与材料同时写明均值回归风险。

三种结论（E3 机制测试后收紧，见 QUESTIONS Q-030；无对照组的口径按 D-012）：
- 「下降」：单侧 p < ALPHA（0.01），比值 ≤ RATIO_MAX（0.7），且明显好于对照组；
  没有可用对照组时一律「数据不足（无对照，不能排除同期趋势）」，前后率比只作描述（NO_CONTROL_DECREASE = False；
  背景下降场景 dev-015 上无对照的错误整改曾 5/20 次被判下降，按 D-012 关闭；打开时标「下降（无对照，初步）」）；
- 「未见下降」：数据已足以排除「减半」——率比的单侧 95% 下界 > NO_CHANGE_LB（0.5），**且有可用对照组**；
  没有对照组时改判「数据不足（无对照，不能排除同期趋势）」，只把前后率比当描述写出来；
- 「上升」：单侧 p < ALPHA、比值 ≥ 1.25，有对照时还要 ≥ 对照组比值 × 1.25；没有对照组时同样改判「数据不足（无对照…）」
  （NO_CONTROL_INCREASE = False，D-013 E3 的 dev-018 上错误整改无对照时 19/20 次被判上升，Q-032）；
- 其余（含观察天数、次数下限不够）：「数据不足，暂不下结论」。
宁可少下结论，也不把波动当成整改效果；E3 在 20 个种子、全部开发场景上错误整改 0 次判「下降」。

对照组（D-013 §1）：同类未整改设备优先（`control_kind = "same_type"`，上面的规则不变）。同类对照没有或不够时，
用「背景对照」（`control_kind = "background"`）：整改范围之外、同期在运行的全部生产设备（不含公用动力），
全部故障大类，按运行小时归一，比较两组前后率比之比（差中差，率比之比的对数做单侧 Wald 检验）。
`BACKGROUND_CONTROL` 决定背景对照能下什么结论（由 E3 在「全厂共同趋势」与「只有目标类型有趋势」两类场景上定）：
- "full"：可判「下降 / 上升（背景对照，初步）」与「未见下降」（方向性结论要求本组与差中差都过 ALPHA）；
- "no_change_only"：只能判「未见下降」，「下降」「上升」都改判「数据不足」（目标类型独有的趋势两个方向都扣不掉）；
- "off"：不用背景对照（D-012 口径）。
背景对照只扣除全厂共同趋势，扣不掉只发生在整改目标那类设备上的趋势，所以它下的「下降」一律标「初步」。
E3（20 个种子、开发场景 001–018，QUESTIONS Q-032）：全厂共同趋势（dev-016）三种口径都不误判；只有目标类型有趋势时，
趋势下降（dev-015、dev-017）让错误整改被判「下降」，趋势上升（dev-018）让正确整改被判「未见下降」（下界 99% 时仍 3/20）。
所以默认 "off"，效果收尾帧的因果画面改由演示页的「平行世界」一栏（只有模拟车间才有，不进结论）承担。
"""
from __future__ import annotations

import datetime as dt
import math
from statistics import NormalDist

from ..factory import Factory, load_factory
from ..timeline import store
from ..timeline.db import DB, parse_ts

ALPHA = 0.01
RATIO_MAX = 0.7
NO_CHANGE_LB = 0.5          # 率比下界高于它才说「未见下降」（数据已能排除减半）
NO_CONTROL_DECREASE = False  # 无对照组时是否还允许判「下降（无对照，初步）」。D-012：背景故障率逐日下降的开发场景
                             # dev-015 上，错误整改在无对照时 20 个种子里 5 次被判「下降」，按裁决改为 False（数据不足）
NO_CONTROL_INCREASE = False   # 无对照组时是否还允许判「上升（无对照，初步）」。D-013 E3：只在目标类型上逐日变坏的 dev-018
                              # 上，什么也没改的错误整改无对照时 19/20 次被判「上升」（故障确实多了，但不是整改造成的），与
                              # D-012 关闭无对照「下降」同理，改为数据不足（Q-032）
NO_CONTROL_INSUFFICIENT = "数据不足（无对照，不能排除同期趋势）"
LB_CONF = 0.95
BACKGROUND_CONTROL = "off"    # "full" | "no_change_only" | "off"。D-013 E3（QUESTIONS Q-032）：只有目标类型有趋势时
                              # 两个方向都误判，暂取 "off"（维持 D-012 口径），等思考对话确认
BACKGROUND_EXCLUDE_LINES = {"UT"}   # 背景对照只用生产设备，不含公用动力
CONTROL_LABELS = {"same_type": "对照：同类未整改设备",
                  "background": "对照：全厂其他设备（不同类型，只扣除全厂共同趋势）"}
Z_95 = 1.6448536269514722
BACKGROUND_LB_CONF = 0.99     # 背景对照判「未见下降」用的差中差单侧下界置信度（E3：0.95 时无趋势场景也误判，见 Q-032）
MIN_POST_DAYS = 21
MIN_EXPECTED_POST = 5.0     # 按前段故障率，后段期望故障数至少 5
MIN_PRE_FAILURES = 5
PRE_WINDOW_DAYS = 28
CAVEAT = ("注意：整改常在故障集中出现之后做，之后即使不整改故障也可能自然回落（均值回归）；"
          "因此同时给出未整改同类设备的对照，样本不足时不下结论。")



def _fmt_p(p: float) -> str:
    """结论里的 p：< 0.001 记「p<0.001」，0.001–0.01 记「p<0.01」（与判定阈 α = 0.01 一致，不会显示成 0.0100），其余 3 位小数。"""
    if p < 0.001:
        return "p<0.001"
    return "p<0.01" if p < 0.01 else f"p={p:.3f}"

def binom_cdf(k: int, n: int, p: float) -> float:
    if n == 0:
        return 1.0
    p = min(max(p, 1e-12), 1 - 1e-12)
    s = 0.0
    for i in range(0, k + 1):
        s += math.exp(math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1)
                      + i * math.log(p) + (n - i) * math.log(1 - p))
    return min(1.0, s)


def ratio_lower_bound(k_post: int, n: int, h_pre: float, h_post: float, conf: float = LB_CONF) -> float:
    """后段/前段故障率比的单侧下界：先求后段占比 p 的 Clopper-Pearson 单侧下界，再换算成率比。"""
    if k_post <= 0 or n <= 0:
        return 0.0
    lo, hi = 0.0, 1.0
    for _ in range(60):
        m = (lo + hi) / 2
        if 1.0 - binom_cdf(k_post - 1, n, m) < 1.0 - conf:
            lo = m
        else:
            hi = m
    if lo >= 1.0:
        return float("inf")
    return (lo / h_post) / ((1.0 - lo) / h_pre)


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def did_test(pre: dict, post: dict, bpre: dict, bpost: dict, conf: float = LB_CONF) -> dict:
    """差中差：目标组前后率比 ÷ 背景组前后率比（都按运行小时归一）。对数尺度单侧 Wald 检验（任一格为 0 时各格加 0.5）。
    返回率比之比、单侧下降 p、单侧上升 p、单侧 conf 下界。"""
    a, b, c, d = pre["failures"], post["failures"], bpre["failures"], bpost["failures"]
    if min(a, b, c, d) == 0:
        a, b, c, d = a + 0.5, b + 0.5, c + 0.5, d + 0.5
    log_rrr = (math.log(b / post["run_hours"]) - math.log(a / pre["run_hours"])
               - math.log(d / bpost["run_hours"]) + math.log(c / bpre["run_hours"]))
    se = math.sqrt(1 / a + 1 / b + 1 / c + 1 / d)
    z = log_rrr / se
    return {"rrr": math.exp(log_rrr), "p_down": _norm_cdf(z), "p_up": 1.0 - _norm_cdf(z),
            "lower_bound": math.exp(log_rrr - NormalDist().inv_cdf(conf) * se), "se_log": se}


def _window_stats(tickets: list[dict], exposure: list[dict], equipment: set[str], cats: set[str] | None,
                  lo: str, hi: str) -> dict:
    n = 0
    downtime = 0.0
    for t in tickets:
        if t["equipment"] in equipment and lo <= t["reported_at"] < hi and (not cats or t["fault_category"] in cats):
            n += 1
            downtime += float(t.get("downtime_min") or 0.0)
    lo_d, hi_d = lo[:10], hi[:10]
    hours = sum(float(x["run_hours"]) for x in exposure if x["equipment"] in equipment and lo_d <= x["date"] < hi_d)
    return {"failures": n, "run_hours": round(hours, 1), "downtime_min": round(downtime, 1),
            "rate_per_100h": round(100 * n / hours, 3) if hours > 0 else None}


def compare(db: DB, *, equipment: list[str], categories: list[str] | None, effective_at: str, as_of: str,
            fac: Factory | None = None) -> dict:
    fac = fac or load_factory()
    eff = parse_ts(effective_at)
    now = parse_ts(as_of)
    target = set(fac.expand_scope(equipment))
    types = {fac.equipment[e]["type"] for e in target}
    control = {e for e, v in fac.equipment.items() if v["type"] in types and e not in target}
    cats = set(categories or [])
    first = db.one("SELECT MIN(reported_at) AS t FROM tickets")["t"]
    data_start = parse_ts(first) if first else eff
    pre_lo = max(eff - dt.timedelta(days=PRE_WINDOW_DAYS), data_start.replace(hour=0, minute=0, second=0))
    lo, mid, hi = pre_lo.isoformat(timespec="seconds"), eff.isoformat(timespec="seconds"), now.isoformat(timespec="seconds")
    tickets = store.list_tickets(db, since=lo, until=hi)
    exposure = store.list_exposure(db, since_date=lo[:10], until_date=hi[:10])
    pre = _window_stats(tickets, exposure, target, cats, lo, mid)
    post = _window_stats(tickets, exposure, target, cats, mid, hi)
    cpre = _window_stats(tickets, exposure, control, cats, lo, mid) if control else None
    cpost = _window_stats(tickets, exposure, control, cats, mid, hi) if control else None
    background = {e for e, v in fac.equipment.items()
                  if e not in target and v.get("line") not in BACKGROUND_EXCLUDE_LINES}
    post_days = (now - eff).total_seconds() / 86400
    out = {"equipment": sorted(target), "categories": sorted(cats), "effective_at": mid, "as_of": hi,
           "pre": pre, "post": post, "control_equipment": sorted(control), "control_pre": cpre, "control_post": cpost,
           "control_kind": None, "control_label": None,
           "post_days": round(post_days, 1), "caveat": CAVEAT,
           "thresholds": {"min_post_days": MIN_POST_DAYS, "min_expected_post": MIN_EXPECTED_POST,
                          "min_pre_failures": MIN_PRE_FAILURES, "alpha": ALPHA,
                          "ratio_max": RATIO_MAX, "no_change_lower_bound": NO_CHANGE_LB}}
    reasons = []
    if post_days < MIN_POST_DAYS:
        reasons.append(f"措施生效才 {post_days:.1f} 天（门槛 {MIN_POST_DAYS} 天）")
    if pre["failures"] < MIN_PRE_FAILURES:
        reasons.append(f"生效前同类故障只有 {pre['failures']} 次（门槛 {MIN_PRE_FAILURES} 次）")
    expected_post = (pre["failures"] / pre["run_hours"] * post["run_hours"]) if pre["run_hours"] else 0.0
    out["expected_post_at_pre_rate"] = round(expected_post, 2)
    if expected_post < MIN_EXPECTED_POST:
        reasons.append(f"按生效前故障率，生效后期望故障数 {expected_post:.1f}（门槛 {MIN_EXPECTED_POST}）")
    if reasons:
        out.update(status="insufficient_data", conclusion="数据不足，暂不下结论", reasons=reasons)
        return out
    n = pre["failures"] + post["failures"]
    p0 = post["run_hours"] / (pre["run_hours"] + post["run_hours"])
    p_down = binom_cdf(post["failures"], n, p0)
    p_up = 1.0 - binom_cdf(post["failures"] - 1, n, p0) if post["failures"] > 0 else 1.0
    ratio = (post["failures"] / post["run_hours"]) / (pre["failures"] / pre["run_hours"])
    out.update(rate_ratio=round(ratio, 3), p_decrease=round(p_down, 4), p_increase=round(p_up, 4))
    c_ratio = None
    if cpre and cpost and cpre["failures"] >= MIN_PRE_FAILURES and cpre["run_hours"] > 0 and cpost["run_hours"] > 0:
        c_ratio = (cpost["failures"] / cpost["run_hours"]) / (cpre["failures"] / cpre["run_hours"])
    out["control_rate_ratio"] = round(c_ratio, 3) if c_ratio is not None else None
    controlled = c_ratio is not None
    out["controlled"] = controlled
    out["preliminary"] = False
    better_than_control = c_ratio is None or ratio <= 0.8 * c_ratio
    no_ctrl_desc = (f"生效前后率比 {ratio:.2f}（生效前 {pre['failures']} 次 / {pre['run_hours']} 运行小时，"
                    f"生效后 {post['failures']} 次 / {post['run_hours']} 运行小时；只作描述，不下结论）")
    if controlled:
        out.update(control_kind="same_type", control_label=CONTROL_LABELS["same_type"])
    elif BACKGROUND_CONTROL != "off" and background:
        bpre = _window_stats(tickets, exposure, background, None, lo, mid)
        bpost = _window_stats(tickets, exposure, background, None, mid, hi)
        if bpre["failures"] >= MIN_PRE_FAILURES and bpre["run_hours"] > 0 and bpost["run_hours"] > 0:
            return _background_verdict(out, pre, post, bpre, bpost, background, ratio, p_down, p_up, no_ctrl_desc)
    if p_down < ALPHA and ratio <= RATIO_MAX and better_than_control:
        if controlled:
            status, concl = "decreased", (f"同类故障率下降 {100 * (1 - ratio):.0f}%（单侧 {_fmt_p(p_down)}）；"
                                          f"对照组同期比值 {c_ratio:.2f}")
        elif NO_CONTROL_DECREASE:
            status, concl = "decreased", (f"下降（无对照，初步）：同类故障率下降 {100 * (1 - ratio):.0f}%"
                                          f"（单侧 {_fmt_p(p_down)}）；没有未整改的同类设备作对照，"
                                          "可能含均值回归与同期趋势")
            out["preliminary"] = True
        else:
            out.update(status="insufficient_data", conclusion=NO_CONTROL_INSUFFICIENT, reasons=[no_ctrl_desc],
                       downtime_saved_min=None)
            return out
    elif p_up < ALPHA and ratio >= 1.25 and (c_ratio is None or ratio >= 1.25 * c_ratio):
        # 有对照时还要明显差于对照组（与「下降」要明显好于对照组对称，Q-032）
        status, concl = "increased", f"同类故障率上升 {100 * (ratio - 1):.0f}%（单侧 {_fmt_p(p_up)}）"
        if controlled:
            concl += f"；对照组同期比值 {c_ratio:.2f}"
        elif NO_CONTROL_INCREASE:
            concl = "上升（无对照，初步）：" + concl + "；没有未整改的同类设备作对照，可能含同期趋势"
            out["preliminary"] = True
        else:
            out.update(status="insufficient_data", conclusion=NO_CONTROL_INSUFFICIENT, reasons=[no_ctrl_desc],
                       downtime_saved_min=None)
            return out
    else:
        lb = ratio_lower_bound(post["failures"], n, pre["run_hours"], post["run_hours"])
        out["ratio_lower_bound"] = round(lb, 3)
        if lb > NO_CHANGE_LB and controlled:
            status, concl = "no_significant_change", (f"未见下降（比值 {ratio:.2f}，单侧 {_fmt_p(p_down)}；"
                                                       f"率比下界 {lb:.2f}，已能排除故障率减半）；"
                                                       f"对照组同期比值 {c_ratio:.2f}")
        elif lb > NO_CHANGE_LB:
            out.update(status="insufficient_data", conclusion=NO_CONTROL_INSUFFICIENT, reasons=[no_ctrl_desc],
                       downtime_saved_min=None)
            return out
        else:
            reasons = [f"比值 {ratio:.2f}，单侧 {_fmt_p(p_down)}，率比下界 {lb:.2f}：既不能确认下降，也不能排除减半"]
            out.update(status="insufficient_data", conclusion="数据不足，暂不下结论", reasons=reasons,
                       downtime_saved_min=None)
            return out
    # 停机分钟（按运行小时归一）
    pre_dt_rate = pre["downtime_min"] / pre["run_hours"] if pre["run_hours"] else 0.0
    post_dt_rate = post["downtime_min"] / post["run_hours"] if post["run_hours"] else 0.0
    out["downtime_saved_min"] = round((pre_dt_rate - post_dt_rate) * post["run_hours"], 1)
    out["downtime_formula"] = (f"(生效前每运行小时停机 {pre_dt_rate:.2f} 分 − 生效后 {post_dt_rate:.2f} 分) × 生效后运行 "
                               f"{post['run_hours']} 小时")
    out.update(status=status, conclusion=concl, reasons=[])
    return out


def _downtime(out: dict, pre: dict, post: dict) -> None:
    pre_dt_rate = pre["downtime_min"] / pre["run_hours"] if pre["run_hours"] else 0.0
    post_dt_rate = post["downtime_min"] / post["run_hours"] if post["run_hours"] else 0.0
    out["downtime_saved_min"] = round((pre_dt_rate - post_dt_rate) * post["run_hours"], 1)
    out["downtime_formula"] = (f"(生效前每运行小时停机 {pre_dt_rate:.2f} 分 − 生效后 {post_dt_rate:.2f} 分) × 生效后运行 "
                               f"{post['run_hours']} 小时")


def _background_verdict(out: dict, pre: dict, post: dict, bpre: dict, bpost: dict, background: set[str],
                        ratio: float, p_down: float, p_up: float, no_ctrl_desc: str) -> dict:
    """没有同类对照、背景对照够用时的结论（见模块说明；BACKGROUND_CONTROL 决定能判什么）。"""
    b_ratio = (bpost["failures"] / bpost["run_hours"]) / (bpre["failures"] / bpre["run_hours"])
    did = did_test(pre, post, bpre, bpost, conf=BACKGROUND_LB_CONF)
    out.update(control_kind="background", control_label=CONTROL_LABELS["background"],
               background_equipment=sorted(background), background_pre=bpre, background_post=bpost,
               background_rate_ratio=round(b_ratio, 3), did_rate_ratio=round(did["rrr"], 3),
               did_p_decrease=round(did["p_down"], 4), did_lower_bound=round(did["lower_bound"], 3))
    bg_txt = f"全厂其他设备同期比值 {b_ratio:.2f}，扣除后率比 {did['rrr']:.2f}"
    if (BACKGROUND_CONTROL == "full" and p_down < ALPHA and did["p_down"] < ALPHA and ratio <= RATIO_MAX
            and did["rrr"] <= RATIO_MAX):
        out.update(status="decreased", preliminary=True, reasons=[],
                   conclusion=(f"下降（背景对照，初步）：同类故障率下降 {100 * (1 - ratio):.0f}%（单侧 {_fmt_p(p_down)}）；"
                               f"{bg_txt}（差中差单侧 {_fmt_p(did['p_down'])}）；只扣除了全厂共同趋势"))
        _downtime(out, pre, post)
        return out
    if (BACKGROUND_CONTROL == "full" and p_up < ALPHA and did["p_up"] < ALPHA and ratio >= 1.25
            and did["rrr"] >= 1.25):
        out.update(status="increased", preliminary=True, reasons=[],
                   conclusion=(f"上升（背景对照，初步）：同类故障率上升 {100 * (ratio - 1):.0f}%（单侧 {_fmt_p(p_up)}）；"
                               f"{bg_txt}（差中差单侧 {_fmt_p(did['p_up'])}）；只扣除了全厂共同趋势"))
        _downtime(out, pre, post)
        return out
    if did["lower_bound"] > NO_CHANGE_LB and did["p_down"] >= ALPHA:
        out.update(status="no_significant_change", reasons=[],
                   conclusion=(f"未见下降（扣除全厂共同趋势后率比 {did['rrr']:.2f}，"
                               f"单侧 {100 * BACKGROUND_LB_CONF:.0f}% 下界 {did['lower_bound']:.2f}，"
                               f"已能排除故障率减半）；{bg_txt}"))
        _downtime(out, pre, post)
        return out
    out.update(status="insufficient_data", conclusion="数据不足，暂不下结论（背景对照）", downtime_saved_min=None,
               reasons=[f"{bg_txt}，差中差单侧 {_fmt_p(did['p_down'])}、下界 {did['lower_bound']:.2f}："
                        "既不能确认下降，也不能排除减半", no_ctrl_desc])
    return out


def measure_effect(db: DB, measure_id: str, as_of: str, fac: Factory | None = None) -> dict:
    from ..tasks.workflow import get_hypothesis, get_measure
    m = get_measure(db, measure_id)
    if not m or m["status"] != "decided" or not m.get("effective_at"):
        return {"status": "not_effective", "conclusion": "措施尚未决定或未设生效时间"}
    if as_of < m["effective_at"]:
        return {"status": "not_effective", "conclusion": "措施尚未生效"}
    h = get_hypothesis(db, m["hypothesis_id"])
    scope = m.get("scope") or h["scope"]
    res = compare(db, equipment=scope.get("equipment", []), categories=scope.get("fault_categories") or None,
                  effective_at=m["effective_at"], as_of=as_of, fac=fac)
    res["measure_id"] = measure_id
    res["hypothesis_id"] = h["id"]
    return res


def value_summary(effect: dict, price_per_hour: float | None) -> dict:
    """月度小结里的金额：只用客户填的单价 × 实测停机差，公式随结果返回。"""
    if effect.get("status") != "decreased" or price_per_hour is None:
        return {"amount_cny": None, "formula": "效果未达结论门槛或未填写单价，不折算金额"}
    mins = max(0.0, float(effect.get("downtime_saved_min") or 0.0))
    amt = round(mins / 60.0 * float(price_per_hour), 2)
    return {"amount_cny": amt, "formula": f"{effect['downtime_formula']} = {mins} 分钟；{mins} ÷ 60 × 单价 {price_per_hour} 元/小时 = {amt} 元"}
