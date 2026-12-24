"""每晚分析的统一入口：detective / b3（侦探与消融）、b1（统计透视）、b2（整段贴给模型）。"""
from __future__ import annotations

from ..factory import Factory, load_factory
from ..providers.base import Provider
from ..timeline.db import DB
from . import engine

SYSTEMS = ("detective", "b1", "b2", "b3")


def run_system(db: DB, *, system: str, night_date: str, provider: Provider | None, fac: Factory | None = None,
               scene_id: str = "", night: int = 0) -> dict:
    fac = fac or load_factory()
    if system in ("detective", "b3"):
        return engine.run_night(db, system=system, night_date=night_date, provider=provider, fac=fac,
                                scene_id=scene_id, night=night)
    if system == "b1":
        from ..baselines import b1
        return b1.run_night(db, night_date=night_date, fac=fac, scene_id=scene_id, night=night)
    if system == "b2":
        from ..baselines import b2
        return b2.run_night(db, night_date=night_date, provider=provider, fac=fac, scene_id=scene_id, night=night)
    raise ValueError(f"未知系统 {system}")


def candidates(db: DB, night_date: str, fac: Factory | None = None) -> dict:
    """界面用：当晚的统计候选（代码算的事实）。"""
    from . import stats as S
    fac = fac or load_factory()
    snap = S.Snapshot(db, engine.until_of(night_date), fac)
    cands, m = S.compute_candidates(snap)
    return {"night_date": night_date, "n_tests": m, "candidates": [c.public() for c in cands[:30]]}
