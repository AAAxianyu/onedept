"""假设输出的代码校验（侦探、B2、B3 共用；B1 本身由代码生成，也走一遍）。

模型提假设，代码校验：
- 引用：每个 T/V 编号必须存在且在当晚截止前可见，S 编号必须是当晚统计候选；先计原始引用数与有效数（E2-5），
  再去掉无效引用；去掉后没有支撑的假设丢弃。
- 关键取值：实体类必须解析成恰好一个规范取值（与判题 contracts/1.1 同一解析器）；解析出多个的丢弃并记「多取值」，
  解析不出的（批次除外）丢弃。
- `cause_key` 只写原因本身的单一取值（D-011）：取值里夹带的设备或产线编号、名称挪进 `scope`，
  挪完剩下的部分再解析；挪不了（挪完为空）就按原样解析，解析出多个取值的照旧丢弃。挪动记在 drops 里（kept = true）。
- 范围：只留工厂里存在的设备；缺省用引用统计或引用异常单的设备。
- 证伪过的（类型 + 关键取值）不再提出，转向下一条。
- 每晚最多 3 条。
丢弃的条目与原因写进 drops，供判题器另报。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..contracts.judge import ENTITY_TYPES, norm_key, resolve_key
from ..factory import Factory
from ..tasks.workflow import MAX_PER_NIGHT
from ..timeline import store
from ..timeline.db import DB

TYPES = ("shift", "operator", "maintenance_induced", "material_lot", "utility", "environment", "changeover",
         "maintenance_interval", "process_change", "other")
CONF_ORDER = {"low": 0, "medium": 1, "high": 2}


@dataclass
class Checked:
    hypotheses: list[dict] = field(default_factory=list)
    drops: list[dict] = field(default_factory=list)
    raw_citations: int = 0
    raw_citations_valid: int = 0


def hyp_key(cause_type: str, cause_key: str) -> tuple[str, str]:
    return (cause_type, norm_key(cause_key))


def conf_cap_from_p(p_adj: float | None) -> str:
    if p_adj is None:
        return "low"
    if p_adj <= 0.001:
        return "high"
    if p_adj <= 0.05:
        return "medium"
    return "low"


_ASCII = re.compile(r"[A-Za-z0-9]")
_TRIM = " \t、，,；;的和与及跟/()（）[]【】-—_:：.。上在"


def _device_vocab(fac: Factory, cause_type: str) -> list[tuple[str, list[str]]]:
    """(写法, 设备列表)，最长写法优先。公用设施（AC-01 等）和公用动力产线在 utility 里就是取值，
    在 other 里可能是原因所在之处（如「1号空压机排水阀」），都不算夹带的受影响设备。"""
    pairs: list[tuple[str, list[str]]] = []
    assets = set(fac.assets) if cause_type in ("utility", "other") else set()
    for e, v in fac.equipment.items():
        if e in assets:
            continue
        for a in {e, *v.get("aliases", [])}:
            pairs.append((a, [e]))
    for ln in fac.data.get("lines", []):
        if set(ln["equipment"]) & assets:
            continue
        pairs.append((ln["code"], list(ln["equipment"])))
        pairs.append((ln["name"], list(ln["equipment"])))
    pairs.sort(key=lambda p: -len(p[0]))
    return pairs


def split_devices(cause_type: str, key: str, fac: Factory) -> tuple[str, list[str]]:
    """把 cause_key 里夹带的设备、产线挪出来：返回（剩下的取值, 挪出的设备）。挪完为空时返回原取值、不挪。"""
    text = key
    low = text.lower()
    taken = [False] * len(text)
    moved: list[str] = []
    for alias, eqs in _device_vocab(fac, cause_type):
        a = alias.lower()
        start = 0
        while True:
            i = low.find(a, start)
            if i < 0:
                break
            j = i + len(a)
            start = i + 1
            if any(taken[i:j]):
                continue
            # 英文数字编号要求前后不是字母数字（L1 不命中 OL12，IM1 不命中 IM10）
            if _ASCII.match(a[0]) and i > 0 and _ASCII.match(low[i - 1]):
                continue
            if _ASCII.match(a[-1]) and j < len(low) and _ASCII.match(low[j]):
                continue
            for k in range(i, j):
                taken[k] = True
            moved += [e for e in eqs if e not in moved]
    if not moved:
        return key, []
    rest = "".join(" " if taken[i] else ch for i, ch in enumerate(text))
    rest = re.sub(r"\s+", " ", rest).strip(_TRIM).strip()
    if not norm_key(rest):
        return key, []
    return rest, moved


def check_proposals(proposals, *, db: DB, until: str, fac: Factory, stats: dict[str, dict] | None,
                    known_lots: list[str], refuted: set[tuple[str, str]], gate_by_stats: bool,
                    max_n: int = MAX_PER_NIGHT) -> Checked:
    """proposals：模型（或代码）给出的假设列表（dict）。stats：sid → 候选（public 格式）。

    gate_by_stats=True（侦探、B3）：recommend_check 只有在引用了校正后 p ≤ 0.05 的统计时才保留；
    置信度不超过引用统计支撑的上限（p ≤ 0.001 才可 high）。B2 不设此门槛（它就是「整段贴给模型」）。
    """
    out = Checked()
    stats = stats or {}
    seen: set[tuple[str, str]] = set()
    if not isinstance(proposals, list):
        out.drops.append({"reason": "bad_format", "detail": type(proposals).__name__})
        return out
    for i, p in enumerate(proposals):
        if not isinstance(p, dict):
            out.drops.append({"index": i, "reason": "bad_format"})
            continue
        ev = [str(x).strip() for x in (p.get("evidence_events") or []) if isinstance(x, (str, int))]
        st = [str(x).strip() for x in (p.get("evidence_stats") or []) if isinstance(x, (str, int))]
        # 原始引用计数（校验前）
        valid_ev, valid_st = [], []
        for rid in ev:
            out.raw_citations += 1
            if re.match(r"^[TV]\d{4,}$", rid) and store.record_exists(db, rid, until):
                out.raw_citations_valid += 1
                if rid not in valid_ev:
                    valid_ev.append(rid)
        for sid in st:
            out.raw_citations += 1
            if sid in stats:
                out.raw_citations_valid += 1
                if sid not in valid_st:
                    valid_st.append(sid)
        ctype = p.get("cause_type")
        ckey = str(p.get("cause_key") or "").strip()[:60]
        base = {"index": i, "cause_type": ctype, "cause_key": ckey}
        if len(out.hypotheses) >= max_n:
            out.drops.append({**base, "reason": "over_limit"})
            continue
        if ctype not in TYPES or not ckey:
            out.drops.append({**base, "reason": "bad_type_or_key"})
            continue
        if not valid_st and len(valid_ev) < 2:
            out.drops.append({**base, "reason": "unsupported", "detail": f"有效统计 {len(valid_st)}、有效记录 {len(valid_ev)}"})
            continue
        # cause_key 里夹带的设备挪进 scope
        ckey2, moved = split_devices(ctype, ckey, fac)
        if moved:
            out.drops.append({**base, "reason": "key_devices_moved_to_scope", "kept": True,
                              "detail": {"key": ckey2, "moved": moved}})
            ckey = ckey2
        # 关键取值：恰好一个规范取值
        if ctype in ENTITY_TYPES:
            found = resolve_key(ctype, ckey, fac, known_lots)
            if len(found) >= 2:
                out.drops.append({**base, "reason": "multi_value", "detail": sorted(found)})
                continue
            if len(found) == 1:
                ckey = next(iter(found))
            elif ctype == "material_lot":
                ckey = re.sub(r"(批次|批料|这批|那批|批|料)$", "", ckey).strip() or ckey
            else:
                out.drops.append({**base, "reason": "unknown_key"})
                continue
        k = hyp_key(ctype, ckey)
        if k in refuted:
            out.drops.append({**base, "reason": "refuted_before"})
            continue
        if k in seen:
            out.drops.append({**base, "reason": "duplicate"})
            continue
        # 范围
        sc = p.get("scope") or {}
        eq_in = sc.get("equipment") if isinstance(sc, dict) else None
        eqs = [e for e in fac.expand_scope([str(x) for x in (eq_in or [])]) if e in fac.equipment]
        eqs += [e for e in moved if e not in eqs]
        if not eqs:
            for sid in valid_st:
                eqs += [e for e in stats[sid].get("scope", []) if e not in eqs]
        if not eqs:
            for rid in valid_ev:
                if rid.startswith("T"):
                    t = store.get_ticket(db, rid)
                    if t and t.get("equipment") and t["equipment"] not in eqs:
                        eqs.append(t["equipment"])
        if not eqs:
            out.drops.append({**base, "reason": "no_scope"})
            continue
        cats_in = sc.get("fault_categories") if isinstance(sc, dict) else None
        cats = [c for c in (cats_in or []) if c in fac.categories]
        conf = p.get("confidence") if p.get("confidence") in CONF_ORDER else "low"
        rec = bool(p.get("recommend_check"))
        if gate_by_stats:
            best = min((stats[s_]["p_adj"] for s_ in valid_st), default=None)
            cap = conf_cap_from_p(best)
            if cap == "high" and valid_st and all(stats[s_].get("dim") == "trend" for s_ in valid_st):
                cap = "medium"  # 只有「近期上升」支撑时，原因是模型的解读，置信度最多中等
            if CONF_ORDER[conf] > CONF_ORDER[cap]:
                conf = cap
            if rec and (best is None or best > 0.05):
                rec = False
        stmt = str(p.get("statement") or "").strip()[:300] or f"{ctype}：{ckey}"
        action = p.get("check_action")
        action = str(action).strip()[:200] if action else None
        seen.add(k)
        out.hypotheses.append({
            "cause_type": ctype, "cause_key": ckey,
            "scope": {"equipment": eqs, "fault_categories": cats},
            "statement": stmt, "evidence_events": valid_ev[:12], "evidence_stats": valid_st[:6],
            "confidence": conf, "recommend_check": rec, "check_action": action,
        })
    return out
