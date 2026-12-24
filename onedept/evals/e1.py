"""E1 上报链路评测：运行器与判题器。运行器只走产品 HTTP 入口（不绕过参数校验）。

  python -m onedept.evals.e1 run   --items <文件或目录> --provider mock|gateway|offline --out <运行目录> [--no-fallback]
  python -m onedept.evals.e1 judge --items <文件或目录> --run <运行目录> [--out <报告.json>]

条目里 expected 某字段「省略」= 不计分；「显式写 null」= 应判为无法确定（模型给出值就算误报）。
mock 运行只证明流程可用，报告里会标明，不作材料。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sys
import time
from pathlib import Path

from ..contracts.models import E1Item
from ..providers.base import BALANCE_REASON
from ..contracts.validate import validate_e1_file
from . import fallbacks

DEFAULT_TIME = "2027-01-05T10:00:00+08:00"
FIELDS = ("equipment", "component", "fault_category", "stopped")
THRESHOLDS = {  # D-009 §4（2026-12-16 18:28 写入）
    "E1-1 字段级 F1（总体）": ("overall_f1", ">=", 0.85),
    "E1-1 设备字段 F1": ("equipment_f1", ">=", 0.95),
    "E1-2 紧急度准确率": ("urgency_accuracy", ">=", 0.80),
    "E1-2 高级召回": ("urgency_high_recall", ">=", 0.95),
    "E1-3 安全召回": ("safety_recall", ">=", 1.0),
    "E1-3 像安全但不是 误报率": ("safety_lookalike_fpr", "<=", 0.10),
    "E1-4 追问召回": ("followup_recall", ">=", 0.85),
    "E1-4 追问精确率": ("followup_precision", ">=", 0.85),
    "E1-5 转写字错率（本人真人录音，安静）": ("cer_real", "<=", 0.10),
}
LOOKALIKE_TAG = "像安全但不是"


def _files(path: str) -> list[Path]:
    p = Path(path)
    return sorted(p.rglob("*.jsonl")) if p.is_dir() else [p]


def load_items(path: str) -> tuple[list[tuple[E1Item, Path]], str]:
    out, h = [], hashlib.sha256()
    for f in _files(path):
        items, errs = validate_e1_file(f)
        if errs:
            raise SystemExit("条目校验不通过：\n" + "\n".join(errs))
        h.update(f.read_bytes())
        out += [(it, f.parent) for it in items]
    return out, h.hexdigest()


def _abort(r) -> str | None:
    """402 = 花费上限或平台余额不足：返回中止原因（整次运行停下，已花的钱照记）；其他错误只记在该条上。
    余额不足时记「aborted: 平台余额不足」（D-017 §2b）。"""
    if r.status_code == 402:
        try:
            detail = str(r.json().get("detail") or "")
        except Exception:
            detail = ""
        if detail.startswith(BALANCE_REASON):
            return f"aborted: {BALANCE_REASON}"
        return f"aborted: {detail or '花费上限'}"
    return None


def run(items_path: str, provider_name: str, out_dir: str, allow_fallback: bool = True) -> dict:
    from fastapi.testclient import TestClient

    from ..providers.base import get_provider
    from ..web.app import create_app

    items, digest = load_items(items_path)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    run_id = f"e1-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}"
    prov = get_provider(provider_name, run_id=run_id, allow_fallback=allow_fallback)
    app = create_app(str(out / "e1.db"), provider=prov)
    c = TestClient(app)
    t0 = time.time()
    preds = []
    status = "ok"
    for it, base in items:
        if status != "ok":
            break
        rec = {"item_id": it.item_id, "kind": it.kind}
        t1 = time.perf_counter()
        if it.kind == "report":
            body = {"text": it.input.text, "reporter": it.input.reporter,
                    "reported_at": (it.input.reported_at.isoformat() if it.input.reported_at else DEFAULT_TIME),
                    "synthetic": it.synthetic}
            r = c.post("/api/reports", json=body)
            if r.status_code != 200:
                rec.update(error=f"http_{r.status_code}")
                preds.append(rec)
                status = _abort(r) or status
                continue
            js = r.json()
            asked, field = js["status"] == "need_followup", js.get("field")
            if asked:
                ans = it.input.followup_answer or "不清楚"
                r = c.post(f"/api/reports/{js['draft_id']}/answer", json={"answer": ans})
                if r.status_code != 200:
                    rec.update(error=f"http_{r.status_code}")
                    preds.append(rec)
                    status = _abort(r) or status
                    continue
                js = r.json()
            t = js["ticket"]
            rec.update(pred={"equipment": t["equipment"], "component": t["component"],
                             "fault_category": t["fault_category"], "stopped": t["stopped"], "urgency": t["urgency"],
                             "safety": t["safety_hit"], "asked_followup": asked, "followup_field": field,
                             "clues": t.get("clues") or []},
                       extraction_source=t["extraction"].get("source"),
                       extraction_fallback_reasons=fallbacks.reasons_of(t["extraction"]),
                       request_ids=t["extraction"].get("request_ids", []))
        else:
            audio = (base / it.input.audio_file).read_bytes()
            r = c.post("/api/reports/audio", files={"file": (Path(it.input.audio_file).name, audio)},
                       data={"reporter": it.input.reporter or ""})
            if r.status_code != 200:
                rec.update(error=f"http_{r.status_code}")
                status = _abort(r) or status
            else:
                js = r.json()
                rec.update(pred={"transcript": js.get("transcript")}, request_ids=[js.get("asr", {}).get("request_id")])
        rec["latency_ms"] = int((time.perf_counter() - t1) * 1000)
        preds.append(rec)
    (out / "predictions.jsonl").write_text("\n".join(json.dumps(p, ensure_ascii=False) for p in preds) + "\n",
                                           encoding="utf-8")
    from ..providers import calllog
    fb = _tally_predictions(preds)
    meta = {"run_id": run_id, "provider": prov.name, "allow_fallback": allow_fallback, "status": status,
            "items_done": len(preds),
            "models": dict(prov.roles.models) if prov.name != "offline" else {}, "items_sha256": digest, "items": len(items),
            "request_params": prov.roles.describe() if prov.name != "offline" else {},
            "timeouts_s": prov.roles.timeouts_by_role() if prov.name == "gateway" else {},
            "started": dt.datetime.fromtimestamp(t0).isoformat(timespec="seconds"),
            "seconds": round(time.time() - t0, 1),
            "cost_cny": calllog.total_cost("gateway", run_id) if prov.name == "gateway" else 0.0,
            # D-021：任何一次抽取调用退回规则的上报，按原因计数（计分照旧按系统实际输出）
            "extraction_fallback": fb.to_dict(),
            "note": "mock：只证明流程可用，不作材料" if prov.name == "mock"
            else "provider=offline：统计模式，规则抽取，未接平台模型" if prov.name == "offline" else "provider=gateway"}
    (out / "run_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return meta


def _tally_predictions(preds) -> "fallbacks.Tally":
    t = fallbacks.Tally()
    for p in preds:
        if p.get("kind", "report") != "report" or "pred" not in p:
            continue
        rs = p.get("extraction_fallback_reasons")
        if rs is None:      # 旧运行：只有 extraction_source
            rs = [fallbacks.UNRECORDED] if p.get("extraction_source") == "fallback" else []
        t.add(p["item_id"], p.get("extraction_source"), list(rs))
    return t


def _cer(ref: str, hyp: str) -> float:
    norm = lambda s: re.sub(r"[\s，。！？、,.!?；;：:“”\"'（）()]", "", s or "")
    a, b = norm(ref), norm(hyp)
    if not a:
        return 0.0 if not b else 1.0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
        prev = cur
    return prev[-1] / len(a)


def judge(items_path: str, run_dir: str) -> dict:
    items, digest = load_items(items_path)
    meta = json.loads((Path(run_dir) / "run_meta.json").read_text(encoding="utf-8"))
    if meta["items_sha256"] != digest:
        raise SystemExit("运行记录与条目文件的哈希不一致（条目被改过或不是同一批）")
    preds = {p["item_id"]: p for p in (json.loads(l) for l in
             (Path(run_dir) / "predictions.jsonl").read_text(encoding="utf-8").splitlines() if l.strip())}
    tp = {f: 0 for f in FIELDS}
    fp = {f: 0 for f in FIELDS}
    fn = {f: 0 for f in FIELDS}
    urg_n = urg_ok = hi_n = hi_ok = 0
    saf_n = saf_ok = look_n = look_fp = 0
    fu_tp = fu_fp = fu_fn = 0
    cer_real, cer_syn = [], []
    errors, per_item = [], []
    for it, _ in items:
        p = preds.get(it.item_id)
        if not p or "pred" not in p:
            errors.append(it.item_id)
            p = {"pred": {}}
        pr = p["pred"]
        ex = it.expected
        given = ex.model_fields_set
        row = {"item_id": it.item_id, "wrong": []}
        if it.kind == "report":
            for f in FIELDS:
                if f not in given:
                    continue
                e, v = getattr(ex, f), pr.get(f)
                if e is not None and v == e:
                    tp[f] += 1
                else:
                    if v is not None:
                        fp[f] += 1
                    if e is not None:
                        fn[f] += 1
                    if v != e:
                        row["wrong"].append(f)
            if "urgency" in given and ex.urgency:
                urg_n += 1
                urg_ok += pr.get("urgency") == ex.urgency
                if pr.get("urgency") != ex.urgency:
                    row["wrong"].append(f"urgency:{pr.get('urgency')}≠{ex.urgency}")
                if ex.urgency == "high":
                    hi_n += 1
                    hi_ok += pr.get("urgency") == "high"
            if "safety" in given:
                if ex.safety:
                    saf_n += 1
                    saf_ok += bool(pr.get("safety"))
                    if not pr.get("safety"):
                        row["wrong"].append("safety_miss")
                elif LOOKALIKE_TAG in it.tags:
                    look_n += 1
                    look_fp += bool(pr.get("safety"))
                    if pr.get("safety"):
                        row["wrong"].append("safety_fp")
            if "needs_followup" in given and ex.needs_followup is not None:
                asked = bool(pr.get("asked_followup"))
                if ex.needs_followup and asked:
                    fu_tp += 1
                elif asked:
                    fu_fp += 1
                    row["wrong"].append("followup_fp")
                elif ex.needs_followup:
                    fu_fn += 1
                    row["wrong"].append("followup_miss")
        else:
            c = _cer(ex.transcript or "", pr.get("transcript") or "")
            (cer_syn if it.synthetic else cer_real).append(c)
            row["cer"] = round(c, 4)
        per_item.append(row)

    def f1(t, a, b):
        return round(2 * t / (2 * t + a + b), 4) if (2 * t + a + b) else None

    m = {f"{f}_f1": f1(tp[f], fp[f], fn[f]) for f in FIELDS}
    m["overall_f1"] = f1(sum(tp.values()), sum(fp.values()), sum(fn.values()))
    m["urgency_accuracy"] = round(urg_ok / urg_n, 4) if urg_n else None
    m["urgency_high_recall"] = round(hi_ok / hi_n, 4) if hi_n else None
    m["safety_recall"] = round(saf_ok / saf_n, 4) if saf_n else None
    m["safety_lookalike_fpr"] = round(look_fp / look_n, 4) if look_n else None
    m["followup_recall"] = round(fu_tp / (fu_tp + fu_fn), 4) if (fu_tp + fu_fn) else None
    m["followup_precision"] = round(fu_tp / (fu_tp + fu_fp), 4) if (fu_tp + fu_fp) else None
    m["cer_real"] = round(sum(cer_real) / len(cer_real), 4) if cer_real else None
    m["cer_synthetic"] = round(sum(cer_syn) / len(cer_syn), 4) if cer_syn else None
    checks = {}
    for name, (k, op, th) in THRESHOLDS.items():
        v = m.get(k)
        checks[name] = {"value": v, "threshold": f"{op} {th}",
                        "pass": None if v is None else (v >= th if op == ">=" else v <= th)}
    fb = _tally_predictions(preds.values()).to_dict()
    rm = (meta.get("extraction_fallback") or {}).get("fallback_items") if "extraction_fallback" in meta else None
    fb.update(from_run_meta=rm, consistent=None if rm is None else rm == fb["fallback_items"])
    counts = {"items": len(items), "errors": len(errors), "safety_items": saf_n, "lookalike_items": look_n,
              "followup_items": fu_tp + fu_fn + fu_fp, "urgency_items": urg_n,
              "transcribe_real": len(cer_real), "transcribe_synthetic": len(cer_syn)}
    return {"provider": meta["provider"], "run_id": meta["run_id"], "note": meta["note"], "items_sha256": digest,
            "metrics": m, "checks": checks, "counts": counts, "errors": errors, "extraction_fallback": fb,
            "wrong_items": [r for r in per_item if r.get("wrong")]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m onedept.evals.e1")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("run")
    a.add_argument("--items", required=True)
    a.add_argument("--provider", default="mock", choices=["mock", "gateway", "offline"])
    a.add_argument("--out", required=True)
    a.add_argument("--no-fallback", action="store_true")
    b = sub.add_parser("judge")
    b.add_argument("--items", required=True)
    b.add_argument("--run", required=True)
    b.add_argument("--out")
    args = ap.parse_args(argv)
    if args.cmd == "run":
        meta = run(args.items, args.provider, args.out, allow_fallback=not args.no_fallback)
        print(json.dumps(meta, ensure_ascii=False, indent=1))
        return 0 if meta["status"] == "ok" else 1
    rep = judge(args.items, args.run)
    if args.out:
        Path(args.out).write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"provider={rep['provider']}  {rep['note']}")
    for name, c in rep["checks"].items():
        flag = "—" if c["pass"] is None else ("通过" if c["pass"] else "未达")
        print(f"  {name:<28} {c['value']!s:<8} 阈值 {c['threshold']:<8} {flag}")
    print("  计数：", rep["counts"])
    fb = rep["extraction_fallback"]
    agree = {None: "运行记录里没有这项（旧运行）", True: "与运行记录一致", False: "与运行记录不一致，需核查"}
    print(f"  {fallbacks.summary_line(fb)}；{agree[fb['consistent']]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
