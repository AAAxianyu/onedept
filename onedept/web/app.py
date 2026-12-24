"""产品入口（HTTP API + 静态单页）。评测运行器与判题器也走这里，不绕过参数校验。"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import config
from ..detective import nightly
from ..effect import compare as effect
from ..factory import load_factory
from ..intake import pipeline
from ..providers import calllog
from ..providers.base import BALANCE_REASON, BudgetExceeded, InsufficientBalance, Provider, ProviderError, get_provider
from ..providers.offline import ModelRequired
from ..tasks import workflow as wf
from ..timeline import store
from ..timeline.db import DB

STATIC = Path(__file__).with_name("static")


class ReportIn(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    reporter: Optional[str] = None
    reported_at: Optional[dt.datetime] = None
    source: Literal["manual", "voice", "sim", "import"] = "manual"
    synthetic: bool = False
    allow_followup: bool = True


class AnswerIn(BaseModel):
    answer: str = Field(min_length=1, max_length=200)


class CloseIn(BaseModel):
    ended_at: dt.datetime
    started_at: Optional[dt.datetime] = None
    repairer: Optional[str] = None
    actor: str


class EventIn(BaseModel):
    kind: str
    asset: Optional[str] = None
    ts: dt.datetime
    label: str = Field(max_length=60)
    attrs: dict[str, Any] = Field(default_factory=dict)
    source: Literal["manual", "sim", "import", "sensor"] = "manual"
    synthetic: bool = False


class ExposureRowIn(BaseModel):
    date: dt.date
    shift: Literal["A", "B", "C"]
    equipment: str
    run_hours: float = Field(ge=0, le=8)
    output: Optional[int] = Field(default=None, ge=0)
    operator: Optional[str] = None


class ExposureIn(BaseModel):
    rows: list[ExposureRowIn]
    source: Literal["manual", "sim", "import"] = "manual"
    synthetic: bool = False


class TaskIn(BaseModel):
    what: str = Field(min_length=2, max_length=200)
    assignee: Optional[str] = None
    shift: Optional[Literal["A", "B", "C"]] = None
    due: Optional[dt.datetime] = None
    actor: str = "system"
    ts: Optional[dt.datetime] = None


class AssignIn(BaseModel):
    assignee: str
    shift: Optional[Literal["A", "B", "C"]] = None
    due: Optional[dt.datetime] = None
    actor: str
    ts: Optional[dt.datetime] = None


class ResultIn(BaseModel):
    result_text: str = Field(min_length=1, max_length=500)
    result_by: str
    ts: Optional[dt.datetime] = None


class VerdictIn(BaseModel):
    verdict: Literal["confirmed", "refuted", "inconclusive"]
    actor: str
    ts: Optional[dt.datetime] = None


class MeasureIn(BaseModel):
    content: str = Field(min_length=2, max_length=200)
    kind: Optional[str] = None
    fix_ref: Optional[str] = None
    actor: str = "detective"
    ts: Optional[dt.datetime] = None


class DecideIn(BaseModel):
    owner: str
    effective_at: dt.datetime
    actor: str
    content: Optional[str] = None
    allow_unconfirmed: bool = False
    note: Optional[str] = None
    ts: Optional[dt.datetime] = None


class DismissIn(BaseModel):
    actor: str
    note: str = Field(min_length=1, max_length=200)


class NightRunIn(BaseModel):
    system: Literal["detective", "b1", "b2", "b3"]
    night_date: dt.date
    scene_id: str = Field(default="", max_length=40)
    night: int = Field(default=0, ge=0)


class SettingsIn(BaseModel):
    price_per_downtime_hour: Optional[float] = Field(default=None, ge=0, le=1_000_000)


def _iso(x: dt.datetime | None) -> str | None:
    return store.to_iso(x) if x else None


def create_app(db_path: str | None = None, provider: Provider | None = None, run_id: str | None = None) -> FastAPI:
    """run_id：本进程调用日志里的运行编号（缺省 adhoc-随机）；录演示片段时指定，便于在日志里对上（D-028）。"""
    app = FastAPI(title="一人设备部 · 车间时间线", version="0.1.0")
    db = DB(db_path or str(config.DATA_DIR / "onedept.db"))
    fac = load_factory()
    state = {"provider": provider}

    def prov() -> Provider:
        if state["provider"] is None:
            state["provider"] = get_provider(run_id=run_id)
        return state["provider"]

    app.state.db = db
    app.state.fac = fac
    app.state.get_provider = prov

    def guard(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except (store.ValidationFailed, wf.WorkflowError) as e:
            raise HTTPException(status_code=422, detail=str(e))
        except BudgetExceeded as e:     # 本地花费上限或平台余额不足（D-017 §2b）：detail 以中止原因开头
            reason = BALANCE_REASON if isinstance(e, InsufficientBalance) else "花费上限"
            raise HTTPException(status_code=402, detail=f"{reason}：{e}")
        except ProviderError as e:
            raise HTTPException(status_code=503, detail=f"模型服务不可用：{e.code}")
        except ModelRequired as e:
            raise HTTPException(status_code=409, detail=f"统计模式：{e}")

    @app.get("/api/health")
    def health():
        p = prov()
        from ..providers.offline import OFFLINE_BADGE, OFFLINE_NOTE
        badge = {"gateway": "平台模型", "offline": OFFLINE_BADGE}.get(p.name, "mock 演示")
        return {"ok": True, "provider": p.name, "factory": fac.factory_id, "synthetic_factory": True, "badge": badge,
                "platform_note": "经 OpenCSG AI Gateway 调用平台模型（平台指向以主办方通知为准）" if p.name == "gateway"
                else OFFLINE_NOTE if p.name == "offline"
                else "当前为 mock：流程演示，模型输出为确定性替身，不作材料"}

    @app.get("/api/factory")
    def factory():
        return fac.data

    # ---------------- 上报 ----------------
    @app.post("/api/reports")
    def submit(r: ReportIn):
        res = guard(pipeline.submit_report, db, prov(), text=r.text, reporter=r.reporter, reported_at=r.reported_at,
                    source=r.source, synthetic=r.synthetic, allow_followup=r.allow_followup, fac=fac)
        return res.__dict__

    @app.post("/api/reports/{draft_id}/answer")
    def answer(draft_id: str, a: AnswerIn):
        return guard(pipeline.answer_followup, db, prov(), draft_id, a.answer, fac=fac).__dict__

    @app.post("/api/reports/audio")
    async def submit_audio(file: UploadFile = File(...), reporter: Optional[str] = Form(None),
                           reported_at: Optional[str] = Form(None)):
        audio = await file.read()
        if not audio or len(audio) > 10 * 1024 * 1024:
            raise HTTPException(422, "音频为空或超过 10 MB")
        if prov().name == "offline":
            raise HTTPException(409, "统计模式：语音转写需平台模型，请改用文字上报")
        digest = hashlib.sha256(audio).hexdigest()
        mock_map = _mock_asr_map()
        res = guard(prov().transcribe, audio, file.filename or "audio.wav", purpose="intake.asr",
                    mock_fn=lambda: mock_map[digest])
        if not res.ok or not isinstance(res.data, str) or not res.data.strip():
            raise HTTPException(422, "转写失败，请改用文字上报")
        out = guard(pipeline.submit_report, db, prov(), text=res.data.strip(), reporter=reporter,
                    reported_at=reported_at, source="voice", fac=fac)
        d = out.__dict__
        d["transcript"] = res.data.strip()
        d["asr"] = res.public()
        return d

    @app.post("/api/tickets/{tid}/close")
    def close(tid: str, c: CloseIn):
        return guard(store.close_ticket, db, tid, ended_at=c.ended_at, repairer=c.repairer, actor=c.actor,
                     started_at=c.started_at, fac=fac)

    @app.get("/api/tickets")
    def tickets(since: Optional[str] = None, until: Optional[str] = None, equipment: Optional[str] = None,
                limit: int = 500):
        return store.list_tickets(db, since=since, until=until, equipment=equipment, limit=limit)

    @app.get("/api/tickets/{tid}")
    def ticket(tid: str):
        t = store.get_ticket(db, tid)
        if not t:
            raise HTTPException(404, "没有这张异常单")
        return t

    # ---------------- 事件与暴露量 ----------------
    @app.post("/api/events")
    def event(e: EventIn):
        return guard(store.add_event, db, kind=e.kind, asset=e.asset, ts=e.ts, label=e.label, attrs=e.attrs,
                     source=e.source, synthetic=e.synthetic, fac=fac)

    @app.get("/api/events")
    def events(since: Optional[str] = None, until: Optional[str] = None):
        return store.list_events(db, since=since, until=until)

    @app.post("/api/exposure")
    def exposure(x: ExposureIn):
        n = guard(store.upsert_exposure, db, [r.model_dump() for r in x.rows], source=x.source,
                  synthetic=x.synthetic, fac=fac)
        return {"rows": n}

    @app.get("/api/exposure")
    def exposure_list(since: Optional[str] = None, until: Optional[str] = None):
        return store.list_exposure(db, since_date=since, until_date=until)

    # ---------------- 假设、任务、措施 ----------------
    @app.get("/api/hypotheses")
    def hyps(system: Optional[str] = None, night_date: Optional[str] = None):
        return wf.list_hypotheses(db, system, night_date)

    @app.post("/api/hypotheses/{hid}/dismiss")
    def dismiss(hid: str, d: DismissIn):
        return guard(wf.dismiss_hypothesis, db, hid, d.actor, d.note, fac=fac)

    @app.post("/api/hypotheses/{hid}/tasks")
    def new_task(hid: str, t: TaskIn):
        return guard(wf.propose_task, db, hid, t.what, assignee=t.assignee, shift=t.shift, due=_iso(t.due),
                     actor=t.actor, ts=_iso(t.ts))

    @app.post("/api/tasks/{kid}/assign")
    def assign(kid: str, a: AssignIn):
        return guard(wf.assign_task, db, kid, assignee=a.assignee, shift=a.shift, due=_iso(a.due), actor=a.actor,
                     fac=fac, ts=_iso(a.ts))

    @app.post("/api/tasks/{kid}/result")
    def result(kid: str, r: ResultIn):
        return guard(wf.report_task_result, db, kid, result_text=r.result_text, result_by=r.result_by,
                     provider=prov(), fac=fac, ts=_iso(r.ts))

    @app.post("/api/tasks/{kid}/verdict")
    def verdict(kid: str, v: VerdictIn):
        return guard(wf.confirm_verdict, db, kid, verdict=v.verdict, actor=v.actor, fac=fac, ts=_iso(v.ts))

    @app.get("/api/tasks")
    def tasks():
        return wf.list_tasks(db)

    @app.post("/api/hypotheses/{hid}/measures")
    def new_measure(hid: str, m: MeasureIn):
        return guard(wf.propose_measure, db, hid, content=m.content, kind=m.kind, actor=m.actor, fix_ref=m.fix_ref,
                     ts=_iso(m.ts))

    @app.post("/api/measures/{mid}/decide")
    def decide(mid: str, d: DecideIn):
        return guard(wf.decide_measure, db, mid, owner=d.owner, effective_at=_iso(d.effective_at), actor=d.actor,
                     content=d.content, allow_unconfirmed=d.allow_unconfirmed, note=d.note, fac=fac, ts=_iso(d.ts))

    @app.get("/api/measures")
    def measures():
        return wf.list_measures(db)

    @app.get("/api/measures/{mid}/effect")
    def measure_effect(mid: str, as_of: str):
        as_of_iso = store.to_iso(as_of)
        res = effect.measure_effect(db, mid, as_of_iso, fac=fac)
        res["value"] = effect.value_summary(res, db.get_setting("price_per_downtime_hour"))
        return res

    # ---------------- 每晚分析（侦探与基线） ----------------
    @app.post("/api/nightly/run")
    def nightly_run(n: NightRunIn):
        p = prov() if n.system in ("detective", "b2") else None
        return guard(nightly.run_system, db, system=n.system, night_date=n.night_date.isoformat(), provider=p,
                     fac=fac, scene_id=n.scene_id, night=n.night)

    @app.get("/api/nightly/candidates")
    def nightly_candidates(night_date: dt.date):
        return nightly.candidates(db, night_date.isoformat(), fac=fac)

    @app.get("/api/audit")
    def audit(entity_id: Optional[str] = None):
        return wf.audit_trail(db, entity_id)

    @app.get("/api/calls/recent")
    def calls(n: int = 50):
        return calllog.recent(n)

    @app.post("/api/settings")
    def settings(s: SettingsIn):
        if s.price_per_downtime_hour is not None:
            db.set_setting("price_per_downtime_hour", s.price_per_downtime_hour)
        return {"price_per_downtime_hour": db.get_setting("price_per_downtime_hour")}

    @app.get("/api/settings")
    def settings_get():
        return {"price_per_downtime_hour": db.get_setting("price_per_downtime_hour")}

    if STATIC.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")

        @app.get("/")
        def index():
            return FileResponse(str(STATIC / "index.html"))

        @app.get("/tm")
        def time_machine():
            """车间时间机器单页（M3）：读取预跑卡组回放；卡组目录可用 OPC_DECKS_DIR 替换。"""
            return FileResponse(str(STATIC / "tm" / "index.html"))

    decks = Path(config.env("OPC_DECKS_DIR") or (config.DEV_DIR / "decks"))
    decks.mkdir(parents=True, exist_ok=True)
    app.mount("/decks", StaticFiles(directory=str(decks)), name="decks")

    return app


def _mock_asr_map() -> dict[str, str]:
    """mock 转写：按音频内容哈希匹配（不按文件名）。登记表 config/mock_asr.json：{sha256: 文本}。"""
    p = config.CONFIG_DIR / "mock_asr.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
