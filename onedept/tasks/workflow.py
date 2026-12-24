"""假设 → 核查任务 → 结果 → 证实/证伪/待定 → 措施 → 生效。全部状态变更写 audit 表留痕。

硬约束（代码强制）：
- 派单对象、是否证实、是否整改由人确认：这些步骤的 actor 必须是工厂人员代号（OP/MT/EQ），不能是 system/detective。
- 没有核查结果（result_text）不得标证实；判定只能经任务结果确认。
- 措施只能针对已证实的假设；人可以显式选择「未经证实先行整改」，但必须写明理由，留痕。
- 每晚每个系统的假设最多 3 条。
"""
from __future__ import annotations

import json
import re

from ..factory import Factory, load_factory
from ..providers.base import MAX_TOKENS, Provider
from ..timeline import store
from ..timeline.db import DB, now_iso, to_iso

SYSTEM_ACTORS = {"system", "detective", "b1", "b2", "b3", "runner"}
HYP_STATUSES = {"proposed", "dispatched", "confirmed", "refuted", "inconclusive", "dismissed"}
VERDICTS = ("confirmed", "refuted", "inconclusive")
MAX_PER_NIGHT = 3


class WorkflowError(ValueError):
    pass


def _human(actor: str, fac: Factory) -> None:
    if actor in SYSTEM_ACTORS or actor not in fac.operators:
        raise WorkflowError(f"这一步必须由人确认（工厂人员代号），收到 {actor!r}")


def _j(x) -> str:
    return json.dumps(x, ensure_ascii=False)


# ---------------------------------------------------------------- 假设

def add_hypothesis(db: DB, *, night_date: str, rank: int, system: str, cause_type: str, cause_key: str,
                   scope: dict, statement: str, evidence_events: list[str], evidence_stats: list[str],
                   confidence: str, recommend_check: bool, check_action: str | None = None,
                   provider: str | None = None, model: str | None = None, request_ids: list[str] | None = None,
                   detail: dict | None = None, visible_until: str | None = None, ts: str | None = None) -> dict:
    if system not in ("detective", "b1", "b2", "b3"):
        raise WorkflowError(f"未知系统 {system}")
    if not 1 <= rank <= MAX_PER_NIGHT:
        raise WorkflowError("rank 须在 1–3")
    n = db.one("SELECT COUNT(*) AS n FROM hypotheses WHERE night_date=? AND system=?", (night_date, system))["n"]
    if n >= MAX_PER_NIGHT:
        raise WorkflowError(f"{night_date} {system} 已有 {MAX_PER_NIGHT} 条假设，达到上限")
    for rid in evidence_events:
        if not store.record_exists(db, rid, visible_until):
            raise WorkflowError(f"证据编号 {rid} 不存在或当晚不可见")
    if confidence not in ("high", "medium", "low"):
        raise WorkflowError("confidence 须为 high/medium/low")
    with db.lock:
        hid, seq = db.next_id("hypotheses")
        t = ts or now_iso()
        db.conn.execute(
            "INSERT INTO hypotheses (id, seq, night_date, rank, system, cause_type, cause_key, scope, statement,"
            " evidence_events, evidence_stats, confidence, recommend_check, check_action, status, provider, model,"
            " request_ids, detail, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (hid, seq, night_date, rank, system, cause_type, cause_key, _j(scope), statement, _j(evidence_events),
             _j(evidence_stats), confidence, int(bool(recommend_check)), check_action, "proposed", provider, model,
             _j(request_ids or []), _j(detail or {}), t, t))
        db.audit("hypothesis", hid, "propose", system, None, "proposed", note=f"第{rank}条", ts=t)
        db.conn.commit()
    return get_hypothesis(db, hid)


def get_hypothesis(db: DB, hid: str) -> dict | None:
    h = db.one("SELECT * FROM hypotheses WHERE id=?", (hid,))
    if not h:
        return None
    for k in ("scope", "evidence_events", "evidence_stats", "request_ids", "detail"):
        h[k] = json.loads(h[k] or "null")
    h["recommend_check"] = bool(h["recommend_check"])
    return h


def list_hypotheses(db: DB, system: str | None = None, night_date: str | None = None) -> list[dict]:
    sql, args = "SELECT id FROM hypotheses WHERE 1=1", []
    if system:
        sql += " AND system=?"
        args.append(system)
    if night_date:
        sql += " AND night_date=?"
        args.append(night_date)
    return [get_hypothesis(db, r["id"]) for r in db.q(sql + " ORDER BY seq", args)]


