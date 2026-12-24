"""E3 机制测试（D-009 §4；自动测试，不进材料数字）：

- 错误整改：效果不显著（固定 20 个种子，全部有根因的场景）；
- 正确整改：过样本门槛后下降。

判定（D-012）：
- 错误整改：任何种子都不得判「下降」（含「下降（无对照，初步）」）。
- 正确整改：可检验的（20 个种子里至少一次不是「数据不足」）不得判「上升」或「未见下降」；
  20 个种子全是「数据不足」的记为「未能检验」，单列，不计入「通过」个数。
- 总体通过（D-012 标准）：错误整改判「下降」0 次，且可检验的正确整改从未判「上升」或「未见下降」；
  「未能检验」单列报告，不影响总体通过与否。
- 另报真实效应：用同一种子「不整改」的平行模拟，算出整改在评估范围内真实减少的比例（只有模拟器知道）。
- 「数据不足」本身不算错——这是效果评估该有的诚实输出，次数另报。
- dev-015（背景故障率随时间下降、无对照组）专门检验错误整改会不会被误判「下降」：出现任何一次，
  就按 D-012 把无对照时的「下降」也改为数据不足（`effect.compare.NO_CONTROL_DECREASE = False`）。
  2026-12-16 首轮（允许无对照下降）错误整改 fx-heater-band 5/20 次被判下降（全部无对照），已改为 False 并重跑。

做法：对每个有根因、有整改选项的场景，每个种子、每个整改选项，各模拟一次「第 F 天 0 点生效」的整改，
把模拟出的异常单（设备、故障大类、起止时刻）和暴露量直接写进一个新的时间线库，再用产品的效果评估
`effect.compare` 在根因的影响范围上下结论。F = 场景天数 − 22，生效后观察 22 天（门槛 21 天）。

这里测的是「模拟器对措施的因果响应 + 效果评估的门槛与对照」这套机制本身，不测上报抽取，所以异常单字段
直接用模拟器的真值写库（不走上报入口）；E1、E2 的运行器与判题器仍然只走产品入口。

用法：
  python -m onedept.evals.e3 run --scenes <目录> --out <结果.json> [--seeds 20]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

from ..contracts.models import Scene
from ..effect.compare import compare
from ..factory import Factory, load_factory
from ..simulator.engine import simulate
from ..timeline import store
from ..timeline.db import DB
from .e2 import load_scenes, simulator_hashes

SEEDS = tuple(range(101, 121))  # 固定 20 个种子
POST_DAYS = 22
_ONLY: set[str] | None = None
NOTE = "E3 机制测试：模拟数据（合成），只验证机制，不作材料数字"


def fix_day(sc: Scene) -> int:
    return sc.days - POST_DAYS


def _load_db(sc: Scene, sim, fac: Factory, path: str) -> DB:
    db = DB(path)
    for f in sim.failures:
        t0 = sim.ts_of(f.t)
        t = store.create_ticket(
            db, equipment=f.equipment, component=f.component, fault_category=f.category, symptom=None,
            stopped=f.stopped, urgency="medium", safety={}, reported_at=sim.ts_of(f.t + f.report_delay),
            reporter=None, text="", clues=[], extraction={}, source="sim-e3", synthetic=True, started_at=t0, fac=fac)
        store.close_ticket(db, t["id"], ended_at=sim.ts_of(f.t + f.downtime), repairer=None, actor="sim-e3",
                           started_at=t0, fac=fac)
    rows = [{"date": sim.date_of(x.day).isoformat(), "shift": x.shift, "equipment": x.equipment,
             "run_hours": x.run_hours, "output": x.output, "operator": None} for x in sim.exposure]
    store.upsert_exposure(db, rows, source="sim-e3", synthetic=True, fac=fac)
    return db


def _scope_post_count(sim, sc: Scene, rc, fac: Factory, F: int) -> int:
    eqs = set(fac.expand_scope(rc.answer.scope.equipment))
    cats = set(rc.answer.scope.fault_categories or [])
    return sum(1 for f in sim.failures if f.t >= F * 1440 and f.equipment in eqs and (not cats or f.category in cats))


def run_one(sc: Scene, fix_id: str, seed: int, fac: Factory, tmpdir: str) -> list[dict]:
    F = fix_day(sc)
    sim = simulate(sc, seed=seed, fixes=[(fix_id, F * 1440)], fac=fac)
    base = simulate(sc, seed=seed, fac=fac)  # 同一种子不整改：真实效应的参照
    db = _load_db(sc, sim, fac, f"{tmpdir}/{sc.scene_id}-{fix_id}-{seed}.db")
    eff = sim.ts_of(F * 1440).isoformat()
    as_of = sim.ts_of(sc.days * 1440 - 1).isoformat()
    out = []
    fx = next(f for f in sc.fixes if f.fix_id == fix_id)
    # 正确整改看它针对的根因；错误整改在每个根因的范围上都看（它就是冲着这些问题去的「看似合理」的整改）
    rcs = [rc for rc in sc.root_causes if (not fx.correct) or rc.rc_id in fx.targets]
    for rc in rcs:
        r = compare(db, equipment=rc.answer.scope.equipment, categories=rc.answer.scope.fault_categories or None,
                    effective_at=eff, as_of=as_of, fac=fac)
        n_fix, n_base = _scope_post_count(sim, sc, rc, fac, F), _scope_post_count(base, sc, rc, fac, F)
        out.append({"rc_id": rc.rc_id, "status": r["status"], "rate_ratio": r.get("rate_ratio"),
                    "controlled": r.get("controlled"), "preliminary": r.get("preliminary"),
                    "true_post_with_fix": n_fix, "true_post_without_fix": n_base,
                    "control_rate_ratio": r.get("control_rate_ratio"), "p_decrease": r.get("p_decrease"),
                    "control_kind": r.get("control_kind"), "background_rate_ratio": r.get("background_rate_ratio"),
                    "did_rate_ratio": r.get("did_rate_ratio"), "did_p_decrease": r.get("did_p_decrease"),
                    "reasons": r.get("reasons", [])})
    db.close()
    return out


def run(scenes_path: str, seeds: tuple[int, ...] = SEEDS) -> dict:
    fac = load_factory()
    scenes, errs = load_scenes(scenes_path)
    if errs:
        raise SystemExit("场景校验不通过：\n" + "\n".join(errs))
    rows = []
    with tempfile.TemporaryDirectory(prefix="opc66-e3-") as tmp:
        for sc, _f in scenes:
            if not sc.root_causes or not sc.fixes or (_ONLY and sc.scene_id not in _ONLY):
                continue
            if fix_day(sc) < 7:
                rows.append({"scene_id": sc.scene_id, "skipped": f"场景只有 {sc.days} 天，放不下 {POST_DAYS} 天观察期"})
                continue
            for fx in sc.fixes:
                res = []
                for s in seeds:
                    for r in run_one(sc, fx.fix_id, s, fac, tmp):
                        res.append({"seed": s, **r})
                cnt = Counter(r["status"] for r in res)
                tw, tb = sum(r["true_post_with_fix"] for r in res), sum(r["true_post_without_fix"] for r in res)
                true_reduction = round(1 - tw / tb, 3) if tb else None
                untestable = False
                if fx.correct:
                    untestable = cnt.get("insufficient_data", 0) == len(res)
                    ok = cnt.get("increased", 0) == 0 and cnt.get("no_significant_change", 0) == 0
                    rule = "正确整改（可检验的）：不判上升、不判未见下降；全部数据不足记为未能检验"
                else:
                    ok = cnt.get("decreased", 0) == 0
                    rule = "错误整改：没有任何种子判「下降」"
                rows.append({"scene_id": sc.scene_id, "fix_id": fx.fix_id, "correct": fx.correct, "label": fx.label,
                             "fix_day": fix_day(sc), "n": len(res), "true_reduction_in_scope": true_reduction,
                             "status_counts": dict(cnt), "pass": ok, "untestable": untestable, "rule": rule,
                             "results": res})
                print(f"[e3] {sc.scene_id} {fx.fix_id:<16} {'对' if fx.correct else '错'} 真实减少 {true_reduction} {dict(cnt)} "
                      f"→ {'未能检验' if untestable else ('通过' if ok else '不通过')}", file=sys.stderr, flush=True)
    from ..effect import compare as _cmp
    return {"note": NOTE, "seeds": list(seeds), "post_days": POST_DAYS, "simulator_sha256": simulator_hashes(),
            "no_control_decrease_allowed": _cmp.NO_CONTROL_DECREASE, "background_control": _cmp.BACKGROUND_CONTROL,
            "background_lb_conf": _cmp.BACKGROUND_LB_CONF,
            "generated": dt.datetime.now().isoformat(timespec="seconds"), **summarize(rows)}


def summarize(rows: list[dict]) -> dict:
    """「未能检验」（正确整改 20 个种子全是数据不足）另报，不计入通过个数；总体通过按 D-012：没有不通过即可，
    未能检验单列（个数与清单都在 summary 里）。"""
    tested = [r for r in rows if "skipped" not in r]
    return {"summary": {"fix_options": len(tested),
                        "passed": sum(r["pass"] and not r.get("untestable") for r in tested),
                        "failed": [f"{r['scene_id']}/{r['fix_id']}" for r in tested if not r["pass"]],
                        "untestable_in_window": [f"{r['scene_id']}/{r['fix_id']}" for r in tested if r.get("untestable")],
                        "wrong_fix_false_decrease": sum(r["status_counts"].get("decreased", 0)
                                                        for r in tested if not r["correct"]),
                        "wrong_fix_runs": sum(r["n"] for r in tested if not r["correct"]),
                        "wrong_fix_false_decrease_no_control": sum(
                            1 for r in tested if not r["correct"] for x in r.get("results", [])
                            if x["status"] == "decreased" and x.get("controlled") is False),
                        "correct_fix_preliminary_decrease": sum(
                            1 for r in tested if r["correct"] for x in r.get("results", [])
                            if x["status"] == "decreased" and x.get("preliminary")),
                        "correct_fix_insufficient": sum(r["status_counts"].get("insufficient_data", 0)
                                                        for r in tested if r["correct"]),
                        "correct_fix_runs": sum(r["n"] for r in tested if r["correct"]),
                        # D-013：背景对照下的结论分开数，按场景列出错误整改被判「下降」的次数
                        "wrong_fix_false_decrease_background": sum(
                            1 for r in tested if not r["correct"] for x in r.get("results", [])
                            if x["status"] == "decreased" and x.get("control_kind") == "background"),
                        "wrong_fix_false_decrease_by_scene": {
                            sc: n for sc, n in Counter(
                                r["scene_id"] for r in tested if not r["correct"] for x in r.get("results", [])
                                if x["status"] == "decreased").items()},
                        "correct_fix_decrease_background": sum(
                            1 for r in tested if r["correct"] for x in r.get("results", [])
                            if x["status"] == "decreased" and x.get("control_kind") == "background"),
                        "correct_fix_decrease_same_type": sum(
                            1 for r in tested if r["correct"] for x in r.get("results", [])
                            if x["status"] == "decreased" and x.get("control_kind") == "same_type"),
                        "results_by_control_kind": dict(Counter(
                            f"{'对' if r['correct'] else '错'}|{x.get('control_kind') or '无对照'}|{x['status']}"
                            for r in tested for x in r.get("results", [])))},
            "pass": bool(tested) and all(r["pass"] for r in tested), "rows": rows}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m onedept.evals.e3")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("run")
    a.add_argument("--scenes", required=True)
    a.add_argument("--out")
    a.add_argument("--seeds", type=int, default=len(SEEDS), help="用前 N 个固定种子（默认 20）")
    a.add_argument("--background", choices=["full", "no_change_only", "off"], default=None,
                   help="背景对照口径（D-013）；缺省用 effect.compare.BACKGROUND_CONTROL")
    a.add_argument("--only", default=None, help="只跑这些场景（逗号分隔 scene_id）")
    a.add_argument("--bg-conf", type=float, default=None,
                   help="背景对照「未见下降」的差中差单侧下界置信度；缺省用 effect.compare.BACKGROUND_LB_CONF")
    args = ap.parse_args(argv)
    if args.background:
        from ..effect import compare as _cmp
        _cmp.BACKGROUND_CONTROL = args.background
    if args.bg_conf is not None:
        from ..effect import compare as _cmp
        _cmp.BACKGROUND_LB_CONF = args.bg_conf
    if args.only:
        global _ONLY
        _ONLY = set(args.only.split(","))
    rep = run(args.scenes, SEEDS[: args.seeds])
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    s = rep["summary"]
    print(f"{NOTE}\n整改选项 {s['fix_options']} 个，通过 {s['passed']}、不通过 {len(s['failed'])}、"
          f"未能检验 {len(s['untestable_in_window'])}；错误整改误判下降 {s['wrong_fix_false_decrease']}/"
          f"{s['wrong_fix_runs']}；正确整改数据不足 {s['correct_fix_insufficient']}/{s['correct_fix_runs']}；"
          f"总体 {'通过' if rep['pass'] else '不通过'}；背景对照口径 {rep['background_control']}，"
          f"错误整改在背景对照下判下降 {s['wrong_fix_false_decrease_background']}，按场景 {s['wrong_fix_false_decrease_by_scene']}")
    for r in rep["rows"]:
        if "skipped" in r:
            print(f"  {r['scene_id']}: 跳过（{r['skipped']}）")
        else:
            print(f"  {r['scene_id']:<24} {r['fix_id']:<16} {'对' if r['correct'] else '错'} "
                  f"真实减少 {r['true_reduction_in_scope']} {r['status_counts']} "
                  f"{'未能检验（全部数据不足）' if r.get('untestable') else ('通过' if r['pass'] else '不通过')}")
    return 0 if rep["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
