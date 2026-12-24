import datetime as dt

import pytest

from onedept.intake import pipeline
from onedept.intake.extract import validate_and_complete
from onedept.providers.base import CallResult, Provider

CST = dt.timezone(dt.timedelta(hours=8))
NIGHT = dt.datetime(2027, 1, 5, 2, 30, tzinfo=CST)


class ScriptedProvider(Provider):
    """测试用：按顺序返回预设的「模型输出」，或模拟失败。"""
    name = "mock"

    def __init__(self, outputs):
        super().__init__(run_id="scripted")
        self.outputs = list(outputs)

    def chat_json(self, role, messages, *, purpose, mock_fn=None, max_tokens=800, temperature=0.0):
        out = self.outputs.pop(0) if self.outputs else None
        if out is None:
            return CallResult(ok=False, provider="mock", model="m", request_id="x", error_code="timeout")
        return CallResult(ok=True, provider="mock", model="m", request_id="x", data=out)


def test_model_output_validated_and_completed(fac):
    raw = {"equipment": "IM-09", "component": "laser", "fault_category": "weird", "urgency": "urgent",
           "symptom": "漏油", "clues": [{"kind": "person", "text": "小王", "value": "小王"}]}
    ex = validate_and_complete(raw, "3号注塑机下面在漏油，停了，小王看见的", "OP06", NIGHT, fac)
    assert ex.equipment == "IM-03"            # 非法编号丢弃，规则补回
    assert ex.component == "hydraulic"
    assert ex.fault_category == "hydraulic"   # 由部件推出
    assert ex.urgency == "high"               # 停机 → 高
    assert {"kind": "person", "text": "小王", "value": "OP01"} in ex.clues
    assert ex.corrections


def test_text_alias_overrides_model_equipment(fac):
    ex = validate_and_complete({"equipment": "IM-01"}, "4号注塑机粘模了", "OP02", NIGHT, fac)
    assert ex.equipment == "IM-04"


def test_fallback_when_model_fails(db, fac):
    p = ScriptedProvider([None])
    r = pipeline.submit_report(db, p, text="冲床2号送料卡料", reporter="OP09", reported_at=NIGHT, fac=fac)
    assert r.status == "created"
    t = r.ticket
    assert t["equipment"] == "PR-02" and t["component"] == "feeder"
    assert t["extraction"]["source"] == "fallback"


def test_followup_equipment_once(db, fac, mock_provider):
    r = pipeline.submit_report(db, mock_provider, text="机械手又夹不住了", reporter="OP05", reported_at=NIGHT, fac=fac)
    assert r.status == "need_followup" and r.field == "equipment"
    r2 = pipeline.answer_followup(db, mock_provider, r.draft_id, "二号注塑", fac=fac)
    assert r2.status == "created" and r2.ticket["equipment"] == "IM-02" and r2.ticket["component"] == "robot"
    assert r2.ticket["followup_q"] and r2.ticket["followup_a"] == "二号注塑"
    with pytest.raises(Exception):
        pipeline.answer_followup(db, mock_provider, r.draft_id, "再答一次", fac=fac)


def test_followup_unresolved_still_creates_pending(db, fac, mock_provider):
    r = pipeline.submit_report(db, mock_provider, text="机器有异响", reporter=None, reported_at=NIGHT, fac=fac)
    assert r.status == "need_followup"
    r2 = pipeline.answer_followup(db, mock_provider, r.draft_id, "不知道叫啥", fac=fac)
    assert r2.status == "created" and r2.ticket["equipment"] is None
    assert r2.ticket["extraction"]["pending_field"] == "equipment"


def test_reporter_context_disambiguates(db, fac, mock_provider):
    r = pipeline.submit_report(db, mock_provider, text="2号机料筒温度上不去", reporter="OP05", reported_at=NIGHT, fac=fac)
    assert r.status == "created" and r.ticket["equipment"] == "IM-02"


def test_safety_forces_high_even_if_model_says_low(db, fac):
    p = ScriptedProvider([{"equipment": "PR-02", "component": "guard", "urgency": "low", "symptom": "光栅"}])
    r = pipeline.submit_report(db, p, text="冲床2号光栅失灵了，差点压到手", reporter="OP09", reported_at=NIGHT, fac=fac)
    assert r.ticket["safety_hit"] is True and r.ticket["urgency"] == "high"


def test_no_followup_when_disabled(db, fac, mock_provider):
    r = pipeline.submit_report(db, mock_provider, text="有异响", reported_at=NIGHT, allow_followup=False, fac=fac)
    assert r.status == "created"


def test_shift_from_time(db, fac, mock_provider):
    r = pipeline.submit_report(db, mock_provider, text="1号注塑机飞边多", reporter="OP01",
                               reported_at=dt.datetime(2027, 1, 5, 9, 0, tzinfo=CST), fac=fac)
    assert r.ticket["shift"] == "A"
