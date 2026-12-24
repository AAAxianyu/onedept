import datetime as dt
import random

from onedept.effect import compare as eff
from onedept.timeline import store

CST = dt.timezone(dt.timedelta(hours=8))
START = dt.date(2027, 1, 4)


IM = ("IM-01", "IM-02", "IM-03", "IM-04")


def _fill(db, fac, days, rate_fn, seed=1, eqs=IM):
    """合成数据：每天每班 7.5 小时，IM-01/02 为整改对象，IM-03/04 为对照（eqs 可加别的类型作背景对照）。"""
    r = random.Random(seed)
    rows = []
    for d in range(days):
        day = START + dt.timedelta(days=d)
        for s, h0 in (("C", 0), ("A", 8), ("B", 16)):
            for e in eqs:
                rows.append({"date": day.isoformat(), "shift": s, "equipment": e, "run_hours": 7.5})
                lam = rate_fn(d, e) * 7.5
                k = 0
                L, p = pow(2.718281828, -lam), 1.0
                while True:
                    p *= r.random()
                    if p <= L:
                        break
                    k += 1
                for _ in range(k):
                    ts = dt.datetime.combine(day, dt.time(h0, r.randint(0, 59)), tzinfo=CST)
                    t = store.create_ticket(db, equipment=e, component="robot", fault_category="pneumatic", symptom="x",
                                            stopped=True, urgency="high", safety={"hit": False}, reported_at=ts,
                                            reporter="OP01", text="合成", clues=[], extraction={}, source="sim",
                                            synthetic=True, fac=fac)
                    store.close_ticket(db, t["id"], ended_at=ts + dt.timedelta(minutes=30), repairer="MT01",
                                       actor="MT01", fac=fac)
    store.upsert_exposure(db, rows, source="sim", synthetic=True, fac=fac)


def test_decrease_detected(db, fac):
    _fill(db, fac, 60, lambda d, e: (0.05 if d < 25 else 0.01) if e in ("IM-01", "IM-02") else 0.01)
    res = eff.compare(db, equipment=["IM-01", "IM-02"], categories=["pneumatic"],
                      effective_at="2027-01-29T00:00:00+08:00", as_of="2027-03-05T00:00:00+08:00", fac=fac)
    assert res["status"] == "decreased", res
    assert res["downtime_saved_min"] > 0 and "均值回归" in res["caveat"]
    v = eff.value_summary(res, 600.0)
    assert v["amount_cny"] == round(res["downtime_saved_min"] / 60 * 600.0, 2) and "单价 600.0" in v["formula"]


def test_insufficient_before_three_weeks(db, fac):
    _fill(db, fac, 40, lambda d, e: 0.05 if d < 25 else 0.01)
    res = eff.compare(db, equipment=["IM-01", "IM-02"], categories=["pneumatic"],
                      effective_at="2027-01-29T00:00:00+08:00", as_of="2027-02-12T00:00:00+08:00", fac=fac)
    assert res["status"] == "insufficient_data" and res["conclusion"] == "数据不足，暂不下结论"
    assert eff.value_summary(res, 600.0)["amount_cny"] is None


def test_no_change_when_rate_constant(db, fac):
    _fill(db, fac, 60, lambda d, e: 0.04, seed=3)
    res = eff.compare(db, equipment=["IM-01", "IM-02"], categories=["pneumatic"],
                      effective_at="2027-01-29T00:00:00+08:00", as_of="2027-03-05T00:00:00+08:00", fac=fac)
    assert res["status"] == "no_significant_change", res


def test_global_drop_not_credited_to_measure(db, fac):
    """全厂同时下降（对照组也降）时，不把下降算到措施头上。"""
    _fill(db, fac, 60, lambda d, e: 0.05 if d < 25 else 0.02, seed=5)
    res = eff.compare(db, equipment=["IM-01", "IM-02"], categories=["pneumatic"],
                      effective_at="2027-01-29T00:00:00+08:00", as_of="2027-03-05T00:00:00+08:00", fac=fac)
    assert res["status"] != "decreased", res


# ---------------------------------------------------------------- D-012：没有对照组时

