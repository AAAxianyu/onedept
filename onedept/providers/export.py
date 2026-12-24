"""脱敏调用记录导出（复赛材料模板，D-014 §6）。

    python -m onedept.providers.export --out <目录> [--run-ids a,b] [--input <jsonl>]

- 输入缺省为 gateway 调用日志（`<数据目录>/logs/calls-gateway.jsonl`）；`--input` 可指定另一份日志。
- **整份拒收、不写任何文件**：
  - 有任一行 provider 不是 gateway（mock、offline 等）；
  - 有任一行请求编号以 `mock-` 开头；
  - 有任一字段像 Key（`sk-…`、平台实际发放的 `gk_…`、`Bearer …`）；
  - 状态不在白名单。
- 每行只留白名单字段（`calllog.WHITELIST`）；请求正文、口述原文本来就不进日志，这里再兜一层。
- 输出 `calls.jsonl` 与 `summary.json`：
  - 按角色、按模型分别给次数、token、花费，时延中位与 P90；
  - 失败次数、回退次数、时间范围、运行编号；
  - 导出文件的 SHA-256。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from . import calllog

KEYLIKE = [re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), re.compile(r"gk_[A-Za-z0-9_\-]{16,}"),   # gk_：D-017 §2a
           re.compile(r"(?i)bearer\s+[A-Za-z0-9_\-\.]{20,}")]


class ExportRefused(ValueError):
    pass


def _rows(input_path: Path | None) -> list[dict]:
    p = input_path or calllog.log_path("gateway")
    if not p.exists():
        return []
    out = []
    for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError as e:
                raise ExportRefused(f"第 {i} 行不是 JSON") from e
    return out


def _pct(xs: list[float], q: float):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


def check_rows(rows: list[dict]) -> list[dict]:
    """逐行核对并脱敏；任何一行不合格就整份拒收。"""
    clean = []
    for i, r in enumerate(rows, 1):
        if r.get("provider") != "gateway":
            raise ExportRefused(f"第 {i} 行 provider = {r.get('provider')!r}，不是 gateway（mock / 统计模式的行不能当平台调用记录）")
        if str(r.get("request_id") or "").startswith("mock-"):
            raise ExportRefused(f"第 {i} 行请求编号 {r.get('request_id')!r} 是 mock 编号")
        for k, v in r.items():
            if isinstance(v, str) and any(p.search(v) for p in KEYLIKE):
                raise ExportRefused(f"第 {i} 行字段 {k} 像 Key，拒收")
        try:
            clean.append(calllog.sanitize(r))
        except ValueError as e:
            raise ExportRefused(f"第 {i} 行：{e}") from e
    return clean


def summarize(rows: list[dict]) -> dict:
    def agg(key):
        g = defaultdict(lambda: {"calls": 0, "ok": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_cny": 0.0, "lat": []})
        for r in rows:
            a = g[r.get(key) or "?"]
            a["calls"] += 1
            a["ok"] += r.get("status") == "ok"
            a["prompt_tokens"] += int(r.get("prompt_tokens") or 0)
            a["completion_tokens"] += int(r.get("completion_tokens") or 0)
            a["cost_cny"] += float(r.get("cost_cny") or 0)
            if r.get("status") == "ok" and r.get("latency_ms") is not None:
                a["lat"].append(float(r["latency_ms"]))
        return {k: {"calls": v["calls"], "ok": v["ok"], "prompt_tokens": v["prompt_tokens"],
                    "completion_tokens": v["completion_tokens"], "cost_cny": round(v["cost_cny"], 6),
                    "latency_ms_median": _pct(v["lat"], 0.5), "latency_ms_p90": _pct(v["lat"], 0.9)} for k, v in sorted(g.items())}
    ts = sorted(r["ts"] for r in rows if r.get("ts"))
    return {"rows": len(rows), "run_ids": sorted({r.get("run_id") for r in rows if r.get("run_id")}),
            "time_range": [ts[0], ts[-1]] if ts else None,
            "cost_cny_total": round(sum(float(r.get("cost_cny") or 0) for r in rows), 6),
            "failed": sum(r.get("status") != "ok" for r in rows),
            "fallback_used": sum(bool(r.get("fallback_from")) for r in rows),
            "by_role": agg("role"), "by_model": agg("model"),
            "fields": list(calllog.WHITELIST),
            "note": "只含平台网关调用（provider = gateway）的白名单字段；不含请求正文、口述原文与 Key"}


def export(out_dir: Path, run_ids: list[str] | None = None, input_path: Path | None = None) -> dict:
    rows = _rows(input_path)
    if run_ids:
        rows = [r for r in rows if r.get("run_id") in set(run_ids)]
    clean = check_rows(rows)              # 拒收时这里抛出，下面不写任何文件
    if not clean:
        raise ExportRefused("没有可导出的平台调用记录")
    out_dir.mkdir(parents=True, exist_ok=True)
    body = "\n".join(json.dumps(r, ensure_ascii=False) for r in clean) + "\n"
    (out_dir / "calls.jsonl").write_text(body, encoding="utf-8")
    summ = summarize(clean)
    summ["calls_jsonl_sha256"] = hashlib.sha256(body.encode("utf-8")).hexdigest()
    (out_dir / "summary.json").write_text(json.dumps(summ, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return summ


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="脱敏调用记录导出（只收 gateway 行）")
    ap.add_argument("--out", required=True)
    ap.add_argument("--run-ids", default=None, help="只导出这些 run_id（逗号分隔）")
    ap.add_argument("--input", default=None, help="调用日志文件；缺省为 gateway 调用日志")
    a = ap.parse_args(argv)
    try:
        s = export(Path(a.out), [x for x in (a.run_ids or "").split(",") if x] or None, Path(a.input) if a.input else None)
    except ExportRefused as e:
        print(f"[export] 拒收：{e}", file=sys.stderr)
        return 1
    print(f"[export] {s['rows']} 行，花费合计 {s['cost_cny_total']} 元，失败 {s['failed']}，回退 {s['fallback_used']} → {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
