"""上报流水线：文字（或转写后的文字）→ 安全兜底（确定性，先跑）→ 字段抽取 → 最多追问一项 → 建异常单。

安全（D-020，v1.1）：最终安全 = 词表命中 OR 抽取模型判为安全；安全为真时紧急度一律 high。
追问由代码判定：设备无法确定 → 问设备（优先）；设备清楚但完全没说现象 → 问现象。「没说现象」：
去掉设备说法和笼统说法后什么都不剩（确定性判断，优先），或模型判 symptom_stated = false。安全为真时
危险本身就是现象，不问现象。每单最多 1 次；回答后若仍缺，照样建单并标「待补充」，不再追问。
"""
from __future__ import annotations

import datetime as dt
import json
import uuid
from dataclasses import dataclass

from ..factory import Factory, load_factory
from ..providers.base import Provider
from ..safety import safety
from ..timeline import store
from ..timeline.db import DB, CST, now_iso, to_iso
from . import rules
from .extract import Extraction, extract

QUESTIONS = {
    "equipment": "请问是哪台设备？说编号或叫法就行，比如「3号注塑机」。",
    "symptom": "请问具体是什么现象？比如报警、异响、漏油、产品不良。",
}


def followup_field(ex: Extraction, text: str, safety_hit: bool, fac: Factory) -> str | None:
    """要追问哪一项（每单最多一次）。设备缺失优先；设备清楚时，没说现象才问现象（D-020）。"""
    if ex.equipment is None:
        return "equipment"
    if safety_hit:
        return None
    if rules.vague_only(text, fac):
        return "symptom"
    if rules.has_symptom_evidence(text, fac):
        return None
    if ex.symptom_stated is False:
        return "symptom"
    if not ex.symptom and ex.component is None and ex.fault_category is None:
        return "symptom"
    return None


@dataclass
class IntakeResult:
    status: str                  # "need_followup" | "created"
    draft_id: str | None = None
    question: str | None = None
    field: str | None = None
    ticket: dict | None = None
    safety: dict | None = None
    extraction: dict | None = None


def _create(db: DB, payload: dict, ex: Extraction, saf: dict, full_text: str, *, followup_q=None, followup_a=None,
            fac: Factory) -> dict:
    urgency = "high" if saf["hit"] else ex.urgency
    extraction = ex.to_dict()
    pending = followup_field(ex, full_text, saf["hit"], fac)
    if pending:
        extraction["pending_field"] = pending  # 「待补充」
    return store.create_ticket(
        db, equipment=ex.equipment, component=ex.component, fault_category=ex.fault_category, symptom=ex.symptom,
        stopped=ex.stopped, urgency=urgency, safety=saf, reported_at=payload["reported_at"],
        reporter=payload.get("reporter"), text=payload["text"], clues=ex.clues, extraction=extraction,
        source=payload.get("source", "manual"), synthetic=bool(payload.get("synthetic")),
        followup_q=followup_q, followup_a=followup_a, fac=fac)


def submit_report(db: DB, provider: Provider, *, text: str, reporter: str | None = None,
                  reported_at: dt.datetime | str | None = None, source: str = "manual", synthetic: bool = False,
                  allow_followup: bool = True, fac: Factory | None = None) -> IntakeResult:
    fac = fac or load_factory()
    text = (text or "").strip()
    if not text:
        raise store.ValidationFailed("上报内容为空")
    if len(text) > 500:
        raise store.ValidationFailed("上报内容过长（> 500 字）")
    rep_at = to_iso(reported_at) if reported_at else now_iso()
    rep_dt = dt.datetime.fromisoformat(rep_at)
    sres = safety.check(text)
    ex = extract(text, reporter, rep_dt, provider, fac)
    saf = safety.combine(sres, ex.safety_model, ex.safety_category)
    payload = {"text": text, "reporter": reporter, "reported_at": rep_at, "source": source, "synthetic": synthetic,
               "extraction": ex.to_dict(), "safety": saf}
    field = followup_field(ex, text, saf["hit"], fac) if allow_followup else None
    if field:
        did = "D" + uuid.uuid4().hex[:10]
        with db.lock:
            db.conn.execute("INSERT INTO intake_drafts (id, payload, question, field, status, created_at) VALUES (?,?,?,?,?,?)",
                            (did, json.dumps(payload, ensure_ascii=False), QUESTIONS[field], field, "waiting", now_iso()))
            db.conn.commit()
        return IntakeResult(status="need_followup", draft_id=did, question=QUESTIONS[field], field=field,
                            safety=saf, extraction=ex.to_dict())
    t = _create(db, payload, ex, saf, text, fac=fac)
    return IntakeResult(status="created", ticket=t, safety=saf, extraction=ex.to_dict())


def answer_followup(db: DB, provider: Provider, draft_id: str, answer: str, fac: Factory | None = None) -> IntakeResult:
    fac = fac or load_factory()
    d = db.one("SELECT * FROM intake_drafts WHERE id=?", (draft_id,))
    if not d:
        raise store.ValidationFailed(f"没有待追问的草稿 {draft_id}")
    if d["status"] != "waiting":
        raise store.ValidationFailed(f"草稿 {draft_id} 已处理")
    payload = json.loads(d["payload"])
    answer = (answer or "").strip()[:200]
    rep_dt = dt.datetime.fromisoformat(payload["reported_at"])
    # 只拼回答本身：追问句里的示例设备不能混进抽取（否则会被当成设备说法）
    combined = f"{payload['text']}（补充：{answer}）"
    sres = safety.check(payload["text"] + " " + answer)
    ex = Extraction.from_dict(payload["extraction"])
    if d["field"] == "equipment":
        eq, _ = rules.resolve_equipment(answer, payload.get("reporter"), fac, rules.shift_from_time(rep_dt))
        if eq:
            ex.equipment = eq
            ex.corrections.append("equipment:追问回答（别名解析）")
            ex.component = ex.component if ex.component in fac.components_for(eq) else rules.guess_component(payload["text"], eq, fac)
            if ex.component:
                ex.fault_category = fac.mode_for(eq, ex.component).category
        else:
            ex2 = extract(combined, payload.get("reporter"), rep_dt, provider, fac)
            ex2.request_ids = ex.request_ids + ex2.request_ids
            ex2.fallback_reasons = ex.fallback_reasons + ex2.fallback_reasons
            ex = ex2
    else:
        ex2 = extract(combined, payload.get("reporter"), rep_dt, provider, fac)
        ex2.request_ids = ex.request_ids + ex2.request_ids
        ex2.fallback_reasons = ex.fallback_reasons + ex2.fallback_reasons
        ex = ex2
    # 重新抽取时模型看到了原文 + 回答；设备由别名解析时沿用第一次抽取的判断。第一次已判安全的，不因重新抽取撤销
    prev = Extraction.from_dict(payload["extraction"])
    if prev.safety_model is True and ex.safety_model is not True:
        ex.safety_model, ex.safety_category = True, prev.safety_category
        ex.corrections.append("safety:沿用第一次抽取的模型安全判断")
    if ex.safety_model is True:
        ex.urgency = "high"
    saf = safety.combine(sres, ex.safety_model, ex.safety_category)
    with db.lock:
        db.conn.execute("UPDATE intake_drafts SET status='answered' WHERE id=?", (draft_id,))
        db.conn.commit()
    t = _create(db, payload, ex, saf, combined, followup_q=d["question"], followup_a=answer, fac=fac)
    return IntakeResult(status="created", ticket=t, safety=saf, extraction=ex.to_dict())
