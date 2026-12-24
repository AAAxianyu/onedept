"""时间线读写。所有写入都校验设备、班次、事件类型等是否在工厂词典内。"""
from __future__ import annotations

import json

from ..factory import Factory, load_factory
from ..intake.rules import shift_from_time
from .db import DB, now_iso, parse_ts, to_iso

EVENT_KINDS = {"utility_alarm", "changeover", "param_change", "pm_service", "material_change", "ambient_reading", "note"}
ASSET_EXTRA = {"WS"}


class ValidationFailed(ValueError):
    pass


def _j(x) -> str:
    return json.dumps(x, ensure_ascii=False)


def create_ticket(db: DB, *, equipment, component, fault_category, symptom, stopped, urgency, safety: dict,
                  reported_at, reporter, text, clues, extraction: dict, source: str, synthetic: bool,
                  followup_q=None, followup_a=None, started_at=None, fac: Factory | None = None) -> dict:
    fac = fac or load_factory()
    if equipment is not None and equipment not in fac.equipment:
        raise ValidationFailed(f"未知设备 {equipment}")
    if fault_category is not None and fault_category not in fac.categories:
        raise ValidationFailed(f"未知故障大类 {fault_category}")
    if urgency not in fac.urgency_levels:
        raise ValidationFailed(f"未知紧急度 {urgency}")
    if safety.get("hit") and urgency != "high":
        raise ValidationFailed("安全兜底命中时紧急度必须为 high")
    if reporter is not None and reporter not in fac.operators:
        raise ValidationFailed(f"未知上报人代号 {reporter}")
    rep = to_iso(reported_at)
    with db.lock:
        tid, seq = db.next_id("tickets")
        db.conn.execute(
            "INSERT INTO tickets (id, seq, equipment, component, fault_category, symptom, stopped, urgency, safety_hit,"
            " safety_terms, shift, reported_at, started_at, reporter, text, followup_q, followup_a, clues, extraction,"
            " source, synthetic, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, seq, equipment, component, fault_category, symptom,
             None if stopped is None else int(bool(stopped)), urgency, int(bool(safety.get("hit"))),
             _j(safety.get("terms", [])), shift_from_time(parse_ts(rep)), rep, to_iso(started_at) or rep, reporter,
             text, followup_q, followup_a, _j(clues), _j(extraction), source, int(synthetic), "open", now_iso()))
        db.audit("ticket", tid, "create", reporter or "system", None, "open",
                 note=f"来源 {source}" + ("；安全兜底命中" if safety.get("hit") else ""), ts=rep)
        db.conn.commit()
    return get_ticket(db, tid)


def close_ticket(db: DB, ticket_id: str, *, ended_at, repairer: str | None, actor: str,
                 started_at=None, fac: Factory | None = None) -> dict:
    fac = fac or load_factory()
    t = get_ticket(db, ticket_id)
    if not t:
        raise ValidationFailed(f"没有异常单 {ticket_id}")
    if t["status"] == "closed":
        raise ValidationFailed(f"{ticket_id} 已结案")
    if repairer is not None and repairer not in fac.operators:
        raise ValidationFailed(f"未知维修人 {repairer}")
    start = to_iso(started_at) or t["started_at"] or t["reported_at"]
    end = to_iso(ended_at)
    if parse_ts(end) < parse_ts(start):
        raise ValidationFailed("结束时间早于开始时间")
    mins = round((parse_ts(end) - parse_ts(start)).total_seconds() / 60.0, 1)
    with db.lock:
        db.conn.execute("UPDATE tickets SET started_at=?, ended_at=?, downtime_min=?, repairer=?, status='closed' WHERE id=?",
                        (start, end, mins, repairer, ticket_id))
        db.audit("ticket", ticket_id, "close", actor, "open", "closed", note=f"停机 {mins} 分钟", ts=end)
        db.conn.commit()
    return get_ticket(db, ticket_id)


def add_event(db: DB, *, kind: str, asset: str | None, ts, label: str, attrs: dict | None, source: str,
              synthetic: bool, fac: Factory | None = None) -> dict:
    fac = fac or load_factory()
    if kind not in EVENT_KINDS:
        raise ValidationFailed(f"未知事件类型 {kind}")
    if asset is not None and asset not in fac.equipment and asset not in fac.assets and asset not in ASSET_EXTRA:
        raise ValidationFailed(f"未知设备或设施 {asset}")
    iso = to_iso(ts)
    with db.lock:
        vid, seq = db.next_id("events")
        db.conn.execute("INSERT INTO events (id, seq, kind, asset, ts, shift, label, attrs, source, synthetic, created_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (vid, seq, kind, asset, iso, shift_from_time(parse_ts(iso)), label, _j(attrs or {}), source,
                         int(synthetic), now_iso()))
        db.conn.commit()
    return db.one("SELECT * FROM events WHERE id=?", (vid,))


