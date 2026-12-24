"""基线 B2：每晚把截至当晚的全部记录（异常单、事件、每班运行小时）整段交给与侦探相同的平台模型，
问「有没有共同原因」，输出同一假设格式。没有统计候选、没有口语线索聚类、不读核查任务。
代码只做与侦探相同的格式校验（引用存在且当晚可见、关键取值单一、每晚 ≤ 3 条），不按统计设门槛。
"""
from __future__ import annotations

from collections import defaultdict

from ..detective import stats as S
from ..detective.engine import TYPE_TABLE, factory_brief, night_ts, until_of
from ..detective.validate import check_proposals
from ..factory import Factory, load_factory
from ..providers.base import MAX_TOKENS, Provider
from ..tasks import workflow as wf
from ..timeline import store
from ..timeline.db import DB
from .b1 import b1_proposals, pivot_cells

SYSTEM = """你是汽车零部件车间的设备分析员。下面是截至今晚的全部设备记录。请判断这些故障背后有没有共同原因，最多提 3 条假设；没有就返回空列表。
cause_type 只能取下表之一；cause_key 只写原因本身的一个规范取值（怀疑多个就分成多条）；受影响的设备一律写进 scope.equipment，不要写进 cause_key：
{types}
每条假设至少引用 2 个记录编号（T 异常单、V 事件），只写记录里出现过的编号；evidence_stats 留空列表。
check_action 写一句设备员能照做的核查动作。
只输出 JSON：{{"hypotheses":[{{"cause_type":"","cause_key":"","scope":{{"equipment":[],"fault_categories":[]}},"statement":"","evidence_stats":[],"evidence_events":["T0001","T0002"],"confidence":"high|medium|low","recommend_check":true,"check_action":""}}]}}
{brief}"""


def _hm(iso: str | None) -> str:
    return iso[5:16].replace("T", " ") if iso else "-"


def serialize_records(db: DB, until: str) -> str:
    tix = store.list_tickets(db, until=until)
    evs = store.list_events(db, until=until)
    exp = store.list_exposure(db, until_date=until[:10])
    out = ["异常单（编号|上报时间|设备|部件|大类|停机|上报人|维修人|开始|结束|原文）："]
    for t in tix:
        ended = t.get("ended_at") if (t.get("ended_at") or "9") < until else None
        rep = t.get("repairer") if ended else None
        out.append("|".join([t["id"], _hm(t["reported_at"]), t.get("equipment") or "?", t.get("component") or "?",
                             t.get("fault_category") or "?", {True: "停", False: "未停"}.get(t.get("stopped"), "?"),
                             t.get("reporter") or "?", rep or "-", _hm(t.get("started_at")), _hm(ended),
                             (t.get("text") or "").replace("|", "／")]))
    out.append("事件（编号|时间|类型|资产|标签|属性）：")
    for e in evs:
        attrs = ",".join(f"{k}={v}" for k, v in (e.get("attrs") or {}).items())
        out.append("|".join([e["id"], _hm(e["ts"]), e["kind"], e.get("asset") or "-", e.get("label") or "", attrs]))
    out.append("每班运行小时（日期 班次：产线 [设备编号] 各设备运行小时（按编号顺序） 当班操作人；0 小时的不列）：")
    fac = load_factory()
    by: dict[tuple[str, str], dict[str, dict]] = defaultdict(dict)
    for x in exp:
        by[(x["date"], x["shift"])][x["equipment"]] = x
    for (d, s), rows in sorted(by.items()):
        parts = []
        for code, line in fac.lines.items():
            eqs = [e for e in line["equipment"] if e in rows and rows[e]["run_hours"] > 0]
            if not eqs:
                continue
            ops = sorted({rows[e]["operator"] for e in eqs if rows[e].get("operator")})
            parts.append(f"{code}[{','.join(eqs)}] " + ",".join(f"{rows[e]['run_hours']:g}" for e in eqs)
                         + (f" {'/'.join(ops)}" if ops else ""))
        if parts:
            out.append(f"{d[5:]} {s}：" + "；".join(parts))
    return "\n".join(out)


def run_night(db: DB, *, night_date: str, provider: Provider, fac: Factory | None = None, scene_id: str = "",
              night: int = 0) -> dict:
    fac = fac or load_factory()
    from ..providers.offline import B2_SKIPPED, ModelRequired, is_offline
    if is_offline(provider):
        # 统计模式（D-012）：B2 本身就是「整段交给模型」，没有模型就不运行（运行器不会排它，这里是兜底）
        raise ModelRequired(B2_SKIPPED)
    until = until_of(night_date)
    types = "\n".join(f"- {t}：{n}（取值：{k}）" for t, n, k in TYPE_TABLE)
    msgs = [{"role": "system", "content": SYSTEM.format(types=types, brief=factory_brief(fac))},
            {"role": "user", "content": f"今晚：{night_date}。\n" + serialize_records(db, until)}]

    def mock_fn():
        # 确定性替身（只证明流程可用）：对全部历史做原始计数透视
        snap = S.Snapshot(db, until, fac)
        props, _ = b1_proposals(pivot_cells(snap, fac, window_days=10_000), fac)
        for p in props:
            p["evidence_stats"] = []
        return {"hypotheses": props}

    res = provider.chat_json("baseline_b2", msgs, purpose="baseline.b2.night", max_tokens=MAX_TOKENS["baseline_b2"], mock_fn=mock_fn)
    record = {"schema_version": "nightrecord/1", "scene_id": scene_id, "system": "b2", "night": night,
              "date": night_date, "hypotheses": [], "raw_citations": 0, "raw_citations_valid": 0,
              "status": "ok", "error": None, "calls": [res.request_id]}
    if not res.ok or not isinstance(res.data, dict):
        record["status"] = "failed"
        record["error"] = res.error_code or "bad_output"
        return {"record": record, "drops": [], "n_candidates": 0, "n_tests": 0,
                "prompt_chars": sum(len(m["content"]) for m in msgs)}
    lots = [ev["attrs"]["lot"] for ev in store.list_events(db, until=until)
            if ev["kind"] == "material_change" and ev["attrs"].get("lot")]
    checked = check_proposals(res.data.get("hypotheses", []), db=db, until=until, fac=fac, stats={},
                              known_lots=lots, refuted=set(), gate_by_stats=False)
    record["raw_citations"] = checked.raw_citations
    record["raw_citations_valid"] = checked.raw_citations_valid
    for rank, h in enumerate(checked.hypotheses, 1):
        row = wf.add_hypothesis(db, night_date=night_date, rank=rank, system="b2", visible_until=until,
                                ts=night_ts(night_date), provider=res.provider, model=res.model,
                                request_ids=[res.request_id], **h)
        record["hypotheses"].append({"hyp_id": row["id"], "rank": rank, **h})
    return {"record": record, "drops": checked.drops, "n_candidates": 0, "n_tests": 0,
            "prompt_chars": sum(len(m["content"]) for m in msgs)}
