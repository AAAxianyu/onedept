"""侦探：每晚一次。代码算事实（stats），模型提假设，代码校验引用（validate）。

system = "detective"：统计候选 + 口语线索交给平台模型（角色 detective），模型最多提 3 条；
system = "b3"：消融开关，关掉模型，只用统计候选（含代码能解读出实体的口语线索聚类）按校正后 p 值排序取前 3。
两者都读取本系统过去假设的核查结论：证伪过的不再提，转向下一条；例外（D-011）：证伪后新增 ≥ 3 张支持单、
且校正后 p 比证伪时小一个数量级以上，可重新提出一次，标「曾被证伪，证据增强」；第二次证伪后不再提出。
"""
from __future__ import annotations

import copy

import datetime as dt

from ..factory import Factory, load_factory
from ..providers.base import MAX_TOKENS, Provider
from ..tasks import workflow as wf
from ..timeline.db import DB
from . import stats as S
from .validate import check_proposals, conf_cap_from_p, hyp_key

TYPE_TABLE = [
    ("shift", "班次因素", "A / B / C"),
    ("operator", "当班操作人因素", "OPxx"),
    ("maintenance_induced", "某位维修人修过后易复发", "MTxx"),
    ("material_lot", "来料、耗材或备件批次", "批次号"),
    ("utility", "公用动力（供气、冷却水、供电）", "AC-01 / AC-02 / CH-01 / PD-01"),
    ("environment", "车间温度、湿度", "temperature / humidity"),
    ("changeover", "换模、换型后的一段时间", "changeover"),
    ("maintenance_interval", "保养或润滑周期过长", "故障模式编号，如 PR.lube"),
    ("process_change", "工艺参数或程序变更", "参数编号，如 IM.hold_time"),
    ("other", "其他", "简短中文描述"),
]


def until_of(night_date: str) -> str:
    d = dt.date.fromisoformat(night_date) + dt.timedelta(days=1)
    return f"{d.isoformat()}T00:00:00+08:00"


def night_ts(night_date: str) -> str:
    return f"{night_date}T23:30:00+08:00"


REOPEN_LABEL = "曾被证伪，证据增强"
REOPEN_MIN_NEW_TICKETS = 3
REOPEN_ALPHA = 0.05          # 证伪之后的新数据单独检验，校正后 p 的门槛（D-012）
MAX_REFUTATIONS = 2


def prior_state(db: DB, system: str) -> dict:
    """本系统过去假设的核查结论。refuted_info：每个证伪过的（类型 + 关键取值）的证伪次数、最近一次证伪时刻、
    以及被证伪的那条假设所引统计里最强一条（校正后 p 最小）的 p 与率比（即证伪时的证据）。"""
    rows = wf.list_hypotheses(db, system)
    st: dict = {"refuted": set(), "confirmed": set(), "dispatched": set(), "inconclusive": set(), "refuted_info": {}}
    for h in rows:
        k = hyp_key(h["cause_type"], h["cause_key"])
        if h["status"] in ("refuted", "confirmed", "dispatched", "inconclusive"):
            st[h["status"]].add(k)
        if h["status"] == "refuted":
            sts = [v for v in ((h.get("detail") or {}).get("stats") or {}).values()
                   if isinstance(v, dict) and v.get("p_adj") is not None]
            info = st["refuted_info"].setdefault(k, {"n": 0, "last_ts": None, "p_adj": None, "rr": None})
            info["n"] += 1
            # 「证伪之后」从证伪时刻与该假设所依据数据的截止时刻里取较晚者算起（回放 / 模拟时两者可能倒挂）
            since = max(h["updated_at"], until_of(h["night_date"]), key=lambda x: dt.datetime.fromisoformat(x))
            if info["last_ts"] is None or dt.datetime.fromisoformat(since) >= dt.datetime.fromisoformat(info["last_ts"]):
                info["last_ts"] = since
                best = min(sts, key=lambda v: v["p_adj"]) if sts else None
                info["p_adj"] = best["p_adj"] if best else None
                # 公开统计里率比为 None 表示无穷大（对照段为 0 次）
                info["rr"] = (best["rate_ratio"] if best["rate_ratio"] is not None else float("inf")) if best else None
    return st


def new_data_candidates(snap: S.Snapshot, t_ref: int) -> tuple[list[S.Candidate], int]:
    """只用证伪时刻之后的数据重做当晚的全部统计检验（同样的维度、同样的多重比较校正）。
    各维度都只看 [t_lo, t_end)，所以把窗口起点挪到证伪时刻即可，证伪前的数据一概不用。"""
    s2 = copy.copy(snap)
    s2.t_lo = max(0, t_ref)
    s2.win_fails = [f for f in snap.fails if f.t >= s2.t_lo]
    s2.window_days = max(1, round((snap.t_end - s2.t_lo) / 1440))
    return S.compute_candidates(s2)