def test_no_control_flat_is_insufficient_with_descriptive_ratio(db, fac):
    """整改范围覆盖全部同类设备（无对照）且前后持平：不判「未见下降」，改判数据不足并照实给出率比。"""
    _fill(db, fac, 60, lambda d, e: 0.04, seed=3)
    res = eff.compare(db, equipment=["IM-01", "IM-02", "IM-03", "IM-04"], categories=["pneumatic"],
                      effective_at="2027-01-29T00:00:00+08:00", as_of="2027-03-05T00:00:00+08:00", fac=fac)
    assert res["control_equipment"] == [] and res["controlled"] is False
    assert res["status"] == "insufficient_data" and res["conclusion"] == eff.NO_CONTROL_INSUFFICIENT
    assert res["rate_ratio"] is not None and "生效前后率比" in res["reasons"][0] and "只作描述" in res["reasons"][0]
    assert eff.value_summary(res, 600.0)["amount_cny"] is None


def test_no_control_decrease_is_insufficient_by_default(db, fac, monkeypatch):
    _fill(db, fac, 60, lambda d, e: 0.05 if d < 25 else 0.01)
    kw = dict(equipment=["IM-01", "IM-02", "IM-03", "IM-04"], categories=["pneumatic"],
              effective_at="2027-01-29T00:00:00+08:00", as_of="2027-03-05T00:00:00+08:00", fac=fac)
    # 默认（D-012，dev-015 出现无对照误判后）：无对照时不判下降，改判数据不足，率比只作描述
    assert eff.NO_CONTROL_DECREASE is False
    res = eff.compare(db, **kw)
    assert res["status"] == "insufficient_data" and res["conclusion"] == eff.NO_CONTROL_INSUFFICIENT
    assert "生效前后率比" in res["reasons"][0] and res["downtime_saved_min"] is None
    # 开关打开时：标「下降（无对照，初步）」并写明均值回归与同期趋势
    monkeypatch.setattr(eff, "NO_CONTROL_DECREASE", True)
    res = eff.compare(db, **kw)
    assert res["status"] == "decreased" and res["preliminary"] is True
    assert res["conclusion"].startswith("下降（无对照，初步）") and "均值回归" in res["conclusion"]


def test_with_control_flat_is_no_change(db, fac):
    """有对照组时，数据能排除减半才判「未见下降」，并写出对照比值。"""
    _fill(db, fac, 60, lambda d, e: 0.04, seed=3)
    res = eff.compare(db, equipment=["IM-01", "IM-02"], categories=["pneumatic"],
                      effective_at="2027-01-29T00:00:00+08:00", as_of="2027-03-05T00:00:00+08:00", fac=fac)
    assert res["controlled"] is True and res["status"] == "no_significant_change"
    assert "对照组同期比值" in res["conclusion"] and res["preliminary"] is False


# ---------------------------------------------------------------- D-013：背景对照（全厂其他设备，差中差）

BG = IM + ("PR-01", "PR-02", "PR-03", "CNC-01", "CNC-02")
KW_ALL_IM = dict(equipment=list(IM), categories=["pneumatic"],
                 effective_at="2027-01-29T00:00:00+08:00", as_of="2027-03-05T00:00:00+08:00")


def test_did_test_basic():
    same = eff.did_test({"failures": 40, "run_hours": 100}, {"failures": 20, "run_hours": 100},
                        {"failures": 80, "run_hours": 400}, {"failures": 40, "run_hours": 400})
    assert abs(same["rrr"] - 1.0) < 1e-9 and abs(same["p_down"] - 0.5) < 1e-9
    down = eff.did_test({"failures": 40, "run_hours": 100}, {"failures": 8, "run_hours": 100},
                        {"failures": 80, "run_hours": 400}, {"failures": 80, "run_hours": 400})
    assert abs(down["rrr"] - 0.2) < 1e-9 and down["p_down"] < 0.001 and down["lower_bound"] < down["rrr"]
    lo95 = eff.did_test({"failures": 40, "run_hours": 100}, {"failures": 40, "run_hours": 100},
                        {"failures": 80, "run_hours": 400}, {"failures": 80, "run_hours": 400}, conf=0.95)["lower_bound"]
    lo99 = eff.did_test({"failures": 40, "run_hours": 100}, {"failures": 40, "run_hours": 100},
                        {"failures": 80, "run_hours": 400}, {"failures": 80, "run_hours": 400}, conf=0.99)["lower_bound"]
    assert lo99 < lo95 < 1.0
    # 任一格为 0 时加 0.5，不除零
    assert eff.did_test({"failures": 10, "run_hours": 100}, {"failures": 0, "run_hours": 100},
                        {"failures": 50, "run_hours": 400}, {"failures": 50, "run_hours": 400})["rrr"] > 0