def upsert_exposure(db: DB, rows: list[dict], *, source: str, synthetic: bool, fac: Factory | None = None) -> int:
    fac = fac or load_factory()
    with db.lock:
        for r in rows:
            if r["equipment"] not in fac.equipment:
                raise ValidationFailed(f"未知设备 {r['equipment']}")
            if r["shift"] not in fac.shifts:
                raise ValidationFailed(f"未知班次 {r['shift']}")
            if not (0 <= float(r["run_hours"]) <= 8):
                raise ValidationFailed("run_hours 须在 0–8 之间")
            if r.get("operator") is not None and r["operator"] not in fac.operators:
                raise ValidationFailed(f"未知操作人 {r['operator']}")
            db.conn.execute(
                "INSERT INTO exposure (date, shift, equipment, run_hours, output, operator, source, synthetic) VALUES (?,?,?,?,?,?,?,?)"
                " ON CONFLICT(date, shift, equipment) DO UPDATE SET run_hours=excluded.run_hours, output=excluded.output,"
                " operator=excluded.operator, source=excluded.source, synthetic=excluded.synthetic",
                (str(r["date"]), r["shift"], r["equipment"], float(r["run_hours"]), r.get("output"), r.get("operator"),
                 source, int(synthetic)))
        db.conn.commit()
    return len(rows)


def get_ticket(db: DB, tid: str) -> dict | None:
    t = db.one("SELECT * FROM tickets WHERE id=?", (tid,))
    return _decode_ticket(t) if t else None


def _decode_ticket(t: dict) -> dict:
    t = dict(t)
    for k in ("safety_terms", "clues", "extraction"):
        if t.get(k):
            t[k] = json.loads(t[k])
    if t.get("stopped") is not None:
        t["stopped"] = bool(t["stopped"])
    t["safety_hit"] = bool(t["safety_hit"])
    t["synthetic"] = bool(t["synthetic"])
    return t


def list_tickets(db: DB, *, until: str | None = None, since: str | None = None, equipment: str | None = None,
                 limit: int | None = None) -> list[dict]:
    sql, args = "SELECT * FROM tickets WHERE 1=1", []
    if since:
        sql += " AND reported_at >= ?"
        args.append(since)
    if until:
        sql += " AND reported_at < ?"
        args.append(until)
    if equipment:
        sql += " AND equipment = ?"
        args.append(equipment)
    sql += " ORDER BY reported_at, seq"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return [_decode_ticket(t) for t in db.q(sql, args)]


def list_events(db: DB, *, until: str | None = None, since: str | None = None) -> list[dict]:
    sql, args = "SELECT * FROM events WHERE 1=1", []
    if since:
        sql += " AND ts >= ?"
        args.append(since)
    if until:
        sql += " AND ts < ?"
        args.append(until)
    rows = db.q(sql + " ORDER BY ts, seq", args)
    for r in rows:
        r["attrs"] = json.loads(r["attrs"] or "{}")
        r["synthetic"] = bool(r["synthetic"])
    return rows


def list_exposure(db: DB, *, until_date: str | None = None, since_date: str | None = None) -> list[dict]:
    sql, args = "SELECT * FROM exposure WHERE 1=1", []
    if since_date:
        sql += " AND date >= ?"
        args.append(since_date)
    if until_date:
        sql += " AND date < ?"
        args.append(until_date)
    return db.q(sql + " ORDER BY date, shift, equipment", args)


def record_exists(db: DB, rid: str, until: str | None = None) -> bool:
    """侦探引用校验：编号存在且（给定 until 时）在截止时间之前可见。"""
    if rid.startswith("T"):
        r = db.one("SELECT reported_at AS ts FROM tickets WHERE id=?", (rid,))
    elif rid.startswith("V"):
        r = db.one("SELECT ts FROM events WHERE id=?", (rid,))
    else:
        return False
    if not r:
        return False
    return until is None or r["ts"] < until