def reopenable(prior: dict, snap: S.Snapshot, new_data=None) -> dict[tuple[str, str], dict]:
    """证伪过、但证伪之后的新数据单独看仍然支持、可重新提出一次的（类型 + 关键取值）。

    条件（D-012，三条同时满足）：只用证伪之后的新数据单独检验——
    ① 该取值的校正后 p ≤ REOPEN_ALPHA；② 报修时刻晚于证伪时刻的支持单 ≥ 3 张；
    ③ 新数据上的率比不低于证伪时的率比。只被证伪过 1 次才可重新提出；证伪时没有统计可比的不重新提出。
    `new_data` 可替换成别的计算函数（单测用）。
    """
    out: dict[tuple[str, str], dict] = {}
    if not prior.get("refuted_info"):
        return out
    new_data = new_data or new_data_candidates
    rep_t = {f.tid: f.reported_t for f in snap.fails}
    for k, info in prior["refuted_info"].items():
        if info["n"] >= MAX_REFUTATIONS or info["p_adj"] is None or info.get("rr") is None or not info["last_ts"]:
            continue
        t_ref = snap.minutes(info["last_ts"])
        if t_ref >= snap.t_end:
            continue
        cands2, _m = new_data(snap, t_ref)
        best = None
        for c in cands2:
            if hyp_key(c.cause_type, c.cause_key) == k and (best is None or c.p_adj < best.p_adj):
                best = c
        if best is None:
            continue
        new = sum(1 for tid in best.tickets if rep_t.get(tid, -1) > t_ref)
        if best.p_adj <= REOPEN_ALPHA and new >= REOPEN_MIN_NEW_TICKETS and best.rr >= info["rr"]:
            out[k] = {"new_tickets": new, "new_data_days": round((snap.t_end - t_ref) / 1440, 1),
                      "p_adj_new": float(f"{best.p_adj:.3g}"),
                      "rr_new": round(best.rr, 2) if best.rr != float("inf") else None,
                      "p_adj_at_refute": info["p_adj"],
                      "rr_at_refute": info["rr"] if info["rr"] != float("inf") else None,
                      "refuted_at": info["last_ts"], "refutations": info["n"]}
    return out


def default_action(ctype: str, key: str, fac: Factory) -> str:
    if ctype == "shift":
        name = fac.shifts.get(key, {}).get("name", key)
        return f"对照{name}与其他班次的开机点检和交接班记录，跟一个{name}看开机过程"
    if ctype == "operator":
        return f"跟 {key} 当班观察一个班的操作过程，对照作业指导书"
    if ctype == "maintenance_induced":
        return f"复核 {key} 最近几次维修的更换件、紧固与调整记录，抽查一台刚修过的设备"
    if ctype == "material_lot":
        return f"抽查批次 {key} 的来料检验记录和现场物料状态"
    if ctype == "utility":
        return f"调取 {key} 的运行与报警记录，下次报警后 1 小时内巡检受影响设备"
    if ctype == "environment":
        return f"把车间{'温度' if key == 'temperature' else '湿度'}读数与故障时刻对照，检查通风、散热与防潮"
    if ctype == "changeover":
        return "换模后两小时内跟线，检查模具安装、紧固和参数确认"
    if ctype == "maintenance_interval":
        return f"检查 {key} 对应部件的保养记录和现场状态（油位、磨损、润滑点）"
    if ctype == "process_change":
        name = fac.params.get(key, {}).get("name", key)
        return f"核对{name}变更前后的工艺记录，必要时小批量回调验证"
    return f"现场核实「{key}」相关情况"


def code_proposals(cands: list[S.Candidate], prior: dict, fac: Factory, *, include_uninterpreted: bool,
                   p_floor: float = 0.05) -> list[dict]:
    """按校正后 p 值排序的统计候选 → 假设（B3 用；mock 模式下也作侦探模型的确定性替身）。"""
    out: list[dict] = []
    seen = set()
    for c in cands:
        if c.p > p_floor:
            continue
        if not c.interpreted and not include_uninterpreted:
            continue
        k = hyp_key(c.cause_type, c.cause_key)
        if k in prior["refuted"] or k in seen:
            continue
        seen.add(k)
        out.append({
            "cause_type": c.cause_type, "cause_key": c.cause_key,
            "scope": {"equipment": c.scope, "fault_categories": c.categories},
            "statement": c.desc, "evidence_stats": [c.sid],
            "evidence_events": c.tickets[:6] + c.events[:3],
            "confidence": conf_cap_from_p(c.p_adj), "recommend_check": c.p_adj <= 0.05,
            "check_action": default_action(c.cause_type, c.cause_key, fac),
        })
        if len(out) >= 3:
            break
    return out


