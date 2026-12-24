import datetime as dt

import pytest

from onedept.tasks import workflow as wf
from onedept.timeline import store

CST = dt.timezone(dt.timedelta(hours=8))


def _ticket(db, fac, eq="IM-01", when="2027-01-05T02:00:00+08:00", cat="pneumatic", comp="robot"):
    return store.create_ticket(db, equipment=eq, component=comp, fault_category=cat, symptom="取件掉了", stopped=True,
                               urgency="high", safety={"hit": False}, reported_at=when, reporter="OP05", text="合成",
                               clues=[], extraction={}, source="sim", synthetic=True, fac=fac)


def _hyp(db, fac, night="2027-01-05", rank=1, ev=None):
    ev = ev if ev is not None else [_ticket(db, fac)["id"]]
    return wf.add_hypothesis(db, night_date=night, rank=rank, system="detective", cause_type="utility", cause_key="AC-01",
                             scope={"equipment": ["IM-01"], "fault_categories": ["pneumatic"]}, statement="夜班气动故障集中",
                             evidence_events=ev, evidence_stats=["S1"], confidence="medium", recommend_check=True,
                             check_action="夜班记录供气压力", visible_until="2027-01-06T00:00:00+08:00")


def test_full_chain_with_audit(db, fac, mock_provider):
    h = _hyp(db, fac)
    k = wf.propose_task(db, h["id"], "夜班巡查 1 号空压机出口压力")
    k = wf.assign_task(db, k["id"], assignee="MT03", shift="C", due="2027-01-06T08:00:00+08:00", actor="EQ01", fac=fac)
    assert wf.get_hypothesis(db, h["id"])["status"] == "dispatched"
    k = wf.report_task_result(db, k["id"], result_text="查了，压力确实掉到 0.45，对上了", result_by="MT03",
                              provider=mock_provider, fac=fac)
    assert k["suggested_verdict"] == "confirmed"
    k = wf.confirm_verdict(db, k["id"], verdict="confirmed", actor="EQ01", fac=fac)
    assert wf.get_hypothesis(db, h["id"])["status"] == "confirmed"
    m = wf.propose_measure(db, h["id"], content="加装储气罐", kind="utility")
    m = wf.decide_measure(db, m["id"], owner="MT01", effective_at="2027-01-08T08:00:00+08:00", actor="EQ01", fac=fac)
    assert m["status"] == "decided" and m["task_id"] == k["id"]
    trail = wf.audit_trail(db)
    actions = [(a["entity"], a["action"]) for a in trail]
    for need in [("hypothesis", "propose"), ("task", "assign"), ("task", "report"), ("task", "verdict"),
                 ("measure", "decide")]:
        assert need in actions
    assert all(a["actor"] for a in trail)


def test_cannot_confirm_without_result(db, fac):
    h = _hyp(db, fac)
    k = wf.propose_task(db, h["id"], "查")
    wf.assign_task(db, k["id"], assignee="MT03", shift="C", due=None, actor="EQ01", fac=fac)
    with pytest.raises(wf.WorkflowError):
        wf.confirm_verdict(db, k["id"], verdict="confirmed", actor="EQ01", fac=fac)
    assert wf.get_hypothesis(db, h["id"])["status"] == "dispatched"


def test_human_required(db, fac):
    h = _hyp(db, fac)
    k = wf.propose_task(db, h["id"], "查")
    for bad in ("system", "detective", "nobody"):
        with pytest.raises(wf.WorkflowError):
            wf.assign_task(db, k["id"], assignee="MT03", shift="C", due=None, actor=bad, fac=fac)


def test_max_three_per_night_and_evidence_checked(db, fac):
    t = _ticket(db, fac)
    for r in (1, 2, 3):
        _hyp(db, fac, rank=r, ev=[t["id"]])
    with pytest.raises(wf.WorkflowError):
        _hyp(db, fac, rank=1, ev=[t["id"]])
    with pytest.raises(wf.WorkflowError):
        _hyp(db, fac, night="2027-01-06", ev=["T9999"])
    late = _ticket(db, fac, when="2027-01-07T02:00:00+08:00")
    with pytest.raises(wf.WorkflowError):  # 当晚之后才出现的记录不可引用
        _hyp(db, fac, night="2027-01-06", ev=[late["id"]])


def test_measure_requires_confirmation_or_explicit_note(db, fac):
    h = _hyp(db, fac)
    m = wf.propose_measure(db, h["id"], content="加装储气罐", kind="utility")
    with pytest.raises(wf.WorkflowError):
        wf.decide_measure(db, m["id"], owner="MT01", effective_at="2027-01-08T08:00:00+08:00", actor="EQ01", fac=fac)
    with pytest.raises(wf.WorkflowError):
        wf.decide_measure(db, m["id"], owner="MT01", effective_at="2027-01-08T08:00:00+08:00", actor="EQ01",
                          allow_unconfirmed=True, note="  ", fac=fac)
    m = wf.decide_measure(db, m["id"], owner="MT01", effective_at="2027-01-08T08:00:00+08:00", actor="EQ01",
                          allow_unconfirmed=True, note="停线风险大，先行整改", fac=fac)
    assert m["unconfirmed_note"] == "停线风险大，先行整改"
    assert any("未经证实" in (a["note"] or "") for a in wf.audit_trail(db, m["id"]))


def test_refuted_then_new_task_blocked_but_inconclusive_allows_recheck(db, fac, mock_provider):
    h = _hyp(db, fac)
    k = wf.propose_task(db, h["id"], "查")
    wf.assign_task(db, k["id"], assignee="MT03", shift="C", due=None, actor="EQ01", fac=fac)
    wf.report_task_result(db, k["id"], result_text="没查完，说不好", result_by="MT03", provider=mock_provider, fac=fac)
    wf.confirm_verdict(db, k["id"], verdict="inconclusive", actor="EQ01", fac=fac)
    k2 = wf.propose_task(db, h["id"], "再查一次")
    wf.assign_task(db, k2["id"], assignee="MT03", shift="C", due=None, actor="EQ01", fac=fac)
    wf.report_task_result(db, k2["id"], result_text="一切正常，没发现问题", result_by="MT03", provider=mock_provider, fac=fac)
    assert wf.get_task(db, k2["id"])["suggested_verdict"] == "refuted"
    wf.confirm_verdict(db, k2["id"], verdict="refuted", actor="EQ01", fac=fac)
    with pytest.raises(wf.WorkflowError):
        wf.propose_task(db, h["id"], "第三次")


@pytest.mark.parametrize("text,v", [("确实有问题，压力掉了", "confirmed"), ("没发现什么异常", "refuted"),
                                    ("一切正常", "refuted"), ("还没查完", "inconclusive"), ("嗯", "inconclusive")])
def test_rule_verdict(text, v):
    assert wf.rule_verdict(text) == v