def _set_hyp_status(db: DB, hid: str, to: str, actor: str, note: str | None = None, ts: str | None = None) -> None:
    h = db.one("SELECT status FROM hypotheses WHERE id=?", (hid,))
    t = ts or now_iso()
    db.conn.execute("UPDATE hypotheses SET status=?, updated_at=? WHERE id=?", (to, t, hid))
    db.audit("hypothesis", hid, "status", actor, h["status"], to, note=note, ts=t)


def dismiss_hypothesis(db: DB, hid: str, actor: str, note: str, fac: Factory | None = None, ts: str | None = None) -> dict:
    fac = fac or load_factory()
    _human(actor, fac)
    h = get_hypothesis(db, hid)
    if not h:
        raise WorkflowError(f"没有假设 {hid}")
    if h["status"] not in ("proposed", "inconclusive"):
        raise WorkflowError(f"{hid} 状态为 {h['status']}，不能驳回")
    with db.lock:
        _set_hyp_status(db, hid, "dismissed", actor, note, ts)
        db.conn.commit()
    return get_hypothesis(db, hid)


# ---------------------------------------------------------------- 核查任务

def propose_task(db: DB, hid: str, what: str, *, assignee: str | None = None, shift: str | None = None,
                 due: str | None = None, actor: str = "system", ts: str | None = None) -> dict:
    h = get_hypothesis(db, hid)
    if not h:
        raise WorkflowError(f"没有假设 {hid}")
    if h["status"] not in ("proposed", "inconclusive"):
        raise WorkflowError(f"{hid} 状态为 {h['status']}，不能再派核查")
    open_ = db.one("SELECT id FROM tasks WHERE hypothesis_id=? AND status IN ('proposed','assigned','reported')", (hid,))
    if open_:
        raise WorkflowError(f"{hid} 已有未完成的核查任务 {open_['id']}")
    with db.lock:
        kid, seq = db.next_id("tasks")
        t = ts or now_iso()
        db.conn.execute("INSERT INTO tasks (id, seq, hypothesis_id, what, assignee, shift, due, status, created_at, updated_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?)", (kid, seq, hid, what, assignee, shift, to_iso(due) if due else None,
                                                          "proposed", t, t))
        db.audit("task", kid, "propose", actor, None, "proposed", note=f"核查 {hid}", ts=t)
        db.conn.commit()
    return get_task(db, kid)


def assign_task(db: DB, kid: str, *, assignee: str, shift: str | None, due: str | None, actor: str,
                fac: Factory | None = None, ts: str | None = None) -> dict:
    fac = fac or load_factory()
    _human(actor, fac)
    if assignee not in fac.operators:
        raise WorkflowError(f"未知执行人 {assignee}")
    if shift is not None and shift not in fac.shifts:
        raise WorkflowError(f"未知班次 {shift}")
    k = get_task(db, kid)
    if not k or k["status"] != "proposed":
        raise WorkflowError(f"{kid} 不在待派状态")
    t = ts or now_iso()
    with db.lock:
        db.conn.execute("UPDATE tasks SET assignee=?, shift=?, due=?, status='assigned', updated_at=? WHERE id=?",
                        (assignee, shift, to_iso(due) if due else None, t, kid))
        db.audit("task", kid, "assign", actor, "proposed", "assigned", note=f"派给 {assignee}", ts=t)
        _set_hyp_status(db, k["hypothesis_id"], "dispatched", actor, note=f"核查任务 {kid}", ts=t)
        db.conn.commit()
    return get_task(db, kid)


CONFIRM_PAT = r"(确实|证实|果然|没错|对的|是这样|查到了|找到了|有问题|就是它|属实|吻合|对上了)"
REFUTE_PAT = r"(没(有)?(发现)?(什么)?(问题|异常)|一切正常|都正常|正常的|排除|不是这个|不是它|对不上|没关系|无关)"
UNSURE_PAT = r"(不确定|说不好|说不准|看不出|没查完|待定|下次再|还没|不好说|没法确认|吃不准)"


