"""调用日志：只记白名单字段（不存请求正文、口述原文、Key）；mock 与 gateway 分文件。"""
from __future__ import annotations

import datetime as dt
import json
import threading
from collections import deque
from pathlib import Path

from .. import config

WHITELIST = (
    "ts", "provider", "run_id", "role", "purpose", "model", "status", "request_id", "latency_ms",
    "prompt_tokens", "completion_tokens", "cost_cny", "fallback_from", "error_code", "attempt",
)
STATUSES = {"ok", "error", "timeout", "budget_refused", "invalid_output"}
_LOCK = threading.Lock()
_RECENT: deque = deque(maxlen=200)


def log_dir() -> Path:
    d = Path(config.env("OPC_DATA_DIR") or config.DATA_DIR) / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def log_path(provider: str) -> Path:
    if provider not in ("mock", "gateway"):
        raise ValueError(provider)
    return log_dir() / f"calls-{provider}.jsonl"


def sanitize(record: dict) -> dict:
    """丢弃白名单以外的字段；error_code 只允许短代码（防止把响应正文塞进来）。"""
    out = {k: record.get(k) for k in WHITELIST}
    if out["status"] not in STATUSES:
        raise ValueError(f"未知状态 {out['status']}")
    ec = out.get("error_code")
    if ec is not None:
        ec = str(ec)
        if len(ec) > 40 or any(ch.isspace() for ch in ec):
            ec = ec.split()[0][:40] if ec.split() else "error"
        out["error_code"] = ec
    return out


def write(record: dict) -> dict:
    rec = sanitize({"ts": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds"), **record})
    with _LOCK:
        with log_path(rec["provider"]).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        _RECENT.append(rec)
    return rec


def recent(n: int = 50) -> list[dict]:
    with _LOCK:
        return list(_RECENT)[-n:]


def read_all(provider: str) -> list[dict]:
    p = log_path(provider)
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def total_cost(provider: str = "gateway", run_id: str | None = None) -> float:
    return round(sum(float(r.get("cost_cny") or 0) for r in read_all(provider)
                     if run_id is None or r.get("run_id") == run_id), 6)


def export_gateway_calls(out_path: str | Path, run_ids: list[str] | None = None) -> int:
    """导出脱敏调用记录（复赛用）：只收 provider=gateway 的行，遇到 mock 行整份拒绝。
    完整版（含汇总与 Key 形态检查）见 `python -m onedept.providers.export`。"""
    from .export import check_rows
    rows = read_all("gateway")
    if run_ids:
        rows = [r for r in rows if r.get("run_id") in run_ids]
    clean = check_rows(rows)
    Path(out_path).write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in clean) + "\n", encoding="utf-8")
    return len(clean)