def test_background_control_modes(db, fac, monkeypatch):
    """同类设备全在整改范围内、背景（冲压机、加工中心）平稳时：按口径判下降 / 数据不足，并写明对照来源。"""
    _fill(db, fac, 60, lambda d, e: (0.05 if d < 25 else 0.01) if e.startswith("IM") else 0.02, eqs=BG)
    monkeypatch.setattr(eff, "BACKGROUND_CONTROL", "full")
    res = eff.compare(db, **KW_ALL_IM, fac=fac)
    assert res["control_kind"] == "background" and res["control_label"] == eff.CONTROL_LABELS["background"]
    assert res["control_equipment"] == [] and "IM-01" not in res["background_equipment"]
    assert not any(e.startswith(("AC", "CH")) for e in res["background_equipment"]), "背景对照不含公用动力"
    assert res["status"] == "decreased" and res["preliminary"] is True
    assert res["conclusion"].startswith("下降（背景对照，初步）") and "只扣除了全厂共同趋势" in res["conclusion"]
    monkeypatch.setattr(eff, "BACKGROUND_CONTROL", "no_change_only")
    res = eff.compare(db, **KW_ALL_IM, fac=fac)
    assert res["control_kind"] == "background" and res["status"] == "insufficient_data"
    assert res["downtime_saved_min"] is None and eff.value_summary(res, 600.0)["amount_cny"] is None
    monkeypatch.setattr(eff, "BACKGROUND_CONTROL", "off")
    res = eff.compare(db, **KW_ALL_IM, fac=fac)
    assert res["control_kind"] is None and res["conclusion"] == eff.NO_CONTROL_INSUFFICIENT


def test_background_flat_is_no_change(db, fac, monkeypatch):
    _fill(db, fac, 60, lambda d, e: 0.04, seed=3, eqs=BG)
    for mode in ("full", "no_change_only"):
        monkeypatch.setattr(eff, "BACKGROUND_CONTROL", mode)
        res = eff.compare(db, **KW_ALL_IM, fac=fac)
        assert res["control_kind"] == "background" and res["status"] == "no_significant_change", (mode, res)
        assert res["conclusion"].startswith("未见下降（扣除全厂共同趋势后率比") and "已能排除故障率减半" in res["conclusion"]


def test_background_common_trend_not_credited(db, fac, monkeypatch):
    """全厂同步下降（背景也降同样幅度）：扣除共同趋势后不判下降。"""
    monkeypatch.setattr(eff, "BACKGROUND_CONTROL", "full")
    _fill(db, fac, 60, lambda d, e: 0.05 if d < 25 else 0.02, seed=5, eqs=BG)
    res = eff.compare(db, **KW_ALL_IM, fac=fac)
    assert res["control_kind"] == "background" and res["status"] != "decreased", res
    assert res["background_rate_ratio"] < 0.6


def test_no_control_increase_is_insufficient_by_default(db, fac, monkeypatch):
    """D-013 / Q-032：无对照时故障率上升也不归到整改头上（可能是同期趋势），改判数据不足；开关打开时标初步。"""
    _fill(db, fac, 60, lambda d, e: 0.01 if d < 25 else 0.05)
    kw = dict(equipment=list(IM), categories=["pneumatic"],
              effective_at="2027-01-29T00:00:00+08:00", as_of="2027-03-05T00:00:00+08:00", fac=fac)
    assert eff.NO_CONTROL_INCREASE is False
    res = eff.compare(db, **kw)
    assert res["status"] == "insufficient_data" and res["conclusion"] == eff.NO_CONTROL_INSUFFICIENT
    assert res["rate_ratio"] > 1.25 and "只作描述" in res["reasons"][0]
    monkeypatch.setattr(eff, "NO_CONTROL_INCREASE", True)
    res = eff.compare(db, **kw)
    assert res["status"] == "increased" and res["preliminary"] is True and res["conclusion"].startswith("上升（无对照，初步）")


def test_increase_with_control_needs_worse_than_control(db, fac):
    """有对照时：整改组与对照组同步上升，不判「上升」。"""
    _fill(db, fac, 60, lambda d, e: 0.01 if d < 25 else 0.05, seed=7)
    res = eff.compare(db, equipment=["IM-01", "IM-02"], categories=["pneumatic"],
                      effective_at="2027-01-29T00:00:00+08:00", as_of="2027-03-05T00:00:00+08:00", fac=fac)
    assert res["controlled"] is True and res["status"] != "increased", res