def rule_verdict(text: str) -> str:
    t = re.sub(r"\s+", "", text or "")
    if re.search(UNSURE_PAT, t):
        return "inconclusive"
    if re.search(REFUTE_PAT, t):
        return "refuted"
    if re.search(CONFIRM_PAT, t):
        return "confirmed"
    return "inconclusive"


def report_task_result(db: DB, kid: str, *, result_text: str, result_by: str, provider: Provider | None,
                       fac: Factory | None = None, ts: str | None = None) -> dict:
    """核查结果（口述或文字）入账，系统给出建议判定；最终判定由人确认。"""
    fac = fac or load_factory()
    if result_by not in fac.operators:
        raise WorkflowError(f"未知回报人 {result_by}")
    k = get_task(db, kid)
    if not k or k["status"] not in ("assigned",):
        raise WorkflowError(f"{kid} 不在执行中，不能回报结果")
    if not (result_text or "").strip():
        raise WorkflowError("核查结果为空")
    h = get_hypothesis(db, k["hypothesis_id"])
    suggested = rule_verdict(result_text)
    if provider is not None and getattr(provider, "name", None) != "offline":   # 统计模式只用规则建议
        msgs = [{"role": "system", "content": "判断设备核查回报是否证实了待核查的假设。只输出 JSON："
                                              "{\"verdict\": \"confirmed|refuted|inconclusive\", \"quote\": 原文依据片段}。"
                                              "回报含糊或没查完就判 inconclusive。"},
                {"role": "user", "content": f"待核查：{h['statement']}\n核查内容：{k['what']}\n回报原文：{result_text}"}]
        res = provider.chat_json("verify_parse", msgs, purpose="tasks.verify_parse", max_tokens=MAX_TOKENS["verify_parse"],
                                 mock_fn=lambda: {"verdict": rule_verdict(result_text), "quote": result_text[:30]})
        if res.ok and isinstance(res.data, dict) and res.data.get("verdict") in VERDICTS:
            suggested = res.data["verdict"]
    t = ts or now_iso()
    with db.lock:
        db.conn.execute("UPDATE tasks SET result_text=?, result_by=?, result_at=?, suggested_verdict=?, status='reported',"
                        " updated_at=? WHERE id=?", (result_text.strip()[:500], result_by, t, suggested, t, kid))
        db.audit("task", kid, "report", result_by, "assigned", "reported", note=f"系统建议判定 {suggested}", ts=t)
        db.conn.commit()
    return get_task(db, kid)


def confirm_verdict(db: DB, kid: str, *, verdict: str, actor: str, fac: Factory | None = None,
                    ts: str | None = None) -> dict:
    fac = fac or load_factory()
    _human(actor, fac)
    if verdict not in VERDICTS:
        raise WorkflowError(f"判定须为 {VERDICTS}")
    k = get_task(db, kid)
    if not k:
        raise WorkflowError(f"没有任务 {kid}")
    if k["status"] != "reported" or not (k.get("result_text") or "").strip():
        raise WorkflowError("没有核查结果，不能判定（没有结果不得标证实）")
    t = ts or now_iso()
    with db.lock:
        db.conn.execute("UPDATE tasks SET verdict=?, decided_by=?, status='closed', updated_at=? WHERE id=?",
                        (verdict, actor, t, kid))
        note = f"人确认判定 {verdict}（系统建议 {k['suggested_verdict']}）"
        db.audit("task", kid, "verdict", actor, "reported", "closed", note=note, ts=t)
        _set_hyp_status(db, k["hypothesis_id"], verdict, actor, note=f"依据核查任务 {kid}", ts=t)
        db.conn.commit()
    return get_task(db, kid)


def cancel_task(db: DB, kid: str, *, actor: str, note: str, fac: Factory | None = None, ts: str | None = None) -> dict:
    fac = fac or load_factory()
    _human(actor, fac)
    k = get_task(db, kid)
    if not k or k["status"] not in ("proposed", "assigned"):
        raise WorkflowError(f"{kid} 不能取消")
    t = ts or now_iso()
    with db.lock:
        db.conn.execute("UPDATE tasks SET status='cancelled', updated_at=? WHERE id=?", (t, kid))
        db.audit("task", kid, "cancel", actor, k["status"], "cancelled", note=note, ts=t)
        h = get_hypothesis(db, k["hypothesis_id"])
        if h["status"] == "dispatched":
            _set_hyp_status(db, h["id"], "proposed", actor, note=f"任务 {kid} 取消", ts=t)
        db.conn.commit()
    return get_task(db, kid)