def factory_brief(fac: Factory) -> str:
    lines = ["工厂：设备（编号 类型 产线）："]
    lines.append("；".join(f"{e} {fac.types[v['type']]['name']} {v['line']}" for e, v in fac.equipment.items()))
    lines.append("公用设施（编号 名称 → 服务设备）：" + "；".join(
        f"{a['id']} {a['name']}→{','.join(a['serves'])}" for a in fac.assets.values()))
    lines.append("人员：" + "；".join(f"{o['code']}({'/'.join(o.get('nicknames', []))},{o['role']})"
                                   for o in fac.data["operators"]))
    lines.append("班次：" + "；".join(f"{c} {s['name']}" for c, s in fac.shifts.items()))
    lines.append("故障模式：" + "；".join(f"{m.mode_id} {m.component_name}" for m in fac.modes.values()))
    lines.append("工艺参数：" + "；".join(f"{pid} {p['name']}" for pid, p in fac.params.items()))
    lines.append("故障大类代码：" + "、".join(fac.categories))
    return "\n".join(lines)


SYSTEM = """你是汽车零部件车间的设备分析员。每晚根据代码算好的统计候选和口语线索，提出最多 3 条「共同原因」假设，供设备员决定是否派人核查。
规则：
1. 只能依据下面给出的统计候选（S 编号）、近期上升（R 编号）和记录（T 异常单、V 事件）提假设；每条至少引用 1 个 S 或 R 编号，evidence_events 只写材料里出现过的 T/V 编号。
2. cause_type 只能取下表之一；cause_key 只写原因本身的一个规范取值（怀疑多个就分成多条，不要把几个取值写在一起）；受影响的设备一律写进 scope.equipment，不要写进 cause_key。
{types}
3. 统计是按运行小时归一后的对比，p_adj 是按当晚检验次数校正后的显著性。p_adj > 0.05 的只能 confidence=low 且 recommend_check=false。
4. 已证伪的不要再提，换下一条；已证实的可以保留，不必再派核查。
5. 口语线索可能是巧合或闲话；只描述现象，不编造材料里没有的事实。没有值得提的就返回空列表。
6. check_action 写一句设备员能照做的核查动作（看什么、量什么、问谁）。
只输出 JSON：{{"hypotheses":[{{"cause_type":"","cause_key":"","scope":{{"equipment":[],"fault_categories":[]}},"statement":"","evidence_stats":["S01"],"evidence_events":["T0001"],"confidence":"high|medium|low","recommend_check":true,"check_action":""}}]}}
{brief}"""


def _fmt_keys(ks: set) -> str:
    return "、".join(f"{t}:{k}" for t, k in sorted(ks)) or "无"


def build_messages(snap: S.Snapshot, cands: list[S.Candidate], m_tests: int, prior: dict, night_date: str,
                   fac: Factory, top: int = 12, extra_clues: int = 4, trends: list[S.Candidate] | None = None) -> list[dict]:
    types = "\n".join(f"   - {t}：{n}（取值：{k}）" for t, n, k in TYPE_TABLE)
    sys_ = SYSTEM.format(types=types, brief=factory_brief(fac))
    shown = cands[:top]
    clue_extra = [c for c in cands[top:] if c.dim == "clue"][:extra_clues]
    lines = [f"今晚：{night_date}。统计窗口：最近 {snap.window_days} 天；当晚共 {m_tests} 次检验。",
             f"异常单总数 {len(snap.fails)}（窗口内 {len(snap.win_fails)}），事件 {len(snap.events)} 条。",
             f"已证伪：{_fmt_keys(prior['refuted'])}；已证实：{_fmt_keys(prior['confirmed'])}；核查中：{_fmt_keys(prior['dispatched'])}"]
    if prior.get("reopen"):
        lines.append(f"曾被证伪、但只看证伪之后的新数据仍然显著（新增支持单 ≥ 3、率比不低于证伪时）、可重新提出一次的：{_fmt_keys(set(prior['reopen']))}"
                     f"（重新提出时 statement 开头写「{REOPEN_LABEL}」）")
    lines += ["统计候选（按 p_adj 从小到大）："]
    for c in shown + clue_extra:
        d = c.public()
        lines.append(f"{c.sid} [{c.cause_type}:{c.cause_key}] {c.desc}；p={d['p']}，p_adj={d['p_adj']}；"
                     f"范围 {','.join(c.scope)}；单 {','.join(c.tickets[:8])}" + (f"；事件 {','.join(c.events[:5])}" if c.events else ""))
        for smp in c.samples[:2]:
            lines.append(f"    口语样本：「{smp}」")
    if not shown:
        lines.append("（无）")
    tr = [c for c in (trends or []) if c.p_adj <= 0.2][:4]
    if tr:
        lines.append("近期上升（R 编号，只说明哪里变多了，原因要从口语样本或其他候选里找，不能直接当原因）：")
        for c in tr:
            d = c.public()
            lines.append(f"{c.sid} {c.desc}；p_adj={d['p_adj']}；单 {','.join(c.tickets[-8:])}")
            for smp in c.samples[-3:]:
                lines.append(f"    口语样本：「{smp}」")
    return [{"role": "system", "content": sys_}, {"role": "user", "content": "\n".join(lines)}]


