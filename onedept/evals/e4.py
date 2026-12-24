"""E4 成本与时延（D-009 §4）：只用 gateway 调用日志与正式运行产物，不另花钱。

    python -m onedept.evals.e4 --e1-run <E1 运行目录> --e2-runs <E2 运行目录,…> --out <e4.json> [--log <calls-gateway.jsonl>]

阈值（D-009 §4，开发结果出现前写入）：文字路径每单 < 0.05 元；每晚侦探每条产线 ≤ 0.5 元；
文字路径时延中位 ≤ 4 秒、P90 ≤ 8 秒。

- **每单花费**：E1 里每条文字上报（kind = report）记下的请求编号，在调用日志里的 `cost_cny` 之和（含追问）；
  判定按**最贵的一单**，另报平均与 P90（D-015 §2）。
- **文字路径时延**：E1 运行记录的每条端到端时延（经产品 HTTP 入口：安全兜底 → 抽取 → 校验 → 追问判断）。
- **每晚侦探每条产线**：E2 运行里侦探每晚记录的请求编号在日志里的花费之和 ÷ 生产线条数
  （`contracts/factory.json` 里除公用动力外的产线）；判定按**最贵的一晚**，另报平均与 P90（D-015 §2）。
- 运行的 provider 不是 gateway 时拒绝（mock 数字不进材料）。`--dry` 允许 mock 运行，只验流程，输出标「mock：只验流程」。
- 请求编号在日志里找不到时照实计数（`unmatched_request_ids`）；有缺失时相应判定记为「未能判定」，不算通过。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

from ..providers import calllog

THRESHOLDS = {"text_cost_max_cny": 0.05, "detective_per_line_cny": 0.5, "latency_median_ms": 4000, "latency_p90_ms": 8000}
EXCLUDE_LINES = {"UT"}           # 公用动力不算产线
DRY_NOTE = "mock：只验流程，数字不作材料"


def _pct(vals: list[float], q: float):
    if not vals:
        return None
    s = sorted(vals)
    return s[min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))]


def _load_log(path: Path) -> dict[str, float]:
    cost: dict[str, float] = {}
    if not path.exists():
        return cost
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            cost[r["request_id"]] = cost.get(r["request_id"], 0.0) + float(r.get("cost_cny") or 0)
    return cost


def _meta(run: Path, dry: bool) -> dict:
    m = json.loads((run / "run_meta.json").read_text(encoding="utf-8"))
    ok = {"gateway", "mock"} if dry else {"gateway"}
    if m.get("provider") not in ok:
        raise SystemExit(f"{run} 的 provider 是 {m.get('provider')}；E4 只用 gateway 运行（--dry 才接受 mock）")
    return m


def production_lines() -> list[str]:
    from .. import config
    fac = config.load_json(config.CONTRACTS_DIR / "factory.json")
    return [l["code"] for l in fac["lines"] if l["code"] not in EXCLUDE_LINES]


def evaluate(e1_run: str | None, e2_runs: list[str], log: str | None = None, dry: bool = False) -> dict:
    if not e1_run and not e2_runs:
        raise SystemExit("至少给一个 E1 或 E2 运行目录")
    metas = {}
    for r in ([e1_run] if e1_run else []) + e2_runs:
        metas[r] = _meta(Path(r), dry)
    providers = {m["provider"] for m in metas.values()}
    if len(providers) != 1:
        raise SystemExit(f"运行的 provider 不一致：{sorted(providers)}")
    provider = providers.pop()
    log_path = Path(log) if log else calllog.log_path(provider)
    cost = _load_log(log_path)
    rep: dict = {"provider": provider, "log": str(log_path), "runs": {r: m.get("run_id") for r, m in metas.items()},
                 "thresholds": THRESHOLDS, "note": DRY_NOTE if provider == "mock" else "provider=gateway"}

    text = None
    if e1_run:
        per_item, lat, miss_t = [], [], 0
        for line in (Path(e1_run) / "predictions.jsonl").read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("kind") != "report":
                continue
            ids = [i for i in rec.get("request_ids") or [] if i]
            miss_t += sum(1 for i in ids if i not in cost)
            per_item.append(sum(cost.get(i, 0.0) for i in ids))
            if rec.get("latency_ms") is not None:
                lat.append(rec["latency_ms"])
        text = {"items": len(per_item), "cost_mean_cny": round(statistics.mean(per_item), 6) if per_item else None,
                "cost_p90_cny": _pct(per_item, 0.9), "cost_max_cny": max(per_item) if per_item else None,
                "latency_median_ms": statistics.median(lat) if lat else None, "latency_p90_ms": _pct(lat, 0.9),
                "unmatched_request_ids": miss_t}
        rep["text_path"] = text

    det = None
    if e2_runs:
        lines = production_lines()
        nights, miss_n = [], 0
        for r in e2_runs:
            for sid in metas[r].get("scenes", {}):
                f = Path(r) / sid / "detective" / "nights.jsonl"
                if not f.exists():
                    continue
                for line in f.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    rec = json.loads(line)
                    ids = [i for i in rec.get("calls") or [] if i]
                    miss_n += sum(1 for i in ids if i not in cost)
                    nights.append(sum(cost.get(i, 0.0) for i in ids))
        per_line = [v / len(lines) for v in nights]
        det = {"nights": len(nights), "production_lines": lines,
               "per_night_mean_cny": round(statistics.mean(nights), 6) if nights else None,
               "per_night_median_cny": statistics.median(nights) if nights else None,
               "per_night_p90_cny": _pct(nights, 0.9),
               "per_night_max_cny": max(nights) if nights else None,
               "per_line_mean_cny": round(statistics.mean(per_line), 6) if nights else None,
               "per_line_p90_cny": round(_pct(per_line, 0.9), 6) if nights else None,
               "per_line_max_cny": round(max(per_line), 6) if nights else None,
               "unmatched_request_ids": miss_n}
        rep["detective"] = det

    def chk(name, value, op, th, complete=True):
        if value is None or not complete:
            res = None
        else:
            res = value < th if op == "<" else value <= th
        return {"name": name, "value": value, "threshold": f"{op} {th}", "pass": res}

    checks = []
    if text:
        ok = text["unmatched_request_ids"] == 0
        checks += [chk("E4 文字路径每单花费（最贵一单，元）", text["cost_max_cny"], "<", THRESHOLDS["text_cost_max_cny"], ok),
                   chk("E4 文字路径时延中位（毫秒）", text["latency_median_ms"], "<=", THRESHOLDS["latency_median_ms"]),
                   chk("E4 文字路径时延 P90（毫秒）", text["latency_p90_ms"], "<=", THRESHOLDS["latency_p90_ms"])]
    if det:
        checks.append(chk("E4 每晚侦探每条产线花费（最贵一晚，元）", det["per_line_max_cny"], "<=",
                          THRESHOLDS["detective_per_line_cny"], det["unmatched_request_ids"] == 0))
    rep["checks"] = checks
    rep["pass"] = bool(checks) and all(c["pass"] is True for c in checks) and provider == "gateway"
    return rep


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m onedept.evals.e4")
    ap.add_argument("--e1-run")
    ap.add_argument("--e2-runs", help="E2 运行目录，逗号分隔（分批时全部给上）")
    ap.add_argument("--log", help="调用日志，缺省为数据目录下对应 provider 的日志")
    ap.add_argument("--out")
    ap.add_argument("--dry", action="store_true", help="接受 mock 运行，只验流程")
    a = ap.parse_args(argv)
    rep = evaluate(a.e1_run, [x for x in (a.e2_runs or "").split(",") if x], a.log, a.dry)
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"E4 provider={rep['provider']}（{rep['note']}）")
    for c in rep["checks"]:
        res = {True: "通过", False: "未达", None: "未能判定"}[c["pass"]]
        print(f"  {c['name']}: {c['value']}（{c['threshold']}）→ {res}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