def get_task(db: DB, kid: str) -> dict | None:
    return db.one("SELECT * FROM tasks WHERE id=?", (kid,))


def list_tasks(db: DB) -> list[dict]:
    return db.q("SELECT * FROM tasks ORDER BY seq")


# ---------------------------------------------------------------- 措施

def propose_measure(db: DB, hid: str, *, content: str, kind: str | None, actor: str = "detective",
                    fix_ref: str | None = None, scope: dict | None = None, ts: str | None = None) -> dict:
    h = get_hypothesis(db, hid)
    if not h:
        raise WorkflowError(f"没有假设 {hid}")
    with db.lock:
        mid, seq = db.next_id("measures")
        t = ts or now_iso()
        db.conn.execute("INSERT INTO measures (id, seq, hypothesis_id, content, kind, status, fix_ref, scope, created_at,"
                        " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (mid, seq, hid, content, kind, "proposed", fix_ref, _j(scope or h["scope"]), t, t))
        db.audit("measure", mid, "propose", actor, None, "proposed", note=f"针对 {hid}", ts=t)
        db.conn.commit()
    return get_measure(db, mid)


def decide_measure(db: DB, mid: str, *, owner: str, effective_at: str, actor: str, content: str | None = None,
                   allow_unconfirmed: bool = False, note: str | None = None, fac: Factory | None = None,
                   ts: str | None = None) -> dict:
    fac = fac or load_factory()
    _human(actor, fac)
    if owner not in fac.operators:
        raise WorkflowError(f"未知负责人 {owner}")
    m = get_measure(db, mid)
    if not m or m["status"] != "proposed":
        raise WorkflowError(f"{mid} 不在待决定状态")
    h = get_hypothesis(db, m["hypothesis_id"])
    unconfirmed_note = None
    if h["status"] != "confirmed":
        if not allow_unconfirmed or not (note or "").strip():
            raise WorkflowError(f"假设 {h['id']} 未证实（{h['status']}），不能整改；如需先行整改须写明理由")
        unconfirmed_note = note.strip()
    t = ts or now_iso()
    task = db.one("SELECT id FROM tasks WHERE hypothesis_id=? AND verdict='confirmed' ORDER BY seq DESC", (h["id"],))
    with db.lock:
        db.conn.execute("UPDATE measures SET owner=?, effective_at=?, decided_by=?, status='decided', content=?,"
                        " task_id=?, unconfirmed_note=?, updated_at=? WHERE id=?",
                        (owner, to_iso(effective_at), actor, content or m["content"], task["id"] if task else None,
                         unconfirmed_note, t, mid))
        db.audit("measure", mid, "decide", actor, "proposed", "decided",
                 note=("未经证实先行整改：" + unconfirmed_note) if unconfirmed_note else f"负责人 {owner}", ts=t)
        db.conn.commit()
    return get_measure(db, mid)


def revoke_measure(db: DB, mid: str, *, actor: str, note: str, fac: Factory | None = None, ts: str | None = None) -> dict:
    fac = fac or load_factory()
    _human(actor, fac)
    m = get_measure(db, mid)
    if not m or m["status"] not in ("proposed", "decided"):
        raise WorkflowError(f"{mid} 不能撤销")
    t = ts or now_iso()
    with db.lock:
        db.conn.execute("UPDATE measures SET status='revoked', updated_at=? WHERE id=?", (t, mid))
        db.audit("measure", mid, "revoke", actor, m["status"], "revoked", note=note, ts=t)
        db.conn.commit()
    return get_measure(db, mid)


def get_measure(db: DB, mid: str) -> dict | None:
    m = db.one("SELECT * FROM measures WHERE id=?", (mid,))
    if m and m.get("scope"):
        m["scope"] = json.loads(m["scope"])
    return m


def list_measures(db: DB) -> list[dict]:
    return [get_measure(db, r["id"]) for r in db.q("SELECT id FROM measures ORDER BY seq")]


def audit_trail(db: DB, entity_id: str | None = None) -> list[dict]:
    if entity_id:
        return db.q("SELECT * FROM audit WHERE entity_id=? ORDER BY id", (entity_id,))
    return db.q("SELECT * FROM audit ORDER BY id")
