import json
from collections import Counter
from pathlib import Path

from onedept.contracts.models import Scene
from onedept.contracts.validate import load_scene
from onedept.simulator.engine import DAY, simulate
from onedept.simulator.leak import check_scene

DEV = Path(__file__).resolve().parent.parent
S1 = DEV / "scenes" / "dev" / "dev-001-night-air.json"
S2 = DEV / "scenes" / "dev" / "dev-002-lot-spoken.json"


def sig(run):
    return [(f.equipment, f.mode_id, f.t, f.downtime, f.text) for f in run.failures]


def test_deterministic():
    sc = load_scene(S1)
    assert sig(simulate(sc)) == sig(simulate(sc))
    assert sig(simulate(sc, seed=7)) != sig(simulate(sc))


def test_fix_keeps_past_identical_and_reduces_cause():
    sc = load_scene(S2)
    t_fix = 20 * DAY
    base = simulate(sc)
    good = simulate(sc, fixes=[("fx-dry", t_fix)])
    wrong = simulate(sc, fixes=[("fx-mold-temp", t_fix)])
    pre = lambda r: [x for x in sig(r) if x[2] < t_fix]
    assert pre(base) == pre(good) == pre(wrong)
    rc_after = lambda r: sum(1 for f in r.failures if f.caused_by == "rc1" and f.t >= t_fix)
    assert rc_after(good) == 0
    assert rc_after(wrong) == rc_after(base) > 0


def test_strength_zero_removes_cause():
    sc = load_scene(S1)
    run = simulate(sc, strength=0.0)
    assert not any(f.caused_by for f in run.failures)
    assert any(f.caused_by for f in simulate(sc).failures)


def test_night_signal_visible_in_dev_scene():
    run = simulate(load_scene(S1))
    from onedept.simulator.engine import shift_of
    pneu = Counter(shift_of(f.t % DAY) for f in run.failures if f.mode_id in ("IM.robot", "PR.clutch"))
    assert pneu["C"] > pneu["A"] + pneu["B"]


def test_unlogged_lots_invisible():
    run = simulate(load_scene(S2))
    assert not any(e.logged for e in run.events if e.kind == "material_change")
    obs = run.observable_day(12)
    assert all(e.logged for e in obs["events"])


def test_reports_are_synthetic_text_and_exposure():
    run = simulate(load_scene(S1))
    assert all(f.text for f in run.failures)
    assert len(run.exposure) == 42 * 3 * 15
    sundays = {x.day for x in run.exposure if run.date_of(x.day).weekday() == 6}
    assert all(x.planned_hours == 0 for x in run.exposure if x.day in sundays)


def test_leakcheck_catches_planted_term():
    d = json.loads(S2.read_text(encoding="utf-8"))
    d["root_causes"][0]["clues"]["phrases"].append("这批料含水率太高")
    d["root_causes"][0]["clues"]["prob"] = 1.0
    rep = check_scene(Scene.model_validate(d))
    assert not rep["pass"] and any("含水率" in x for x in rep["fails"])
    d = json.loads(S2.read_text(encoding="utf-8"))
    d["root_causes"][0]["clues"]["phrases"] = ["因为2412B那批料不行"]
    rep = check_scene(Scene.model_validate(d))
    assert not rep["pass"]


def test_dev_scenes_pass_leakcheck():
    for p in sorted((DEV / "scenes" / "dev").glob("*.json")):
        rep = check_scene(load_scene(p))
        assert rep["pass"], (p.name, rep["fails"][:3])
