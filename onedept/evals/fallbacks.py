"""D-021：让「抽取退回规则」看得见。

平台调用失败（限流 http_429、超时、输出无效……）时，上报抽取会退回规则，产品照常建单；这是产品在调用失败时的
真实行为，计分照旧按系统实际输出算。但运行记录和判题必须把这类条目数出来，大于 0 时标「受限流 / 调用失败影响」。

一条上报算「退回」：它的任何一次抽取调用（含追问后的重新抽取）退回了规则。mock、统计模式（offline）的
来源是设计如此，不算退回，只在 sources 里列出。
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path

AFFECTED_LABEL = "受限流 / 调用失败影响"
UNRECORDED = "未记录原因（旧运行）"


def reasons_of(extraction: dict | None) -> list[str]:
    """一条上报的退回原因；旧运行没有 fallback_reasons 字段时，按 source = fallback 记「未记录原因」。"""
    ex = extraction or {}
    rs = [str(r) for r in (ex.get("fallback_reasons") or [])]
    if not rs and ex.get("source") == "fallback":
        rs = [UNRECORDED]
    return rs


class Tally:
    def __init__(self) -> None:
        self.sources: Counter = Counter()
        self.items = 0
        self.by_reason: Counter = Counter()
        self.item_ids: list[str] = []

    def add(self, item_id: str, source: str | None, reasons: list[str]) -> None:
        self.sources[source or "unknown"] += 1
        if reasons:
            self.items += 1
            self.item_ids.append(item_id)
            self.by_reason.update(reasons)

    def add_extraction(self, item_id: str, extraction: dict | None) -> None:
        self.add(item_id, (extraction or {}).get("source"), reasons_of(extraction))

    def merge(self, d: dict) -> None:
        self.sources.update(d.get("sources") or {})
        self.items += int(d.get("fallback_items") or 0)
        self.by_reason.update(d.get("fallback_by_reason") or {})
        self.item_ids += list(d.get("fallback_item_ids") or [])

    def to_dict(self) -> dict:
        return {"sources": dict(self.sources), "fallback_items": self.items,
                "fallback_by_reason": dict(self.by_reason), "fallback_item_ids": self.item_ids,
                "affected": self.items > 0}


def summary_line(d: dict, unit: str = "条") -> str:
    n = int(d.get("fallback_items") or 0)
    if not n:
        return f"抽取退回规则：0 {unit}"
    why = "、".join(f"{k} {v}" for k, v in sorted((d.get("fallback_by_reason") or {}).items(), key=lambda x: -x[1]))
    return f"抽取退回规则：{n} {unit}（{why}）——{AFFECTED_LABEL}；计分照旧按系统实际输出"


def tally_timeline_db(db_path: Path) -> Tally:
    """从一个场景的 timeline.db 数异常单的抽取来源（只读打开）。"""
    t = Tally()
    if not db_path.exists():
        return t
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        for tid, raw in con.execute("SELECT id, extraction FROM tickets ORDER BY seq"):
            try:
                ex = json.loads(raw or "{}")
            except ValueError:
                ex = {}
            t.add_extraction(str(tid), ex)
    finally:
        con.close()
    return t
