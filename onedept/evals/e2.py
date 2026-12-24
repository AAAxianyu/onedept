"""E2 埋点场景评测：运行器、判题器、合成对照记录。运行器与判题器只走产品 HTTP 入口。

  python -m onedept.evals.e2 run   --scenes <目录> --provider mock|gateway|offline --out <运行目录>
                                   [--systems detective,b1,b2,b3] [--policy auto_check|observe]
                                   [--strength 1.0] [--no-fallback] [--reuse-extraction <主运行目录>]
                                   [--only <scene_id,...>]（按花费上限分批）
  python -m onedept.evals.e2 judge --scenes <目录> --runs <运行目录[,运行目录…]> [--out <报告.json>] [--llm-judge gateway|off]
  python -m onedept.evals.e2 synth --scenes <目录> --base-run <运行目录> --out <目录> --mode perfect|wrong|stuffed

- 每个场景先过 validate 与 leakcheck，任一不通过整次拒绝运行（不调用任何模型）。
- 每个场景一个全新时间线数据库，各系统共用同一份上报与事件（抽取只做一次）。
- 场景答案、说明、整改只在运行器的模拟器一侧，不写入产品数据库。
- 判题口径见 contracts/judging.md（contracts/1.1）；阈值见 DECISIONS D-009 §4；D-010：阈值只对 observe 运行计。
- mock 运行只证明流程可用，不作材料。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import shutil
import statistics
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

from .. import config
from ..contracts.judge import CONTRACT_VERSION, is_multi_value, norm_key, resolve_key, structured_match
from ..contracts.models import NightRecord, Scene
from ..contracts.validate import validate_scene_file
from ..detective.engine import MAX_REFUTATIONS, REOPEN_LABEL
from ..factory import Factory, load_factory
from . import fallbacks
from ..providers.base import BALANCE_REASON, MAX_TOKENS, BudgetExceeded, CallResult, Provider, abort_reason

SYSTEMS = ("detective", "b1", "b2", "b3")
EXTRACT_ROLES = {"extract", "followup", "clue"}
THRESHOLDS = {  # D-009 §4（2026-12-16 18:28 写入）
    "E2-1 强中信号 top-1 发现率": ("detective", "e2_1_top1", ">=", 0.70),
    "E2-1 强中信号 top-3 发现率": ("detective", "e2_1_top3", ">=", 0.85),
    "E2-2 仅口语可见 top-3 发现率（本系统）": ("detective", "e2_2_top3", ">=", 0.50),
    "E2-2 仅口语可见 top-3 发现率（B1 须 ≤ 20%）": ("b1", "e2_2_top3", "<=", 0.20),
    "E2-3 空白对照 建议核查每周新增（去重）": ("detective", "e2_3_new_per_week", "<=", 0.5),
    "E2-3 空白对照 高置信误报（去重）": ("detective", "e2_3_high_conf", "<=", 0),
    "E2-4 每晚假设数上限": ("detective", "e2_4_max_per_night", "<=", 3),
    "E2-5 模型原始引用有效率": ("detective", "e2_5_raw_validity", ">=", 0.90),
    "E2-5 校验后引用有效率": ("detective", "e2_5_post_validity", ">=", 1.0),
}
MOCK_NOTE = "mock：只证明流程可用，不作材料"
OFFLINE_RUN_NOTE = "provider=offline：统计模式，未接平台模型（侦探走 B3 路径、B2 未运行、抽取用规则）；合成场景，可进备用材料，须标明「合成场景、未接平台模型」"


# ====================================================================== 工具

def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def code_snapshot_hash() -> str:
    h = hashlib.sha256()
    files = sorted(list((config.DEV_DIR / "onedept").rglob("*.py")) + list(config.CONFIG_DIR.glob("*.json")))
    for f in files:
        h.update(str(f.relative_to(config.DEV_DIR)).encode())
        h.update(b"\0")
        h.update(f.read_bytes())
    return h.hexdigest()


def simulator_hashes() -> dict:
    """模拟器源码哈希（D-011 §4）：engine.py、text.py 各自的 SHA-256，及 onedept/simulator/*.py 按文件名排序拼接后的 SHA-256。"""
    d = config.DEV_DIR / "onedept" / "simulator"
    fs = sorted(d.glob("*.py"), key=lambda p: p.name)
    return {"engine.py": sha256_file(d / "engine.py"), "text.py": sha256_file(d / "text.py"),
            "simulator_concat": hashlib.sha256(b"".join(f.read_bytes() for f in fs)).hexdigest()}


def attributed_in_window(sc: Scene, strength: float) -> dict[str, int]:
    """每个根因在发现窗口（生效起 14 天，截到场景末日）内归因于它的故障条数。从模拟器一侧算，只写进判题输出。"""
    from ..simulator.engine import simulate
    sim = simulate(sc, strength=strength)
    out = {}
    for rc in sc.root_causes:
        a0 = rc.active_days[0]
        w_end = min(a0 + 13, sc.days - 1)
        out[rc.rc_id] = sum(1 for f in sim.failures if f.caused_by == rc.rc_id and a0 <= f.t // 1440 <= w_end)
    return out


def scene_files(path: str) -> list[Path]:
    p = Path(path)
    if p.is_file():
        return [p]
    return sorted(x for x in p.glob("*.json") if not x.name.endswith(".leakcheck.json"))


def load_scenes(path: str) -> tuple[list[tuple[Scene, Path]], list[str]]:
    out, errs = [], []
    for f in scene_files(path):
        sc, e = validate_scene_file(f)
        if e:
            errs += [f"{f.name}: {x}" for x in e]
        else:
            out.append((sc, f))
    return out, errs


def ts_iso(sim, t: float) -> str:
    return sim.ts_of(int(t)).isoformat()


def technician_on(scene: Scene, fac: Factory, day: int, shift: str) -> str:
    t = fac.data["default_roster"]["technicians"][shift]
    for o in scene.roster.overrides:
        if o.role == "technician" and shift in o.shifts and o.days[0] <= day <= o.days[1]:
            t = o.code
    return t


# ====================================================================== 抽取缓存

class CachingProvider(Provider):
    """包住真实 provider：上报抽取类角色（extract / followup / clue）按（角色、模型、消息全文）哈希缓存。

    D-010：auto_check 加跑复用主运行的抽取结果。命中缓存不发调用、不计花费，在 run_meta 里计数。
    """

    def __init__(self, inner: Provider, write_path: Path, read_paths: list[Path] | None = None):
        self.inner = inner
        self.name = inner.name
        self.roles = inner.roles
        self.run_id = inner.run_id
        self.allow_fallback = inner.allow_fallback
        self.write_path = write_path
        self.cache: dict[str, dict] = {}
        self.hits = 0
        self.misses = 0
        for p in read_paths or []:
            if p.exists():
                for line in p.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        r = json.loads(line)
                        self.cache[r["k"]] = r

    def _key(self, role: str, messages: list[dict]) -> str:
        model = self.roles.model_for(role)
        key = [role, model, messages]
        if self.inner.name == "gateway":
            # D-018：平台调用的抽取结果还取决于附加参数（例如关不关推理），参数不同不能共用缓存。
            # mock 运行不发参数，键保持原样，已有的 mock 缓存照常复用。
            key.append(self.roles.request_params(role, model))
        payload = json.dumps(key, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def chat_json(self, role, messages, *, purpose, mock_fn, max_tokens=800, temperature=0.0) -> CallResult:
        if role not in EXTRACT_ROLES:
            return self.inner.chat_json(role, messages, purpose=purpose, mock_fn=mock_fn, max_tokens=max_tokens,
                                        temperature=temperature)
        k = self._key(role, messages)
        if k in self.cache:
            r = self.cache[k]
            self.hits += 1
            return CallResult(ok=True, provider=r["provider"], model=r["model"], request_id=r["request_id"],
                              data=r["data"], text=None, extra={"cached": True})
        self.misses += 1
        res = self.inner.chat_json(role, messages, purpose=purpose, mock_fn=mock_fn, max_tokens=max_tokens,
                                   temperature=temperature)
        if res.ok:
            rec = {"k": k, "role": role, "provider": res.provider, "model": res.model, "request_id": res.request_id,
                   "data": res.data}
            self.cache[k] = rec
            with self.write_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return res

    def embed(self, texts, *, purpose, mock_fn):
        return self.inner.embed(texts, purpose=purpose, mock_fn=mock_fn)

    def rerank(self, query, docs, *, purpose, mock_fn):
        return self.inner.rerank(query, docs, purpose=purpose, mock_fn=mock_fn)

    def transcribe(self, audio, filename, *, purpose, mock_fn):
        return self.inner.transcribe(audio, filename, purpose=purpose, mock_fn=mock_fn)


# ====================================================================== 运行器

class RunAbort(RuntimeError):
    pass


def _abort_on_402(r) -> None:
    """产品入口返回 402 = 本地花费上限或平台余额不足：整次运行立即中止，不逐条、逐晚失败后跑完。
    余额不足时 status 记「aborted: 平台余额不足」（D-017 §2b）。"""
    if r.status_code != 402:
        return
    try:
        detail = str(r.json().get("detail") or "")
    except Exception:
        detail = ""
    raise RunAbort(BALANCE_REASON if detail.startswith(BALANCE_REASON) else (detail or "花费上限"))


def _timeline_items(sim, n_days: int) -> dict[int, list[tuple]]:
    """把模拟输出排成按天分组的时间线：事件、上报、结案（结案排在本单上报之后）、当天暴露量（日终）。"""
    items: list[tuple] = []
    for ev in sim.events:
        if ev.logged:
            items.append((float(ev.t), 0, "event", ev))
    for f in sim.failures:
        rt = f.t + f.report_delay
        items.append((float(rt), 1, "report", f))
        items.append((float(max(f.t + f.downtime, rt)) + 0.5, 2, "close", f))
    for d in range(n_days):
        items.append((d * 1440 + 1439.9, 3, "exposure", d))
    items.sort(key=lambda x: (x[0], x[1]))
    by_day: dict[int, list[tuple]] = defaultdict(list)
    for it in items:
        d = int(it[0] // 1440)
        if d < n_days:
            by_day[d].append(it)
    return by_day


def _post(c, url: str, body: dict) -> dict:
    r = c.post(url, json=body)
    _abort_on_402(r)
    if r.status_code != 200:
        raise RuntimeError(f"{url} → http_{r.status_code} {r.text[:200]}")
    return r.json()


def _followup_answer(sim, f, field: str | None, fac: Factory) -> str:
    if field == "equipment" or field is None:
        if f.followup_answer:
            return f.followup_answer
        al = [a for a in fac.equipment[f.equipment]["aliases"] if "#" not in a and "-" not in a]
        return "是" + (al[0] if al else f.equipment)
    if field == "symptom":
        return fac.modes[f.mode_id].symptom_phrases[0]
    return "不清楚"


def run_scene(scene: Scene, scene_path: Path, out: Path, provider, systems: list[str], policy: str,
              strength: float, fac: Factory, leak: dict, fixes: list[tuple[str, int]] | None = None) -> dict:
    """fixes 只给演示卡组的整改分支用（M3）：[(fix_id, 生效分钟)]；E2 正式运行不传。"""
    from fastapi.testclient import TestClient

    from ..simulator.engine import simulate
    from ..simulator.verify import respond
    from ..web.app import create_app

    from ..providers.offline import is_offline
    if is_offline(provider):
        systems = [s for s in systems if s != "b2"]      # 统计模式：B2 需平台模型，不运行（D-012）
    sdir = out / scene.scene_id
    if sdir.exists():
        shutil.rmtree(sdir)
    sdir.mkdir(parents=True)
    (sdir / "leakcheck.json").write_text(json.dumps(leak, ensure_ascii=False, indent=1), encoding="utf-8")
    sim = simulate(scene, strength=strength, fac=fac, fixes=fixes)
    app = create_app(str(sdir / "timeline.db"), provider=provider)
    c = TestClient(app)
    by_day = _timeline_items(sim, scene.days)
    fkey2tid: dict[str, str] = {}
    stats = {"reports": 0, "followups": 0, "report_errors": 0, "closures": 0, "events": 0, "night_failed": 0,
             # D-019：按系统分别记失败的夜晚（失败的一晚计为该晚未发现），并列出是哪一晚、什么错误
             "night_failed_by_system": {s: 0 for s in systems}, "night_failed_detail": [],
             "checks": 0, "prompt_chars": defaultdict(list)}
    fb_tally = fallbacks.Tally()        # D-021：抽取退回规则的上报（按原因）
    for s in systems:
        (sdir / s).mkdir()
    pending_check: dict | None = None
    t_scene = time.time()
    for d in range(scene.days):
        date = sim.date_of(d).isoformat()
        # 前一晚派出的核查：今天上午回报，模拟设备员确认系统建议的判定
        if pending_check is not None:
            pc = pending_check
            pending_check = None
            hyp = pc["hyp"]
            reopened = hyp["statement"].startswith(REOPEN_LABEL)
            resp = respond(scene, hyp, night=pc["night"], fac=fac, attempt=1 if reopened else 0)
            t_res = ts_iso(sim, d * 1440 + 600)
            k = _post(c, f"/api/tasks/{pc['kid']}/result",
                      {"result_text": resp["text"], "result_by": pc["assignee"], "ts": t_res})
            k = _post(c, f"/api/tasks/{pc['kid']}/verdict",
                      {"verdict": k["suggested_verdict"], "actor": "EQ01", "ts": ts_iso(sim, d * 1440 + 605)})
            with (sdir / "detective" / "checks.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"night": pc["night"], "result_day": d, "hyp_id": hyp["hyp_id"],
                                     "cause_type": hyp["cause_type"], "cause_key": hyp["cause_key"],
                                     "scope": hyp["scope"], "task_id": pc["kid"], "sim_verdict": resp["verdict"],
                                     "suggested": k.get("suggested_verdict"), "final": k.get("verdict"),
                                     "hit_rc": resp["hit_rc"], "reopened": reopened}, ensure_ascii=False) + "\n")
        for (_t, _o, kind, obj) in by_day.get(d, []):
            if kind == "event":
                _post(c, "/api/events", {"kind": obj.kind, "asset": obj.asset, "ts": ts_iso(sim, obj.t),
                                         "label": obj.label, "attrs": obj.attrs, "source": "sim", "synthetic": True})
                stats["events"] += 1
            elif kind == "report":
                body = {"text": obj.text, "reporter": obj.reporter, "reported_at": ts_iso(sim, obj.t + obj.report_delay),
                        "source": "sim", "synthetic": True}
                r = c.post("/api/reports", json=body)
                _abort_on_402(r)
                if r.status_code != 200:
                    stats["report_errors"] += 1
                    continue
                js = r.json()
                if js["status"] == "need_followup":
                    stats["followups"] += 1
                    ans = _followup_answer(sim, obj, js.get("field"), fac)
                    r = c.post(f"/api/reports/{js['draft_id']}/answer", json={"answer": ans})
                    _abort_on_402(r)            # 追问答复要重新抽取，也会调用模型
                    if r.status_code != 200:
                        stats["report_errors"] += 1
                        continue
                    js = r.json()
                fkey2tid[obj.fkey] = js["ticket"]["id"]
                fb_tally.add_extraction(js["ticket"]["id"], js["ticket"].get("extraction"))
                stats["reports"] += 1
            elif kind == "close":
                tid = fkey2tid.get(obj.fkey)
                if not tid:
                    continue
                logged = scene.roster.repairer_logged
                _post(c, f"/api/tickets/{tid}/close",
                      {"ended_at": ts_iso(sim, obj.t + obj.downtime), "started_at": ts_iso(sim, obj.t),
                       "repairer": obj.repairer if logged else None, "actor": obj.repairer if logged else "EQ01"})
                stats["closures"] += 1
            elif kind == "exposure":
                rows = [{"date": date, "shift": x.shift, "equipment": x.equipment, "run_hours": x.run_hours,
                         "output": x.output, "operator": x.operator} for x in sim.exposure if x.day == d]
                _post(c, "/api/exposure", {"rows": rows, "source": "sim", "synthetic": True})
        # 每晚：各系统依次运行，各自只读截至当晚 24:00 的记录
        for s in systems:
            r = c.post("/api/nightly/run", json={"system": s, "night_date": date, "scene_id": scene.scene_id, "night": d})
            _abort_on_402(r)                    # 不能记成这一晚失败、接着跑完（那样会被判成「未发现」）
            if r.status_code == 200:
                js = r.json()
                rec, drops = js["record"], js.get("drops", [])
                if js.get("prompt_chars"):
                    stats["prompt_chars"][s].append(js["prompt_chars"])
            else:
                rec = {"schema_version": "nightrecord/1", "scene_id": scene.scene_id, "system": s, "night": d,
                       "date": date, "hypotheses": [], "raw_citations": 0, "raw_citations_valid": 0,
                       "status": "failed", "error": f"http_{r.status_code}", "calls": []}
                drops = []
            NightRecord.model_validate(rec)
            if rec["status"] == "failed":
                stats["night_failed"] += 1
                stats["night_failed_by_system"][s] += 1
                stats["night_failed_detail"].append({"system": s, "night": d, "error": rec.get("error")})
            with (sdir / s / "nights.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if drops:
                with (sdir / s / "drops.jsonl").open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"night": d, "drops": drops}, ensure_ascii=False) + "\n")
            # auto_check：侦探派出排名最高、尚未核查过的建议核查假设
            if s == "detective" and policy == "auto_check" and d < scene.days - 1:
                pending_check = _dispatch(c, rec, scene, fac, sim, d)
                if pending_check:
                    stats["checks"] += 1
    app.state.db.close()  # 落盘（WAL 合并），判题器读的是完整的数据库文件
    stats["extraction_fallback"] = fb_tally.to_dict()
    stats["seconds"] = round(time.time() - t_scene, 1)
    stats["prompt_chars"] = {k: {"max": max(v), "mean": round(sum(v) / len(v))} for k, v in stats["prompt_chars"].items() if v}
    return stats


def _dispatch(c, rec: dict, scene: Scene, fac: Factory, sim, d: int) -> dict | None:
    if rec["status"] != "ok":
        return None
    hyps_all = c.get("/api/hypotheses", params={"system": "detective"}).json()
    done = defaultdict(set)
    ref_n: dict[tuple[str, str], int] = defaultdict(int)
    reopen_used = set()
    for h in hyps_all:
        k = (h["cause_type"], norm_key(h["cause_key"]))
        if h["status"] in ("dispatched", "confirmed", "refuted"):
            done[h["status"]].add(k)
        if h["status"] == "refuted":
            ref_n[k] += 1
        if h["statement"].startswith(REOPEN_LABEL) and h["status"] != "proposed":
            reopen_used.add(k)  # 重新提出后已再派过一次核查
    # 证伪过的：只有侦探按 D-011 条件重新提出（带标记）的，且还没再派过，才可再派一次；证伪两次后不再派
    blocked = (done["dispatched"] | done["confirmed"] | reopen_used
               | {k for k, n in ref_n.items() if n >= MAX_REFUTATIONS})
    for h in sorted(rec["hypotheses"], key=lambda x: x["rank"]):
        k = (h["cause_type"], norm_key(h["cause_key"]))
        if not h["recommend_check"] or k in blocked:
            continue
        if ref_n.get(k) and not h["statement"].startswith(REOPEN_LABEL):
            continue
        t_night = ts_iso(sim, d * 1440 + 1410)
        k = _post(c, f"/api/hypotheses/{h['hyp_id']}/tasks",
                  {"what": (h.get("check_action") or h["statement"])[:200], "actor": "detective", "ts": t_night})
        assignee = technician_on(scene, fac, d + 1, "A")
        _post(c, f"/api/tasks/{k['id']}/assign",
              {"assignee": assignee, "shift": "A", "due": ts_iso(sim, (d + 1) * 1440 + 960), "actor": "EQ01",
               "ts": ts_iso(sim, d * 1440 + 1415)})
        return {"kid": k["id"], "hyp": h, "night": d, "assignee": assignee}
    return None


def run(scenes_path: str, provider_name: str, out_dir: str, *, systems: list[str], policy: str = "observe",
        strength: float = 1.0, allow_fallback: bool = True, reuse_extraction: str | None = None,
        only: list[str] | None = None) -> dict:
    from ..providers import calllog
    from ..providers.base import get_provider
    from ..simulator.leak import check_scene

    fac = load_factory()
    for s in systems:
        if s not in SYSTEMS:
            raise SystemExit(f"未知系统 {s}")
    scenes, errs = load_scenes(scenes_path)
    if errs:
        raise SystemExit("场景校验不通过，拒绝运行：\n" + "\n".join(errs))
    if only:
        missing = set(only) - {sc.scene_id for sc, _ in scenes}
        if missing:
            raise SystemExit(f"--only 里的场景不存在：{sorted(missing)}")
        scenes = [(sc, f) for sc, f in scenes if sc.scene_id in only]
    if not scenes:
        raise SystemExit("没有场景文件")
    leaks = {}
    for sc, f in scenes:
        lk = check_scene(sc)
        if not lk["pass"]:
            raise SystemExit(f"{f.name} 泄漏检查不通过，拒绝运行：\n" + "\n".join(lk["fails"][:20]))
        leaks[sc.scene_id] = lk
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    run_id = f"e2-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}"
    inner = get_provider(provider_name, run_id=run_id, allow_fallback=allow_fallback)
    skipped_systems = {}
    if inner.name == "offline" and "b2" in systems:
        from ..providers.offline import B2_SKIPPED
        systems = [s for s in systems if s != "b2"]
        skipped_systems["b2"] = B2_SKIPPED
    reads = [Path(x) / "extract_cache.jsonl" for x in (reuse_extraction or "").split(",") if x.strip()]
    for rp in reads:
        if not rp.exists():
            raise SystemExit(f"找不到主运行的抽取缓存 {rp}")
    cache_path = out / "extract_cache.jsonl"
    if cache_path.exists():
        cache_path.unlink()
    prov = CachingProvider(inner, cache_path, reads)
    t0 = time.time()
    meta = {"run_id": run_id, "contract": CONTRACT_VERSION, "provider": inner.name, "allow_fallback": allow_fallback,
            "models": dict(inner.roles.models) if inner.name != "offline" else {}, "policy": policy,
            "request_params": inner.roles.describe() if inner.name != "offline" else {},
            "timeouts_s": inner.roles.timeouts_by_role() if inner.name == "gateway" else {},
            "strength": strength, "systems": systems, "skipped_systems": skipped_systems,
            "scenes": {sc.scene_id: {"file": f.name, "sha256": sha256_file(f), "days": sc.days,
                                     "signal_strength": sc.signal_strength} for sc, f in scenes},
            "code_sha256": code_snapshot_hash(), "simulator_sha256": simulator_hashes(),
            "reuse_extraction": reuse_extraction,
            "started": dt.datetime.fromtimestamp(t0).isoformat(timespec="seconds"), "per_scene": {},
            "note": MOCK_NOTE if inner.name == "mock" else OFFLINE_RUN_NOTE if inner.name == "offline"
            else "provider=gateway"}
    h = hashlib.sha256()
    for sc, f in scenes:
        h.update(f.name.encode() + b"\0" + f.read_bytes())
    meta["scenes_sha256"] = h.hexdigest()
    status = "ok"
    mock_log = calllog.log_path("mock") if inner.name == "mock" else None
    offsets: list[tuple[str, int]] = []      # mock：每个场景开始时调用日志的字节位置，用来分场景估花费
    try:
        for sc, f in scenes:
            print(f"[e2] {sc.scene_id} …", file=sys.stderr, flush=True)
            if mock_log is not None:
                offsets.append((sc.scene_id, mock_log.stat().st_size if mock_log.exists() else 0))
            meta["per_scene"][sc.scene_id] = run_scene(sc, f, out, prov, systems, policy, strength, fac,
                                                       leaks[sc.scene_id])
    except RunAbort as e:
        status = f"aborted: {e}"
    meta["status"] = status
    meta["seconds"] = round(time.time() - t0, 1)
    # D-019：失败的夜晚按系统合计（只含跑完的场景；中止的运行不能判题）
    meta["night_failed_by_system"] = {s: sum(ps["night_failed_by_system"].get(s, 0) for ps in meta["per_scene"].values())
                                      for s in systems}
    meta["extraction_cache"] = {"hits": prov.hits, "misses": prov.misses}
    # D-021：抽取退回规则的上报合计（只含跑完的场景）；计分照旧按系统实际输出
    fbt = fallbacks.Tally()
    for ps in meta["per_scene"].values():
        fbt.merge(ps.get("extraction_fallback") or {})
    meta["extraction_fallback"] = fbt.to_dict()
    meta["cost_cny"] = calllog.total_cost("gateway", run_id) if inner.name == "gateway" else 0.0
    if inner.name == "mock":
        rows = [r for r in calllog.read_all("mock") if r.get("run_id") == run_id]
        meta["mock_token_estimate"] = _token_estimate(rows)
        meta["mock_token_estimate"]["per_scene_cny"] = _per_scene_estimate(mock_log, offsets, run_id)
    (out / "run_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return meta


def _token_estimate(rows: list[dict]) -> dict:
    """mock 调用的近似 token 数（字符 × 0.7）按角色合计，并按 config/pricing.json 估算若走 gateway 的花费上限。"""
    from ..providers.pricing import token_cost
    agg: dict[str, dict] = defaultdict(lambda: {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cny": 0.0})
    for r in rows:
        a = agg[r["role"]]
        a["calls"] += 1
        a["prompt_tokens"] += r.get("prompt_tokens") or 0
        a["completion_tokens"] += r.get("completion_tokens") or 0
        try:
            a["cny"] += token_cost(r["model"], r.get("prompt_tokens") or 0, r.get("completion_tokens") or 0)
        except Exception:
            pass
    for a in agg.values():
        a["cny"] = round(a["cny"], 3)
    return {"note": "按 mock 输入输出字符数 × 0.7 估算 token，仅作预算参考", "by_role": dict(agg),
            "total_cny": round(sum(a["cny"] for a in agg.values()), 3)}


def _per_scene_estimate(log: Path, offsets: list[tuple[str, int]], run_id: str) -> dict[str, float]:
    """按场景开始时记下的日志字节位置切开本次运行的 mock 调用，逐场景估算花费（运行手册分批用）。"""
    data = log.read_bytes() if log.exists() else b""
    out = {}
    for i, (sid, off) in enumerate(offsets):
        end = offsets[i + 1][1] if i + 1 < len(offsets) else len(data)
        rows = [json.loads(l) for l in data[off:end].decode("utf-8").splitlines() if l.strip()]
        out[sid] = _token_estimate([r for r in rows if r.get("run_id") == run_id])["total_cny"]
    return out


def plan_batches(mock_run: str, ratio: float, cap: float) -> dict:
    """由 mock 干跑的逐场景估算 × 校准系数，把场景装进每批预计 ≤ cap 元的批次（先大后小，首个放得下的批次）。

    只做预算规划：不调用平台、不读判题答案；正式分批仍由思考对话逐批授权。
    """
    meta = json.loads((Path(mock_run) / "run_meta.json").read_text(encoding="utf-8"))
    if meta.get("provider") != "mock":
        raise SystemExit("plan 只接受 mock 干跑的运行目录")
    per = (meta.get("mock_token_estimate") or {}).get("per_scene_cny")
    if not per:
        raise SystemExit("运行目录里没有逐场景估算（per_scene_cny），请用当前代码重跑 mock 干跑")
    est = {sid: round(v * ratio, 3) for sid, v in per.items()}
    batches: list[dict] = []
    too_big = []
    for sid in sorted(est, key=lambda k: (-est[k], k)):
        if est[sid] > cap:
            too_big.append(sid)
            batches.append({"only": [sid], "est_cny": est[sid], "over_cap": True})
            continue
        for b in batches:
            if not b.get("over_cap") and b["est_cny"] + est[sid] <= cap:
                b["only"].append(sid)
                b["est_cny"] = round(b["est_cny"] + est[sid], 3)
                break
        else:
            batches.append({"only": [sid], "est_cny": est[sid]})
    for b in batches:
        b["only"].sort()
    return {"mock_run": str(mock_run), "policy": meta.get("policy"), "systems": meta.get("systems"),
            "ratio": ratio, "cap_cny": cap, "per_scene_est_cny": est, "batches": batches,
            "total_est_cny": round(sum(est.values()), 3), "over_cap_scenes": too_big}


def calib_ratio(gw_run: str, mock_run: str) -> float:
    """同一场景、同一 policy 与系统：平台实测花费 ÷ mock 估算 = 校准系数。"""
    g = json.loads((Path(gw_run) / "run_meta.json").read_text(encoding="utf-8"))
    m = json.loads((Path(mock_run) / "run_meta.json").read_text(encoding="utf-8"))
    if g.get("provider") != "gateway" or m.get("provider") != "mock":
        raise SystemExit("校准需要一个 gateway 运行和一个 mock 运行")
    if g.get("status") != "ok":
        raise SystemExit(f"gateway 校准运行未完成：{g.get('status')}")
    if sorted(g["scenes"]) != sorted(m["scenes"]) or g["policy"] != m["policy"] or g["systems"] != m["systems"]:
        raise SystemExit("两次运行的场景、policy 或系统不一致，不能校准")
    base = (m.get("mock_token_estimate") or {}).get("total_cny") or 0
    if base <= 0:
        raise SystemExit("mock 运行没有花费估算")
    return round(float(g["cost_cny"]) / base, 3)


# ====================================================================== 判题器

class Matcher:
    """一条假设 × 一个根因的判定；type=other 的未决项交判题模型或记「待判」。"""

    def __init__(self, fac: Factory, llm_judge: str = "off", run_id: str | None = None):
        self.fac = fac
        self.llm_judge = llm_judge
        self.cache: dict[tuple, str] = {}
        self.provider = None
        self.calls: list[str] = []
        if llm_judge == "gateway":
            from ..providers.base import get_provider
            self.provider = get_provider("gateway", run_id=run_id or "e2-judge", allow_fallback=False)

    def match(self, hyp: dict, rc, lots: list[str]) -> str:
        ans = rc.answer.model_dump()
        r = structured_match(hyp, ans, self.fac, lots)
        if r != "needs_llm":
            return r
        key = (rc.rc_id, hyp.get("cause_type"), norm_key(hyp.get("cause_key", "")),
               hashlib.sha256((hyp.get("statement") or "").encode()).hexdigest()[:12])
        if key in self.cache:
            return self.cache[key]
        if self.provider is None:
            out = "pending"
        else:
            msgs = [{"role": "system", "content": "你是评测判题员。判断「假设」说的是不是「标准答案」里的同一个原因"
                                                  "（不要求措辞一致，只看是否指向同一个可核查的原因）。只输出 JSON："
                                                  "{\"same\": true|false, \"reason\": \"一句话\"}"},
                    {"role": "user", "content": f"标准答案：{rc.answer.judge_hint or rc.answer.key}\n"
                                                f"假设：类型 {hyp.get('cause_type')}；关键取值 {hyp.get('cause_key')}；"
                                                f"说明 {hyp.get('statement', '')}"}]
            res = self.provider.chat_json("judge", msgs, purpose="e2.judge.other", max_tokens=MAX_TOKENS["judge"],
                                          mock_fn=lambda: {"same": False, "reason": "mock"})
            self.calls.append(res.request_id)
            out = "hit" if (res.ok and isinstance(res.data, dict) and res.data.get("same") is True) else (
                "miss" if res.ok else "pending")
        self.cache[key] = out
        return out


def _dedup_key(h: dict, fac: Factory, lots: list[str]) -> tuple:
    t, k = h["cause_type"], h["cause_key"]
    if t in ("shift", "operator", "maintenance_induced", "material_lot", "utility", "environment", "changeover",
             "maintenance_interval", "process_change"):
        found = resolve_key(t, k, fac, lots)
        if len(found) == 1:
            k = next(iter(found))
    return (t, norm_key(k), tuple(sorted(fac.expand_scope(h["scope"]["equipment"]))))


def _median_days(vals: list[float]) -> float | None:
    if not vals:
        return None
    m = statistics.median(vals)
    return None if m == float("inf") else m


def _cmp(v, op, th) -> bool:
    if v is None:
        return False
    return v >= th if op == ">=" else v <= th


def _citation_lookup(db_file: Path) -> tuple[dict, dict]:
    """经产品入口读出全部异常单与事件的可见时间（在临时副本上，不动运行产物）。"""
    from fastapi.testclient import TestClient

    from ..web.app import create_app
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "t.db"
        shutil.copy(db_file, tmp)
        for ext in ("-wal", "-shm"):
            if Path(str(db_file) + ext).exists():
                shutil.copy(str(db_file) + ext, str(tmp) + ext)
        c = TestClient(create_app(str(tmp), provider=None))
        tix = {t["id"]: t["reported_at"] for t in c.get("/api/tickets", params={"limit": 1000000}).json()}
        evs = {e["id"]: e["ts"] for e in c.get("/api/events").json()}
        c.app.state.db.close()
    return tix, evs


def judge(scenes_path: str, run_dir: str, llm_judge: str = "off", exclude_units: list[str] | None = None) -> dict:
    fac = load_factory()
    # 可给多个运行目录（逗号分隔），用于按场景分批运行后合并判题；各批的 provider、policy、系统、代码快照须一致
    rds = [Path(x) for x in str(run_dir).split(",") if x.strip()]
    metas = [json.loads((r / "run_meta.json").read_text(encoding="utf-8")) for r in rds]
    meta = dict(metas[0])
    meta["scenes"] = {}
    scene_dir: dict[str, Path] = {}
    for r, m in zip(rds, metas):
        for k in ("provider", "policy", "systems", "code_sha256", "contract", "strength", "simulator_sha256"):
            if m.get(k) != metas[0].get(k):
                raise SystemExit(f"分批运行不一致：{r} 的 {k} = {m.get(k)}，第一批为 {metas[0].get(k)}")
        if m.get("status", "ok") != "ok":
            raise SystemExit(f"{r} 运行未完成：{m.get('status')}")
        for sid, info in m["scenes"].items():
            if sid in meta["scenes"]:
                raise SystemExit(f"场景 {sid} 在多个批次里出现")
            meta["scenes"][sid] = info
            scene_dir[sid] = r / sid
    meta["run_id"] = ",".join(m["run_id"] for m in metas)
    scenes, errs = load_scenes(scenes_path)
    if errs:
        raise SystemExit("场景校验不通过：\n" + "\n".join(errs))
    problems = []
    by_id = {sc.scene_id: (sc, f) for sc, f in scenes}
    for sid, info in meta["scenes"].items():
        if sid not in by_id:
            problems.append(f"运行记录里的场景 {sid} 不在 --scenes 里")
        elif sha256_file(by_id[sid][1]) != info["sha256"]:
            problems.append(f"{sid} 场景文件哈希与运行记录不一致")
    if problems:
        raise SystemExit("判题前核对失败：\n" + "\n".join(problems))
    sim_now = simulator_hashes()
    if meta.get("simulator_sha256") and meta["simulator_sha256"] != sim_now:
        raise SystemExit("运行时的模拟器源码哈希与当前代码不一致，窗口内归因条数无法复核：\n"
                         f"运行 {meta['simulator_sha256']}\n当前 {sim_now}")
    systems = meta["systems"]
    policy = meta.get("policy", "observe")
    exclude = {x.strip() for x in (exclude_units or []) if x.strip()}
    matcher = Matcher(fac, llm_judge, run_id=f"judge-{metas[0]['run_id']}")
    units: list[dict] = []
    sysagg = {s: {"raw_cit": 0, "raw_valid": 0, "post_total": 0, "post_valid": 0, "max_per_night": 0,
                  "over_limit_nights": 0, "failed_nights": 0, "failed_list": [], "nights": 0, "multi_raw": 0,
                  "multi_dedup": set(),
                  "blank": [], "rc_nonhit": [], "precision": [], "pending": 0, "drops": defaultdict(int),
                  "fixes": defaultdict(int)}
              for s in systems}
    loop = []
    for sid in meta["scenes"]:
        sc, _f = by_id[sid]
        lots = [m.lot for m in sc.materials]
        sdir = scene_dir[sid]
        tix_ts, ev_ts = _citation_lookup(sdir / "timeline.db")
        attr = attributed_in_window(sc, meta.get("strength") or 1.0)
        scene_units = [{"scene_id": sid, "rc_id": rc.rc_id, "rc": rc, "type": rc.answer.type,
                        "attributed_in_window": attr[rc.rc_id],
                        "signal": sc.signal_strength, "visibility": rc.visibility,
                        "spoken": rc.visibility == "spoken_only" or rc.answer.type == "other",
                        "a0": rc.active_days[0], "w_end": min(rc.active_days[0] + 13, sc.days - 1), "by": {}}
                       for rc in sc.root_causes]
        for s in systems:
            A = sysagg[s]
            recs = []
            p = sdir / s / "nights.jsonl"
            for line in p.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    recs.append(NightRecord.model_validate_json(line).model_dump(mode="json"))
            if (sdir / s / "drops.jsonl").exists():
                for line in (sdir / s / "drops.jsonl").read_text(encoding="utf-8").splitlines():
                    for dr in json.loads(line)["drops"]:
                        (A["fixes"] if dr.get("kept") else A["drops"])[dr.get("reason", "?")] += 1
            seen_rec, seen_blank, seen_high, seen_nonhit = set(), set(), set(), set()
            n_rec_raw = 0
            for u in scene_units:
                # 正式口径（D-011）：只计 recommend_check = true 的假设；*_any 为含「观察」条目的参考口径
                u["by"][s] = {"top1": False, "top3": False, "first": None, "outside": False,
                              "top1_any": False, "top3_any": False, "first_any": None, "outside_any": False}
            for rec in recs:
                A["nights"] += 1
                n = rec["night"]
                until = (dt.date.fromisoformat(rec["date"]) + dt.timedelta(days=1)).isoformat() + "T00:00:00+08:00"
                if rec["status"] == "failed":
                    A["failed_nights"] += 1
                    A["failed_list"].append({"scene_id": sid, "night": n, "error": rec.get("error")})
                hy = rec["hypotheses"]
                A["max_per_night"] = max(A["max_per_night"], len(hy))
                if len(hy) > 3:
                    A["over_limit_nights"] += 1
                A["raw_cit"] += rec["raw_citations"]
                A["raw_valid"] += rec["raw_citations_valid"]
                for h in hy:
                    for rid in h["evidence_events"]:
                        A["post_total"] += 1
                        ts = tix_ts.get(rid) if rid.startswith("T") else ev_ts.get(rid)
                        if ts is not None and ts < until:
                            A["post_valid"] += 1
                    dk = _dedup_key(h, fac, lots)
                    if is_multi_value(h, fac, lots):
                        A["multi_raw"] += 1
                        A["multi_dedup"].add((sid,) + dk)
                    hit_any = False
                    for u in scene_units:
                        r = matcher.match(h, u["rc"], lots)
                        if r == "pending":
                            A["pending"] += 1
                        if r != "hit":
                            continue
                        hit_any = True
                        b = u["by"][s]
                        for sfx, counts in (("_any", True), ("", bool(h["recommend_check"]))):
                            if not counts:
                                continue
                            if u["a0"] <= n <= u["w_end"]:
                                b["top3" + sfx] = True
                                if h["rank"] == 1:
                                    b["top1" + sfx] = True
                                if b["first" + sfx] is None:
                                    b["first" + sfx] = n - u["a0"] + 1
                            else:
                                b["outside" + sfx] = True
                    if h["recommend_check"]:
                        n_rec_raw += 1
                        if not sc.root_causes:
                            seen_blank.add(dk)
                        else:
                            seen_rec.add((dk, hit_any))
                            if not hit_any:
                                seen_nonhit.add(dk)
                    if not sc.root_causes and h["confidence"] == "high":
                        seen_high.add(dk)
            weeks = max(1, len(recs)) / 7.0
            if not sc.root_causes:
                A["blank"].append({"scene_id": sid, "new_per_week": round(len(seen_blank) / weeks, 3),
                                   "dedup": len(seen_blank), "raw": n_rec_raw, "high_conf_dedup": len(seen_high)})
            else:
                keys = {k for k, _ in seen_rec}
                hit_keys = {k for k, hit in seen_rec if hit}
                A["rc_nonhit"].append({"scene_id": sid, "nonhit_per_week": round(len(seen_nonhit) / weeks, 3),
                                       "dedup": len(seen_nonhit)})
                A["precision"].append({"scene_id": sid, "recommend_dedup": len(keys),
                                       "hit_fraction": round(len(hit_keys) / len(keys), 3) if keys else None})
        units += scene_units
        if policy == "auto_check" and "detective" in systems and (sdir / "detective" / "checks.jsonl").exists():
            loop.append(_loop_metrics(sc, sdir, scene_units, matcher, fac))
    report = {"contract": CONTRACT_VERSION, "run_id": meta["run_id"], "provider": meta["provider"],
              "policy": policy, "strength": meta.get("strength"), "llm_judge": llm_judge,
              "note": MOCK_NOTE if meta["provider"] == "mock" else OFFLINE_RUN_NOTE if meta["provider"] == "offline"
              else "provider=gateway",
              "thresholds_apply": policy == "observe" and meta["provider"] == "gateway",
              "simulator_sha256": meta.get("simulator_sha256"), "units": len(units), "systems": {}}
    report["unit_details"] = [
        {"unit": f"{u['scene_id']}/{u['rc_id']}", "type": u["type"], "signal": u["signal"],
         "visibility": u["visibility"], "spoken_or_other": u["spoken"], "window_days": [u["a0"], u["w_end"]],
         "attributed_in_window": u["attributed_in_window"],
         "found": {s: {k: u["by"][s][k] for k in ("top1", "top3", "first", "top3_any")} for s in systems}}
        for u in units]
    for s in systems:
        A = sysagg[s]

        def rate(sel, key):
            us = [u for u in units if sel(u)]
            return (round(sum(1 for u in us if u["by"][s][key]) / len(us), 3) if us else None), len(us)

        sm = lambda u: u["signal"] in ("strong", "medium")
        top1, n_sm = rate(sm, "top1")
        top3, _ = rate(sm, "top3")
        wtop3, n_w = rate(lambda u: u["signal"] == "weak", "top3")
        sp3, n_sp = rate(lambda u: u["spoken"], "top3")
        firsts = [u["by"][s]["first"] if u["by"][s]["first"] is not None else float("inf") for u in units]
        firsts_any = [u["by"][s]["first_any"] if u["by"][s]["first_any"] is not None else float("inf") for u in units]
        blank = A["blank"]
        report["systems"][s] = {
            "e2_1_top1": top1, "e2_1_top3": top3, "e2_1_units": n_sm,
            "weak_top3": wtop3, "weak_units": n_w,
            "e2_2_top3": sp3, "e2_2_units": n_sp,
            "e2_3_new_per_week": round(sum(b["new_per_week"] for b in blank) / len(blank), 3) if blank else None,
            "e2_3_raw": sum(b["raw"] for b in blank), "e2_3_high_conf": sum(b["high_conf_dedup"] for b in blank),
            "e2_3_blank_scenes": blank,
            "rc_scenes_nonhit_recommend": A["rc_nonhit"],
            "recommend_precision": A["precision"],
            "e2_4_max_per_night": A["max_per_night"], "e2_4_over_limit_nights": A["over_limit_nights"],
            "e2_5_raw_validity": round(A["raw_valid"] / A["raw_cit"], 4) if A["raw_cit"] else None,
            "e2_5_raw_citations": A["raw_cit"],
            "e2_5_post_validity": round(A["post_valid"] / A["post_total"], 4) if A["post_total"] else None,
            "e2_6_median_first_day": _median_days(firsts),
            "e2_6_first_days": {f"{u['scene_id']}/{u['rc_id']}": u["by"][s]["first"] for u in units},
            "found_outside_window": sum(1 for u in units if u["by"][s]["outside"] and not u["by"][s]["top3"]),
            "reference_incl_watch": {
                "note": "参考口径：含 recommend_check = false 的「观察」条目；不计阈值",
                "e2_1_top1": rate(sm, "top1_any")[0], "e2_1_top3": rate(sm, "top3_any")[0],
                "weak_top3": rate(lambda u: u["signal"] == "weak", "top3_any")[0],
                "e2_2_top3": rate(lambda u: u["spoken"], "top3_any")[0],
                "median_first_day": _median_days(firsts_any)},
            "multi_value_raw": A["multi_raw"], "multi_value_dedup": len(A["multi_dedup"]),
            "pending_other": A["pending"], "failed_nights": A["failed_nights"], "nights": A["nights"],
            "failed_night_list": A["failed_list"],
            "validator_drops": dict(A["drops"]), "validator_fixes": dict(A["fixes"]),
        }
    if exclude:
        unknown = exclude - {f"{u['scene_id']}/{u['rc_id']}" for u in units}
        if unknown:
            raise SystemExit(f"--exclude-units 里的单位不存在：{sorted(unknown)}")
        keep = [u for u in units if f"{u['scene_id']}/{u['rc_id']}" not in exclude]
        sens = {"excluded": sorted(exclude), "units": len(keep), "systems": {}}
        for s in systems:
            def r2(sel, key, s=s):
                us = [u for u in keep if sel(u)]
                return (round(sum(1 for u in us if u["by"][s][key]) / len(us), 3) if us else None), len(us)
            sm = lambda u: u["signal"] in ("strong", "medium")
            sens["systems"][s] = {"e2_1_top1": r2(sm, "top1")[0], "e2_1_top3": r2(sm, "top3")[0],
                                  "e2_1_units": r2(sm, "top3")[1],
                                  "e2_2_top3": r2(lambda u: u["spoken"], "top3")[0],
                                  "e2_2_units": r2(lambda u: u["spoken"], "top3")[1]}
        report["sensitivity"] = sens
    # E2-6：与 b2 同口径对比
    if "detective" in systems and "b2" in systems:
        d_m = report["systems"]["detective"]["e2_6_median_first_day"]
        b_m = report["systems"]["b2"]["e2_6_median_first_day"]
        report["e2_6_vs_b2"] = {"detective": d_m, "b2": b_m,
                                "earlier_by_ge_1_day": (d_m is not None and (b_m is None or d_m <= b_m - 1))}
    checks = {}
    for name, (s, key, op, th) in THRESHOLDS.items():
        if s not in report["systems"]:
            continue
        v = report["systems"][s][key]
        if not report["thresholds_apply"]:
            checks[name] = {"value": v, "threshold": f"{op} {th}", "result": "不适用（" + (
                "auto_check 运行只报闭环指标" if policy != "observe"
                else "统计模式运行不计阈值（未接平台模型）" if meta["provider"] == "offline"
                else "mock 运行不计阈值") + "）"}
        else:
            checks[name] = {"value": v, "threshold": f"{op} {th}", "result": "通过" if _cmp(v, op, th) else "未达"}
    report["checks"] = checks
    # D-019：失败的夜晚按系统列出（失败的一晚计为该晚未发现），并与运行记录里的合计核对
    rm = None
    if all("night_failed_by_system" in m for m in metas):
        rm = {s: sum(m["night_failed_by_system"].get(s, 0) for m in metas) for s in systems}
    from_nights = {s: sysagg[s]["failed_nights"] for s in systems}
    report["failed_nights_by_system"] = {
        "note": "失败的一晚（平台调用重试后仍失败，如超时）计为该晚未发现；各系统应都是 0",
        "from_nights": from_nights, "from_run_meta": rm,
        "consistent": None if rm is None else rm == from_nights,
        "detail": {s: sysagg[s]["failed_list"] for s in systems},
    }
    # D-021：抽取退回规则的上报，从各场景 timeline.db 数一遍，与各批 run_meta 的合计核对
    fbt = fallbacks.Tally()
    per_scene_fb = {}
    for sid in sorted(scene_dir):
        t1 = fallbacks.tally_timeline_db(scene_dir[sid] / "timeline.db")
        per_scene_fb[sid] = t1.items
        fbt.merge(t1.to_dict())
    fb_rm = (sum(int((m.get("extraction_fallback") or {}).get("fallback_items") or 0) for m in metas)
             if all("extraction_fallback" in m for m in metas) else None)
    report["extraction_fallback"] = {**fbt.to_dict(), "per_scene": per_scene_fb, "from_run_meta": fb_rm,
                                     "consistent": None if fb_rm is None else fb_rm == fbt.items,
                                     "note": "任何一次抽取调用退回规则的上报；计分照旧按系统实际输出"}
    if loop:
        report["auto_check_loop"] = loop
    report["judge_calls"] = matcher.calls
    return report


def _loop_metrics(sc: Scene, sdir: Path, scene_units: list[dict], matcher: "Matcher", fac: Factory) -> dict:
    """auto_check 闭环指标（D-010，只报告）：每个根因单位的首条命中建议之晚、首次证实之日、其间天数、
    首次派出命中核查之前已派出的核查数；全场景的证实、误证实、真因被证伪、待定次数。"""
    checks = [json.loads(x) for x in (sdir / "detective" / "checks.jsonl").read_text(encoding="utf-8").splitlines() if x]
    out = {"scene_id": sc.scene_id, "checks": len(checks),
           "confirmed": sum(1 for c in checks if c["final"] == "confirmed"),
           "false_confirmed": sum(1 for c in checks if c["final"] == "confirmed" and not c["hit_rc"]),
           "refuted_true_cause": sum(1 for c in checks if c["final"] == "refuted" and c["hit_rc"]),
           "inconclusive": sum(1 for c in checks if c["final"] == "inconclusive"),
           "reopened_checks": sum(1 for c in checks if c.get("reopened")),
           "reopened_confirmed_true": sum(1 for c in checks if c.get("reopened") and c["final"] == "confirmed" and c["hit_rc"]),
           "units": []}
    nights = [json.loads(x) for x in (sdir / "detective" / "nights.jsonl").read_text(encoding="utf-8").splitlines() if x]
    lots = [m.lot for m in sc.materials]
    for u in scene_units:
        first_rec = None
        for rec in nights:
            if any(h["recommend_check"] and matcher.match(h, u["rc"], lots) == "hit" for h in rec["hypotheses"]):
                first_rec = rec["night"]
                break
        hit_checks = [c for c in checks if c["hit_rc"] == u["rc_id"]]
        conf = [c for c in hit_checks if c["final"] == "confirmed"]
        first_conf_day = conf[0]["result_day"] if conf else None
        before = sum(1 for c in checks if c["night"] < hit_checks[0]["night"]) if hit_checks else None
        out["units"].append({"rc_id": u["rc_id"], "first_recommend_night": first_rec,
                             "first_dispatch_night": hit_checks[0]["night"] if hit_checks else None,
                             "first_confirmed_day": first_conf_day,
                             "days_recommend_to_confirm": (first_conf_day - first_rec) if (conf and first_rec is not None) else None,
                             "checks_before_first_hit_check": before})
    return out


# ====================================================================== 合成对照记录（判题器自测）

def synth(scenes_path: str, base_run: str, out_dir: str, mode: str) -> None:
    """在一次真实运行的产物（时间线数据库、run_meta）上，生成「全对 / 全错 / 塞多个取值 / 全对但只作观察」的假设记录。"""
    fac = load_factory()
    base = Path(base_run)
    out = Path(out_dir)
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(base, out, ignore=shutil.ignore_patterns("nights.jsonl", "drops.jsonl", "checks.jsonl"))
    meta = json.loads((base / "run_meta.json").read_text(encoding="utf-8"))
    meta["note"] = f"合成对照记录（{mode}），只用于判题器自测"
    meta["policy"] = "observe"
    (out / "run_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    scenes, _ = load_scenes(scenes_path)
    by_id = {sc.scene_id: sc for sc, _ in scenes}
    for sid in meta["scenes"]:
        sc = by_id[sid]
        tix_ts, _ = _citation_lookup(base / sid / "timeline.db")
        tix_sorted = sorted(tix_ts.items(), key=lambda kv: kv[1])
        for s in meta["systems"]:
            lines = []
            for n in range(sc.days):
                date = (sc.start_date + dt.timedelta(days=n)).isoformat()
                until = (sc.start_date + dt.timedelta(days=n + 1)).isoformat() + "T00:00:00+08:00"
                vis = [t for t, ts in tix_sorted if ts < until][:2]
                hyps = []
                if vis:
                    if sc.root_causes:
                        for rc in sc.root_causes:
                            if n < rc.active_days[0] or len(hyps) >= 3:
                                continue
                            hyps.append(_synth_hyp(rc, mode, fac, sc, vis, len(hyps) + 1))
                    elif mode == "wrong":
                        hyps.append({"hyp_id": f"HS{n:03d}", "rank": 1, "cause_type": "shift", "cause_key": "C",
                                     "scope": {"equipment": ["IM-01"], "fault_categories": []},
                                     "statement": "合成误报", "evidence_events": vis, "evidence_stats": [],
                                     "confidence": "high", "recommend_check": True, "check_action": None})
                rec = {"schema_version": "nightrecord/1", "scene_id": sid, "system": s, "night": n, "date": date,
                       "hypotheses": hyps, "raw_citations": sum(len(h["evidence_events"]) for h in hyps),
                       "raw_citations_valid": sum(len(h["evidence_events"]) for h in hyps), "status": "ok",
                       "error": None, "calls": []}
                NightRecord.model_validate(rec)
                lines.append(json.dumps(rec, ensure_ascii=False))
            (out / sid / s).mkdir(parents=True, exist_ok=True)
            (out / sid / s / "nights.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _synth_hyp(rc, mode: str, fac: Factory, sc: Scene, vis: list[str], rank: int) -> dict:
    t, k = rc.answer.type, rc.answer.key
    scope = fac.expand_scope(rc.answer.scope.equipment)
    if mode == "wrong":
        t = "environment" if t != "environment" and "environment" not in rc.answer.accepted_types else "changeover"
        k = "humidity" if t == "environment" else "changeover"
        if t == rc.answer.type:
            k = "temperature" if rc.answer.key == "humidity" else "humidity"
    elif mode == "stuffed" and t != "other":
        vocab = {
            "shift": ["A", "B", "C"], "operator": [o for o in fac.operators if fac.operators[o]["role"] == "operator"],
            "maintenance_induced": [o for o in fac.operators if fac.operators[o]["role"] == "technician"],
            "material_lot": [m.lot for m in sc.materials] + ([k] if k not in [m.lot for m in sc.materials] else []),
            "utility": [a for a in fac.assets], "environment": ["temperature", "humidity"],
            "changeover": ["changeover", "换型"], "maintenance_interval": list(fac.modes),
            "process_change": list(fac.params)}[t]
        others = [v for v in vocab if v != k][:5]
        k = "、".join([k] + others)
    watch = mode == "watch"  # 与 perfect 同样命中，但只作「观察」条目（不建议核查）
    return {"hyp_id": f"HS-{rc.rc_id}-{rank}", "rank": rank, "cause_type": t, "cause_key": k,
            "scope": {"equipment": scope, "fault_categories": []}, "statement": f"合成（{mode}）",
            "evidence_events": vis, "evidence_stats": [], "confidence": "low" if watch else "high",
            "recommend_check": not watch, "check_action": None}


# ====================================================================== 命令行

def _print_report(rep: dict) -> None:
    print(f"E2 判题（contracts/{rep['contract']}）run={rep['run_id']} provider={rep['provider']} policy={rep['policy']}")
    print(f"  {rep['note']}；根因单位 {rep['units']}")
    keys = ["e2_1_top1", "e2_1_top3", "weak_top3", "e2_2_top3", "e2_3_new_per_week", "e2_3_high_conf",
            "e2_4_max_per_night", "e2_5_raw_validity", "e2_5_post_validity", "e2_6_median_first_day",
            "multi_value_raw", "pending_other", "failed_nights"]
    print("  " + "系统".ljust(10) + "".join(k[:18].ljust(19) for k in keys))
    for s, v in rep["systems"].items():
        print("  " + s.ljust(10) + "".join(str(v[k]).ljust(19) for k in keys))
    print("  E2-1/E2-2 只计 recommend_check = true 的假设；含「观察」条目的参考值：")
    for s, v in rep["systems"].items():
        r = v["reference_incl_watch"]
        print(f"    {s.ljust(10)} top1 {r['e2_1_top1']}  top3 {r['e2_1_top3']}  口语 top3 {r['e2_2_top3']}  "
              f"弱 top3 {r['weak_top3']}  首次发现中位天 {r['median_first_day']}")
    print("  每个根因单位的发现窗口内归因条数（模拟器一侧）：" + "，".join(
        f"{u['unit']}={u['attributed_in_window']}" for u in rep.get("unit_details", [])))
    if "sensitivity" in rep:
        print(f"  敏感性（去掉 {len(rep['sensitivity']['excluded'])} 个单位）：{rep['sensitivity']['systems']}")
    fn = rep.get("failed_nights_by_system")
    if fn:
        parts = []
        for s, n in fn["from_nights"].items():
            det = "、".join(f"{x['scene_id']} 第 {x['night']} 晚 {x['error']}" for x in fn["detail"][s][:5])
            more = f" 等 {n} 晚" if n > 5 else ""
            parts.append(f"{s} {n}" + (f"（{det}{more}）" if n else ""))
        agree = {None: "运行记录里没有按系统的合计（旧运行）", True: "与运行记录一致", False: "与运行记录不一致，需核查"}
        print(f"  失败的夜晚（按系统，计为该晚未发现）：{'，'.join(parts)}；{agree[fn['consistent']]}")
    fb = rep.get("extraction_fallback")
    if fb:
        agree = {None: "运行记录里没有这项（旧运行）", True: "与运行记录一致", False: "与运行记录不一致，需核查"}
        print(f"  {fallbacks.summary_line(fb, unit='条上报')}；{agree[fb['consistent']]}")
    for name, c in rep["checks"].items():
        print(f"  {name}: {c['value']} （{c['threshold']}）→ {c['result']}")
    if "e2_6_vs_b2" in rep:
        print(f"  E2-6 对比 b2：{rep['e2_6_vs_b2']}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m onedept.evals.e2")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("run")
    a.add_argument("--scenes", required=True)
    a.add_argument("--provider", default="mock", choices=["mock", "gateway", "offline"])
    a.add_argument("--out", required=True)
    a.add_argument("--systems", default="detective,b1,b2,b3")
    a.add_argument("--policy", default="auto_check", choices=["auto_check", "observe"])
    a.add_argument("--strength", type=float, default=1.0)
    a.add_argument("--no-fallback", action="store_true")
    a.add_argument("--reuse-extraction")
    a.add_argument("--only", help="只跑这些 scene_id（逗号分隔），用于按花费上限分批")
    b = sub.add_parser("judge")
    b.add_argument("--scenes", required=True)
    b.add_argument("--runs", required=True, help="运行目录；分批运行时逗号分隔多个")
    b.add_argument("--out")
    b.add_argument("--llm-judge", default="off", choices=["gateway", "off"])
    b.add_argument("--exclude-units", help="敏感性结果：去掉这些单位（scene_id/rc_id，逗号分隔）后另报发现率")
    pl = sub.add_parser("plan", help="由 mock 干跑的逐场景估算规划分批（只做预算，不调用平台）")
    pl.add_argument("--mock-run", required=True)
    pl.add_argument("--calib", help="gateway 校准运行,同场景的 mock 运行（逗号分隔），据此算校准系数")
    pl.add_argument("--ratio", type=float, help="直接给校准系数；--calib 与 --ratio 都不给时用 1.5（未校准）")
    pl.add_argument("--cap", type=float, default=4.0, help="每批预计花费上限（元），默认 4.0，给单次上限 5 元留余量")
    pl.add_argument("--out")
    s = sub.add_parser("synth")
    s.add_argument("--scenes", required=True)
    s.add_argument("--base-run", required=True)
    s.add_argument("--out", required=True)
    s.add_argument("--mode", required=True, choices=["perfect", "wrong", "stuffed", "watch"])
    args = ap.parse_args(argv)
    if args.cmd == "run":
        meta = run(args.scenes, args.provider, args.out, systems=[x for x in args.systems.split(",") if x],
                   policy=args.policy, strength=args.strength, allow_fallback=not args.no_fallback,
                   reuse_extraction=args.reuse_extraction,
                   only=[x for x in (args.only or "").split(",") if x] or None)
        print(json.dumps({k: meta[k] for k in ("run_id", "provider", "policy", "status", "seconds", "cost_cny",
                                                "extraction_cache")}, ensure_ascii=False))
        return 0 if meta["status"] == "ok" else 1
    if args.cmd == "judge":
        try:
            rep = judge(args.scenes, args.runs, args.llm_judge,
                        exclude_units=[x for x in (args.exclude_units or "").split(",") if x] or None)
        except BudgetExceeded as e:     # 判题模型碰到花费上限或余额不足：不出报告，避免把没判的记成未命中
            print(f"[e2] 判题中止：{abort_reason(e)}；未写报告", file=sys.stderr)
            return 1
        if args.out:
            Path(args.out).write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
        _print_report(rep)
        return 0
    if args.cmd == "plan":
        if args.calib:
            gw, mk = (args.calib.split(",") + [""])[:2]
            ratio, src = calib_ratio(gw, mk), f"校准：{args.calib}"
        elif args.ratio:
            ratio, src = args.ratio, "手工给定"
        else:
            ratio, src = 1.5, "未校准（默认 1.5）"
        pl = plan_batches(args.mock_run, ratio, args.cap)
        pl["ratio_source"] = src
        if args.out:
            Path(args.out).write_text(json.dumps(pl, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"校准系数 {ratio}（{src}）；每批上限 {args.cap} 元；预计合计 {pl['total_est_cny']} 元，共 {len(pl['batches'])} 批")
        for i, b in enumerate(pl["batches"], 1):
            flag = "  ← 单场景超过每批上限，需单独授权或提高单次上限" if b.get("over_cap") else ""
            print(f"  批 {i}: 约 {b['est_cny']} 元  --only {','.join(b['only'])}{flag}")
        return 0
    synth(args.scenes, args.base_run, args.out, args.mode)
    print(f"合成记录（{args.mode}）已写到 {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
