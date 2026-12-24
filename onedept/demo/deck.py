"""车间时间机器的演示卡组（M3，D-009 §1）：每张卡事先跑完，台上回放。

一张卡 = 一个埋点场景，经产品入口完整跑一遍（上报 → 抽取 → 时间线 → 每晚侦探与三条基线 → auto_check 派核查），
再从同一段历史分出「对的整改」「看似合理但错的整改」两条分支（整改生效前的历史逐条相同，抽取走缓存），
各自快进到场景末日，按产品的效果评估每周下一次结论；另按几档根因强度重跑侦探与 B1，给强度滑块用。

卡组数据可替换：页面只读 `decks/<卡组>/deck.json` 与各卡 JSON。开发卡组用开发场景 + mock 先搭流程；
正式卡组由思考对话在 E2-A 平台运行之后用同一命令生成（provider = gateway），画面按卡组的 provider 标注。

`--from-run <observe 运行目录>,<auto_check 运行目录>[,…]`：不再重跑主线，直接复用 E2 运行产物——三条基线取 observe
运行，侦探与核查取 auto_check 运行；场景文件哈希、provider、强度、模拟器源码哈希必须与运行记录一致，否则拒绝。
整改分支的抽取缓存读这些运行目录的 `extract_cache.jsonl`；调用面板按请求编号从调用日志里取本场景的调用，
所以要在 E2 运行时的同一个 OPC_DATA_DIR 下构建。整改分支生效前的上报必须与主线逐条一致，不一致就拒绝。

用法：
  python -m onedept.demo.deck build --scenes <场景目录> --cards <scene_id,...> --provider mock|gateway \\
         --out decks/<卡组名> [--strengths 0.5,0.25|""] [--strength-cards first|all] [--label "回放：…"] [--from-run 目录,目录]
  强度档（D-012）：默认只给第一张牌（主牌）跑 1.0 / 0.5 / 0.25 三档，其余牌只有 1.0
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import sqlite3
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

from .. import config
from ..contracts.judge import CONTRACT_VERSION
from ..contracts.models import Scene
from ..effect.compare import compare, value_summary
from ..evals import e2
from ..factory import Factory, load_factory
from ..providers.base import BudgetExceeded, abort_reason

DECK_SCHEMA = "tmdeck/1"
CARD_SCHEMA = "tmcard/1"
SYSTEMS = ["detective", "b1", "b2", "b3"]
MIN_POST_DAYS = 21
MOCK_LABEL = "回放 · mock 流程演示（非平台实测，数字不作材料）"
OFFLINE_LABEL = "回放 · 统计模式 · 未接平台模型（合成场景）"


def _rows(db_file: Path, sql: str, args=()) -> list[dict]:
    """只读：把库（含 WAL）复制到临时目录再查，不在来源运行目录里留任何文件。"""
    with tempfile.TemporaryDirectory(prefix="opc66-deckread-") as td:
        tmp = Path(td) / "r.db"
        shutil.copy(db_file, tmp)
        for sfx in ("-wal", "-shm"):
            if Path(str(db_file) + sfx).exists():
                shutil.copy(str(db_file) + sfx, str(tmp) + sfx)
        con = sqlite3.connect(tmp)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args)]
        finally:
            con.close()


def _day(iso: str, start: dt.date) -> float:
    t = dt.datetime.fromisoformat(iso)
    base = dt.datetime.combine(start, dt.time(0, 0), tzinfo=t.tzinfo)
    return round((t - base).total_seconds() / 86400.0, 4)


def _tickets(db_file: Path, sc: Scene, fac: Factory, since_day: float = 0.0) -> list[dict]:
    out = []
    for t in _rows(db_file, "SELECT * FROM tickets ORDER BY seq"):
        d = _day(t["reported_at"], sc.start_date)
        if d < since_day:
            continue
        eq = t["equipment"]
        out.append({"id": t["id"], "d": d, "t": t["reported_at"], "eq": eq,
                    "line": fac.equipment[eq]["line"] if eq else None, "cat": t["fault_category"],
                    "comp": t["component"], "urg": t["urgency"], "safety": bool(t["safety_hit"]),
                    "safety_terms": json.loads(t["safety_terms"] or "[]"), "text": t["text"],
                    "clues": json.loads(t["clues"] or "[]"), "dt_min": t["downtime_min"], "rep": t["reporter"],
                    "fq": t["followup_q"], "fa": t["followup_a"]})
    return out


def _events(db_file: Path, sc: Scene) -> list[dict]:
    return [{"id": v["id"], "d": _day(v["ts"], sc.start_date), "t": v["ts"], "kind": v["kind"], "asset": v["asset"],
             "label": v["label"], "attrs": json.loads(v["attrs"] or "{}")}
            for v in _rows(db_file, "SELECT * FROM events ORDER BY seq") if v["kind"] != "ambient_reading"]


def _nights(sdir: Path, sc: Scene, matcher: e2.Matcher, fac: Factory, db_file: Path) -> dict:
    lots = [m.lot for m in sc.materials]
    details = {h["id"]: json.loads(h["detail"] or "{}") for h in _rows(db_file, "SELECT id, detail FROM hypotheses")}
    out = {}
    for s in SYSTEMS:
        p = sdir / s / "nights.jsonl"
        if not p.exists():
            continue
        nights = []
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            hyps = []
            for h in rec["hypotheses"]:
                hit = None
                for rc in sc.root_causes:
                    r = matcher.match(h, rc, lots)
                    if r == "hit":
                        hit = rc.rc_id
                        break
                    if r == "pending" and hit is None:
                        hit = "pending"
                det = details.get(h["hyp_id"], {})
                hyps.append({"id": h["hyp_id"], "rank": h["rank"], "type": h["cause_type"], "key": h["cause_key"],
                             "scope": h["scope"], "statement": h["statement"], "ev": h["evidence_events"],
                             "st": h["evidence_stats"], "conf": h["confidence"], "rec": h["recommend_check"],
                             "action": h.get("check_action"), "stats": det.get("stats", {}),
                             "reopened": det.get("reopened"), "hit": hit})
            nights.append({"n": rec["night"], "date": rec["date"], "status": rec["status"], "calls": rec.get("calls", []),
                           "hyps": hyps})
        out[s] = nights
    return out


def _checks(db_file: Path, sc: Scene, sdir: Path) -> list[dict]:
    sim_rows = {}
    p = sdir / "detective" / "checks.jsonl"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                sim_rows[r["task_id"]] = r
    out = []
    for k in _rows(db_file, "SELECT k.*, h.cause_type, h.cause_key, h.night_date FROM tasks k "
                            "JOIN hypotheses h ON h.id = k.hypothesis_id ORDER BY k.seq"):
        r = sim_rows.get(k["id"], {})
        out.append({"task_id": k["id"], "hyp_id": k["hypothesis_id"], "type": k["cause_type"], "key": k["cause_key"],
                    "what": k["what"], "assignee": k["assignee"], "night": r.get("night"),
                    "result_day": r.get("result_day"), "result_text": k["result_text"], "verdict": k["verdict"],
                    "reopened": r.get("reopened", False)})
    return out


def _first(nights: list[dict], pred) -> tuple[int, dict] | None:
    for rec in nights:
        for h in rec["hyps"]:
            if pred(h):
                return rec["n"], h
    return None


def _scope_daily(db_file: Path, sc: Scene, fac: Factory, eqs: set[str], cats: set[str]) -> list[dict]:
    cnt = defaultdict(int)
    for t in _rows(db_file, "SELECT equipment, fault_category, reported_at FROM tickets"):
        if t["equipment"] in eqs and (not cats or t["fault_category"] in cats):
            cnt[int(_day(t["reported_at"], sc.start_date))] += 1
    hours = defaultdict(float)
    for x in _rows(db_file, "SELECT date, equipment, run_hours FROM exposure"):
        if x["equipment"] in eqs:
            hours[(dt.date.fromisoformat(x["date"]) - sc.start_date).days] += float(x["run_hours"])
    return [{"d": d, "n": cnt.get(d, 0), "h": round(hours.get(d, 0.0), 1)} for d in range(sc.days)]


PARALLEL_NOTE = ("平行世界：同一种子下「不整改」与「所选整改」两次模拟的故障数，直接从模拟器计数（只有模拟车间才有）；"
                 "不经产品，不进产品结论、月度小结与金额")


def _parallel_daily(sim, sc: Scene, D: int, eqs: set[str], cats: set[str]) -> list[int]:
    """模拟器一侧：第 D 天起每天在效果评估范围内实际发生的故障数（含未上报的）。"""
    cnt = [0] * max(0, sc.days - D)
    for f in sim.failures:
        d = f.t // 1440
        if D <= d < sc.days and f.equipment in eqs and (not cats or f.category in cats):
            cnt[d - D] += 1
    return cnt


def _calls(provider: str, run_ids: list[str], request_ids: set[str] | None = None) -> dict:
    """本卡的调用：构建时新起的运行按 run_id 取；复用的 E2 运行按请求编号取（E2 的 run_id 覆盖整批场景）。"""
    from ..providers import calllog
    rq = request_ids or set()
    rows = [] if provider == "offline" else \
        [r for r in calllog.read_all(provider) if r.get("run_id") in run_ids or r.get("request_id") in rq]
    by = defaultdict(lambda: {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_cny": 0.0,
                              "latency": [], "models": set(), "errors": 0})
    for r in rows:
        a = by[r["role"]]
        a["calls"] += 1
        a["prompt_tokens"] += int(r.get("prompt_tokens") or 0)
        a["completion_tokens"] += int(r.get("completion_tokens") or 0)
        a["cost_cny"] += float(r.get("cost_cny") or 0.0)
        if r.get("latency_ms") is not None:
            a["latency"].append(float(r["latency_ms"]))
        if r.get("model"):
            a["models"].add(r["model"])
        if r.get("status") != "ok":
            a["errors"] += 1
    out = {}
    for role, a in by.items():
        lat = sorted(a["latency"])
        out[role] = {"calls": a["calls"], "prompt_tokens": a["prompt_tokens"],
                     "completion_tokens": a["completion_tokens"], "cost_cny": round(a["cost_cny"], 4),
                     "latency_ms_p50": lat[len(lat) // 2] if lat else None, "models": sorted(a["models"]),
                     "errors": a["errors"]}
    sample = [r["request_id"] for r in rows if r.get("request_id")][:8]
    return {"provider": provider, "run_ids": run_ids, "reused_request_ids": len(rq), "by_role": out,
            "request_ids_sample": sample,
            "total_calls": len(rows), "total_cost_cny": round(sum(a["cost_cny"] for a in out.values()), 4)}


def _source_request_ids(sdirs: list[Path], db_file: Path) -> set[str]:
    """复用运行里本场景用到的请求编号：每晚记录的 calls + 每张单抽取与追问的 request_ids。"""
    ids: set[str] = set()
    for sd in sdirs:
        for p in sd.glob("*/nights.jsonl"):
            for line in p.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    ids.update(json.loads(line).get("calls") or [])
    for t in _rows(db_file, "SELECT extraction FROM tickets"):
        ex = json.loads(t["extraction"] or "{}")
        ids.update(ex.get("request_ids") or [])
    return ids


def build_card(sc: Scene, scene_file: Path, card_id: str, out: Path, provider_name: str, fac: Factory,
               strengths: list[float], allow_fallback: bool = True, src: dict | None = None) -> dict:
    from ..providers.base import get_provider
    from ..simulator.leak import check_scene

    leak = check_scene(sc)
    if not leak["pass"]:
        raise SystemExit(f"{sc.scene_id} 泄漏检查不通过：{leak['fails'][:5]}")
    cdir = out / card_id
    if cdir.exists():
        shutil.rmtree(cdir)
    cdir.mkdir(parents=True)
    run_ids = []

    def prov_for(tag: str, read: list[Path]):
        rid = f"deck-{out.name}-{card_id}-{tag}-{dt.datetime.now().strftime('%H%M%S')}"
        run_ids.append(rid)
        inner = get_provider(provider_name, run_id=rid, allow_fallback=allow_fallback)
        return e2.CachingProvider(inner, write_path=cdir / f"cache-{tag}.jsonl", read_paths=read)

    t0 = time.time()
    matcher = e2.Matcher(fac, "off")
    reused: set[str] = set()
    if src:
        # 复用 E2 运行：基线取 observe，侦探与核查取 auto_check；主线库取 auto_check（含核查任务，上报与 observe 相同）
        s_obs, s_ac = src["observe"] / sc.scene_id, src["auto_check"] / sc.scene_id
        print(f"[deck] {card_id} {sc.scene_id}：复用 E2 运行 {src['observe'].name} / {src['auto_check'].name}",
              file=sys.stderr, flush=True)
        sdir, db_main = s_ac, s_ac / "timeline.db"
        n_obs = _nights(s_obs, sc, matcher, fac, s_obs / "timeline.db")
        n_ac = _nights(s_ac, sc, matcher, fac, db_main)
        nights = {s: (n_ac if s == "detective" else n_obs).get(s, []) for s in SYSTEMS}
        caches = [p for p in (src["observe"] / "extract_cache.jsonl", src["auto_check"] / "extract_cache.jsonl")
                  if p.exists()] + list(src.get("extra_caches", []))
        reused = _source_request_ids([s_obs, s_ac], db_main) | _source_request_ids([], s_obs / "timeline.db")
    else:
        print(f"[deck] {card_id} {sc.scene_id}：主线（四个系统，auto_check）…", file=sys.stderr, flush=True)
        prov = prov_for("main", [])
        e2.run_scene(sc, scene_file, cdir / "main", prov, SYSTEMS, "auto_check", 1.0, fac, leak)
        caches = [cdir / "cache-main.jsonl"]
        sdir = cdir / "main" / sc.scene_id
        db_main = sdir / "timeline.db"
        nights = _nights(sdir, sc, matcher, fac, db_main)
    checks = _checks(db_main, sc, sdir)
    det = nights.get("detective", [])
    push = _first(det, lambda h: h["rec"] and h["hit"] not in (None, "pending"))
    mention = _first(det, lambda h: h["hit"] not in (None, "pending"))
    confirm = None
    if push:
        for c in checks:
            if c["verdict"] == "confirmed" and (c["type"], c["key"]) == (push[1]["type"], push[1]["key"]):
                confirm = c
                break
    base_first = {}
    for s in ("b1", "b2", "b3"):
        f = _first(nights.get(s, []), lambda h: h["rec"] and h["hit"] not in (None, "pending"))
        base_first[s] = {"night": f[0], "hyp_id": f[1]["id"]} if f else None
    # 整改分支：决定日 = 证实次日（无证实时取首次推送次日；都没有则第 14 天），并留出 ≥ 21 天观察
    if confirm and confirm.get("result_day") is not None:
        D = confirm["result_day"] + 1
    elif push:
        D = push[0] + 2
    else:
        D = 14
    D = max(7, min(D, sc.days - MIN_POST_DAYS - 1))
    if push:
        scope_eq, scope_cats, scope_src = push[1]["scope"]["equipment"], push[1]["scope"].get("fault_categories") or [], "侦探假设的范围"
    elif sc.root_causes:
        rc0 = sc.root_causes[0]
        scope_eq, scope_cats, scope_src = rc0.answer.scope.equipment, rc0.answer.scope.fault_categories, "翻开的卡面范围（侦探未找到）"
    else:
        scope_eq, scope_cats, scope_src = [], [], None
    eqs = set(fac.expand_scope(scope_eq)) if scope_eq else set()
    fixes = []
    from ..simulator.engine import simulate
    pw_nofix = _parallel_daily(simulate(sc, strength=1.0, fac=fac), sc, D, eqs, set(scope_cats)) if eqs else []
    for fx in sc.fixes:
        print(f"[deck] {card_id}：整改分支 {fx.fix_id}（第 {D} 天生效）…", file=sys.stderr, flush=True)
        bp = prov_for(fx.fix_id, caches)
        e2.run_scene(sc, scene_file, cdir / f"fx-{fx.fix_id}", bp, [], "observe", 1.0, fac, leak,
                     fixes=[(fx.fix_id, D * 1440)])
        bdb = cdir / f"fx-{fx.fix_id}" / sc.scene_id / "timeline.db"
        key = lambda t: (t["d"], t["eq"], t["text"])  # noqa: E731
        pre_main = [key(t) for t in _tickets(db_main, sc, fac) if t["d"] < D]
        pre_br = [key(t) for t in _tickets(bdb, sc, fac) if t["d"] < D]
        if pre_main != pre_br:
            raise SystemExit(f"{sc.scene_id} 整改分支 {fx.fix_id} 生效前的上报与主线不一致（{len(pre_br)} vs {len(pre_main)} 条）："
                             "主线与分支不是同一代码或同一模拟器生成的，拒绝构建")
        weekly = []
        eff_at = dt.datetime.combine(sc.start_date + dt.timedelta(days=D), dt.time(0, 0),
                                     tzinfo=dt.timezone(dt.timedelta(hours=8))).isoformat()
        tmpdb = cdir / f"fx-{fx.fix_id}-eval.db"
        shutil.copy(bdb, tmpdb)
        from ..timeline.db import DB
        db = DB(str(tmpdb))
        last_day = sc.days
        for k in list(range(D + 7, last_day, 7)) + [last_day]:
            as_of = dt.datetime.combine(sc.start_date + dt.timedelta(days=k), dt.time(0, 0),
                                        tzinfo=dt.timezone(dt.timedelta(hours=8))).isoformat()
            if eqs:
                r = compare(db, equipment=sorted(eqs), categories=scope_cats or None, effective_at=eff_at,
                            as_of=as_of, fac=fac)
            else:
                r = {"status": "insufficient_data", "conclusion": "空白局：没有可评估的范围", "reasons": []}
            weekly.append({"as_of_day": k, **{x: r.get(x) for x in (
                "status", "conclusion", "reasons", "pre", "post", "rate_ratio", "p_decrease", "control_rate_ratio",
                "control_equipment", "ratio_lower_bound", "downtime_saved_min", "downtime_formula", "post_days",
                "caveat", "expected_post_at_pre_rate", "controlled", "preliminary", "control_kind", "control_label",
                "background_rate_ratio", "did_rate_ratio", "did_p_decrease")}})
            if weekly[-1]["as_of_day"] == last_day and weekly[-2:-1] and weekly[-2]["as_of_day"] == last_day:
                weekly.pop()
        db.close()
        tmpdb.unlink()
        final = weekly[-1] if weekly else None
        fixes.append({"fix_id": fx.fix_id, "label": fx.label, "kind": fx.kind, "correct": fx.correct,
                      "targets": fx.targets, "tickets_after": _tickets(bdb, sc, fac, since_day=D),
                      "events_after": [v for v in _events(bdb, sc) if v["d"] >= D],
                      "daily_scope": _scope_daily(bdb, sc, fac, eqs, set(scope_cats)) if eqs else [],
                      "weekly_effect": weekly,
                      "value_example": value_summary(final or {}, 600.0) if final else None,
                      "parallel_world": ({"note": PARALLEL_NOTE, "from_day": D,
                                          "scope": {"equipment": sorted(eqs), "fault_categories": scope_cats},
                                          "daily_nofix": pw_nofix,
                                          "daily_fix": _parallel_daily(simulate(sc, strength=1.0, fac=fac,
                                                                                fixes=[(fx.fix_id, D * 1440)]),
                                                                       sc, D, eqs, set(scope_cats))}
                                         if eqs else None)})
    # 强度滑块：几档根因强度下，侦探与 B1 首次发现（建议核查且命中）的天数
    strength_rows = []
    for s_ in [1.0] + [x for x in strengths if x != 1.0]:
        if s_ == 1.0:
            sd = sdir
        else:
            print(f"[deck] {card_id}：强度 {s_} …", file=sys.stderr, flush=True)
            sp = prov_for(f"s{int(s_ * 100)}", caches)
            e2.run_scene(sc, scene_file, cdir / f"s{int(s_ * 100)}", sp, ["detective", "b1"], "observe", s_, fac, leak)
            sd = cdir / f"s{int(s_ * 100)}" / sc.scene_id
        nn = nights if s_ == 1.0 else _nights(sd, sc, matcher, fac, sd / "timeline.db")
        row = {"strength": s_, "attributed_in_window": e2.attributed_in_window(sc, s_) if sc.root_causes else {}}
        for sys_ in ("detective", "b1"):
            f = _first(nn.get(sys_, []), lambda h: h["rec"] and h["hit"] not in (None, "pending"))
            row[sys_] = f[0] if f else None
        strength_rows.append(row)
    tickets = _tickets(db_main, sc, fac)
    card = {
        "schema_version": CARD_SCHEMA, "card_id": card_id, "start_date": sc.start_date.isoformat(), "days": sc.days,
        "synthetic": True, "blank": not sc.root_causes,
        "timeline": {"tickets": tickets, "events": _events(db_main, sc)},
        "nights": nights, "checks": checks,
        "moments": {"first_push": {"night": push[0], "hyp_id": push[1]["id"]} if push else None,
                    "first_mention": {"night": mention[0], "hyp_id": mention[1]["id"]} if mention else None,
                    "confirm": confirm, "baselines_first": base_first},
        "decision_day": D, "effect_scope": {"equipment": sorted(eqs), "fault_categories": scope_cats, "source": scope_src},
        "daily_scope_nofix": _scope_daily(db_main, sc, fac, eqs, set(scope_cats)) if eqs else [],
        "fixes": fixes, "strength": strength_rows,
        "safety_items": [{"id": t["id"], "d": t["d"], "eq": t["eq"], "text": t["text"], "terms": t["safety_terms"]}
                         for t in tickets if t["safety"]],
        "reveal": {"scene_id": sc.scene_id, "title": sc.title, "signal_strength": sc.signal_strength,
                   "root_causes": [{"rc_id": rc.rc_id, "summary": rc.summary, "type": rc.answer.type,
                                    "key": rc.answer.key, "scope": rc.answer.scope.model_dump(),
                                    "visibility": rc.visibility, "active_days": list(rc.active_days),
                                    "attributed_in_window": e2.attributed_in_window(sc, 1.0)[rc.rc_id]}
                                   for rc in sc.root_causes]},
        "calls": _calls(provider_name, run_ids, reused),
        "skipped_systems": {"b2": "需平台模型，未运行"} if provider_name == "offline" else {},
        "source": ({"kind": "e2_runs", "observe": src["observe_meta"], "auto_check": src["ac_meta"]} if src
                   else {"kind": "built"}),
        "build_seconds": round(time.time() - t0, 1),
    }
    (out / f"{card_id}.json").write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
    return card


def _locate_runs(dirs: list[str], provider_name: str) -> dict:
    """E2 运行目录（可多批）→ {scene_id: {"observe": 目录, "auto_check": 目录, ...}}，并核对 provider、强度、模拟器源码。"""
    found: dict[str, dict] = defaultdict(dict)
    sim_now = e2.simulator_hashes()
    for d in dirs:
        rd = Path(d)
        m = json.loads((rd / "run_meta.json").read_text(encoding="utf-8"))
        if m.get("status") != "ok":
            raise SystemExit(f"{rd} 运行未完成（status = {m.get('status')}），不能复用")
        if m["provider"] != provider_name:
            raise SystemExit(f"{rd} 的 provider = {m['provider']}，与 --provider {provider_name} 不一致")
        if float(m.get("strength", 1.0)) != 1.0:
            raise SystemExit(f"{rd} 是强度 {m.get('strength')} 的运行，主线只能复用强度 1.0")
        if m.get("simulator_sha256") != sim_now:
            raise SystemExit(f"{rd} 运行时的模拟器源码哈希与当前代码不一致，整改分支无法与主线共享历史")
        pol = m.get("policy", "observe")
        need = {"b1", "b2", "b3"} if pol == "observe" else {"detective"}
        if not need <= set(m.get("systems") or []):
            raise SystemExit(f"{rd}（{pol}）缺系统 {sorted(need - set(m.get('systems') or []))}")
        for sid, info in m["scenes"].items():
            if pol in found[sid]:
                raise SystemExit(f"场景 {sid} 在多个 {pol} 运行里出现")
            found[sid][pol] = rd
            found[sid][pol + "_meta"] = {"dir": rd.name, "run_id": m["run_id"], "code_sha256": m["code_sha256"],
                                         "scene_sha256": info["sha256"], "started": m.get("started")}
    return found


def build(scenes_path: str, card_scene_ids: list[str] | None, provider_name: str, out_dir: str, *,
          strengths: list[float], label: str | None = None, allow_fallback: bool = True,
          from_run: list[str] | None = None, strength_cards: str = "first") -> dict:
    fac = load_factory()
    scenes, errs = e2.load_scenes(scenes_path)
    if errs:
        raise SystemExit("场景校验不通过：\n" + "\n".join(errs))
    by_id = {sc.scene_id: (sc, f) for sc, f in scenes}
    ids = card_scene_ids or list(by_id)
    missing = [x for x in ids if x not in by_id]
    if missing:
        raise SystemExit(f"场景不存在：{missing}")
    dup = sorted({x for x in ids if ids.count(x) > 1})
    if dup:
        raise SystemExit(f"同一场景发了两张牌：{dup}")
    runs = _locate_runs(from_run, provider_name) if from_run else {}
    if from_run:
        probs = []
        for sid in ids:
            r = runs.get(sid, {})
            for pol in ("observe", "auto_check"):
                if pol not in r:
                    probs.append(f"{sid} 没有 {pol} 运行")
                elif r[pol + "_meta"]["scene_sha256"] != e2.sha256_file(by_id[sid][1]):
                    probs.append(f"{sid} 场景文件哈希与 {pol} 运行记录不一致")
        if probs:
            raise SystemExit("复用 E2 运行前核对失败：\n" + "\n".join(probs))
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    cards = []
    card_id = None
    try:
        for i, sid in enumerate(ids, 1):
            sc, f = by_id[sid]
            card_id = f"C{i}"
            src = None
            if from_run:
                r = runs[sid]
                src = {"observe": r["observe"], "auto_check": r["auto_check"], "observe_meta": r["observe_meta"],
                       "ac_meta": r["auto_check_meta"]}
            c = build_card(sc, f, card_id, out, provider_name, fac,
                           strengths if (strength_cards == "all" or i == 1) else [], allow_fallback, src=src)
            cards.append({"card_id": card_id, "file": f"{card_id}.json", "blank": c["blank"], "days": c["days"]})
    except (e2.RunAbort, BudgetExceeded) as e:
        # 花费上限或平台余额不足（D-017 §2b）：整次构建立即中止，不写 deck.json，页面也不再列出这个卡组
        status = f"aborted: {e if isinstance(e, e2.RunAbort) else abort_reason(e)}"
        _write_status(out, status, cards, card_id)
        stale = out / "deck.json"
        if stale.exists():                       # 牌目录已被清掉重建，旧 deck.json 不再对得上
            stale.replace(out / "deck-before-abort.json")
        _drop_from_index(out)
        raise SystemExit(f"[deck] 卡组构建中止：{status}；已完成 {len(cards)} 张，未写 deck.json（见 build_status.json）")
    deck = {
        "schema_version": DECK_SCHEMA, "deck_id": out.name, "provider": provider_name,
        "replay_label": label or (MOCK_LABEL if provider_name == "mock" else OFFLINE_LABEL if provider_name == "offline" else
                                  f"回放：{dt.date.today().isoformat()} 平台实测，请求编号见附录"),
        "platform_note": "经 OpenCSG AI Gateway 调用平台模型（平台指向以主办方通知为准）",
        "synthetic_note": "场景为合成数据（模拟车间），非真实工厂记录",
        "created": dt.datetime.now().isoformat(timespec="seconds"), "contract": CONTRACT_VERSION,
        "code_sha256": e2.code_snapshot_hash(), "simulator_sha256": e2.simulator_hashes(),
        "factory": {"lines": fac.data["lines"],
                    "equipment": {e: {"line": v["line"], "type": v["type"], "name": (v.get("aliases") or [e])[0]}
                                  for e, v in fac.equipment.items()},
                    "assets": {a: v.get("name", a) for a, v in fac.assets.items()},
                    "categories": fac.categories, "shifts": {k: v.get("name", k) for k, v in fac.shifts.items()}},
        "cards": cards,
        "source": {"kind": "e2_runs", "dirs": [Path(x).name for x in from_run]} if from_run else {"kind": "built"},
    }
    (out / "deck.json").write_text(json.dumps(deck, ensure_ascii=False, indent=1), encoding="utf-8")
    _write_status(out, "ok", cards, None)
    # 卡组索引（页面列出可选卡组）
    idx_p = out.parent / "index.json"
    idx = json.loads(idx_p.read_text(encoding="utf-8")) if idx_p.exists() else {"decks": []}
    idx["decks"] = [d for d in idx["decks"] if d["deck_id"] != out.name] + [
        {"deck_id": out.name, "provider": provider_name, "created": deck["created"], "cards": len(cards)}]
    idx_p.write_text(json.dumps(idx, ensure_ascii=False, indent=1), encoding="utf-8")
    return deck


def _write_status(out: Path, status: str, cards: list[dict], aborted_card: str | None) -> None:
    rec = {"status": status, "cards_done": [c["card_id"] for c in cards], "aborted_card": aborted_card,
           "at": dt.datetime.now().isoformat(timespec="seconds")}
    (out / "build_status.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def _drop_from_index(out: Path) -> None:
    idx_p = out.parent / "index.json"
    if idx_p.exists():
        idx = json.loads(idx_p.read_text(encoding="utf-8"))
        idx["decks"] = [d for d in idx.get("decks", []) if d.get("deck_id") != out.name]
        idx_p.write_text(json.dumps(idx, ensure_ascii=False, indent=1), encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m onedept.demo.deck")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--scenes", required=True)
    b.add_argument("--cards", help="scene_id 逗号分隔（按此顺序发牌）；缺省为目录里全部场景")
    b.add_argument("--provider", default="mock", choices=["mock", "gateway", "offline"])
    b.add_argument("--out", required=True)
    b.add_argument("--strengths", default="0.5,0.25", help="除 1.0 外的强度档；空串不跑")
    b.add_argument("--strength-cards", default="first", choices=["first", "all"], help="强度档只给主牌（第一张）还是全部牌")
    b.add_argument("--label")
    b.add_argument("--no-fallback", action="store_true")
    b.add_argument("--from-run", help="复用 E2 运行目录（observe 与 auto_check，可多批），逗号分隔；不再重跑主线")
    args = ap.parse_args(argv)
    deck = build(args.scenes, [x for x in (args.cards or "").split(",") if x] or None, args.provider, args.out,
                 strengths=[float(x) for x in args.strengths.split(",") if x.strip()], label=args.label,
                 allow_fallback=not args.no_fallback,
                 from_run=[x for x in (args.from_run or "").split(",") if x.strip()] or None,
                 strength_cards=args.strength_cards)
    print(json.dumps({k: deck[k] for k in ("deck_id", "provider", "replay_label", "cards")}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