def known_lots(snap: S.Snapshot) -> list[str]:
    lots = []
    for ev in snap.events:
        if ev["kind"] == "material_change" and ev["attrs"].get("lot") and ev["attrs"]["lot"] not in lots:
            lots.append(ev["attrs"]["lot"])
    for c in S.cluster_clues(snap):
        if c.kind == "material" and any(ch.isdigit() for ch in c.raw) and c.raw not in lots:
            lots.append(c.raw)
    return lots


def run_night(db: DB, *, system: str, night_date: str, provider: Provider | None, fac: Factory | None = None,
              scene_id: str = "", night: int = 0) -> dict:
    """返回 {"record": NightRecord dict, "drops": [...], "n_candidates": int, "n_tests": int}。"""
    fac = fac or load_factory()
    assert system in ("detective", "b3")
    until = until_of(night_date)
    snap = S.Snapshot(db, until, fac)
    cands, m_tests = S.compute_candidates(snap)
    trends = S.compute_trends(snap) if system == "detective" else []
    prior = prior_state(db, system)
    reopen = reopenable(prior, snap)
    prior["reopen"] = reopen
    prior["refuted_all"] = prior["refuted"]
    prior["refuted"] = prior["refuted"] - set(reopen)  # 可重新提出的不再拦
    stats_pub = {c.sid: c.public() for c in cands + trends}
    calls: list[str] = []
    record = {"schema_version": "nightrecord/1", "scene_id": scene_id, "system": system, "night": night,
              "date": night_date, "hypotheses": [], "raw_citations": 0, "raw_citations_valid": 0,
              "status": "ok", "error": None, "calls": calls}
    if system == "b3":
        proposals = code_proposals(cands, prior, fac, include_uninterpreted=False)
        model_name, prov_name = None, None
    elif getattr(provider, "name", None) == "offline":
        # 统计模式（D-012）：侦探走 B3 路径——代码统计出候选、代码直接成假设，不经模型、不记调用
        proposals = code_proposals(cands, prior, fac, include_uninterpreted=False)
        model_name, prov_name = None, "offline"
    else:
        if provider is None:
            raise ValueError("侦探需要 provider")
        msgs = build_messages(snap, cands, m_tests, prior, night_date, fac, trends=trends)
        res = provider.chat_json("detective", msgs, purpose="detective.night", max_tokens=MAX_TOKENS["detective"],
                                 mock_fn=lambda: {"hypotheses": code_proposals(cands, prior, fac,
                                                                               include_uninterpreted=True)})
        calls.append(res.request_id)
        model_name, prov_name = res.model, res.provider
        if not res.ok or not isinstance(res.data, dict):
            record["status"] = "failed"
            record["error"] = res.error_code or "bad_output"
            return {"record": record, "drops": [], "n_candidates": len(cands), "n_tests": m_tests}
        proposals = res.data.get("hypotheses", [])
    checked = check_proposals(proposals, db=db, until=until, fac=fac, stats=stats_pub, known_lots=known_lots(snap),
                              refuted=prior["refuted"], gate_by_stats=True)
    record["raw_citations"] = checked.raw_citations
    record["raw_citations_valid"] = checked.raw_citations_valid
    for h in checked.hypotheses:
        rk = hyp_key(h["cause_type"], h["cause_key"])
        if rk in reopen:
            stmt = h["statement"].removeprefix(REOPEN_LABEL).lstrip("：:，, ")
            h["statement"] = f"{REOPEN_LABEL}：{stmt}"[:300]
    for rank, h in enumerate(checked.hypotheses, 1):
        rk = hyp_key(h["cause_type"], h["cause_key"])
        det = {"stats": {s: stats_pub[s] for s in h["evidence_stats"]}}
        if rk in reopen:
            det["reopened"] = reopen[rk]
        row = wf.add_hypothesis(
            db, night_date=night_date, rank=rank, system=system, cause_type=h["cause_type"], cause_key=h["cause_key"],
            scope=h["scope"], statement=h["statement"], evidence_events=h["evidence_events"],
            evidence_stats=h["evidence_stats"], confidence=h["confidence"], recommend_check=h["recommend_check"],
            check_action=h["check_action"], provider=prov_name, model=model_name, request_ids=calls,
            detail=det, visible_until=until,
            ts=night_ts(night_date))
        record["hypotheses"].append({"hyp_id": row["id"], "rank": rank, **h})
    return {"record": record, "drops": checked.drops, "n_candidates": len(cands), "n_tests": m_tests}
