"""公开判题口径（contracts/1.1）：一条假设是否「命中」一个埋入的根因（D-009 §4、D-010）。

命中 = 类型一致（或在 accepted_types 内）且 关键取值一致 且 影响范围重叠。

关键取值（1.1 起）：
- 实体类根因（shift、operator、maintenance_induced、material_lot、utility、environment、changeover、
  maintenance_interval、process_change）：把假设的 cause_key 按「答案类型的规范取值表 + 工厂别名 + 答案 aliases」
  解析成规范取值集合。恰好解析出 1 个且等于答案 key 才算命中；解析出 0 个不命中；解析出 ≥ 2 个不同取值的
  判为不命中，并计入「多取值假设」。子串匹配只用于在单一取值的前提下容忍写法差异。
- type = other：两边归一后相等，或答案 key / aliases（≥ 2 字符）是假设 cause_key 的子串即命中；否则交判题模型。
影响范围：把 '*'、产线代码展开为设备编号；交集 ≥ 1 台，且交集占假设范围 ≥ 30%（防止「全厂」式假设蒙中）。
答案范围为全厂（'*'）时，假设范围非空即可。
模拟器的核查回报使用同一套结构化规则（type = other 只按 key / aliases）。
"""
from __future__ import annotations

import re

from ..factory import Factory, load_factory, normalize_alias

CONTRACT_VERSION = "1.1"
SCOPE_PRECISION_FLOOR = 0.3
ENTITY_TYPES = ("shift", "operator", "maintenance_induced", "material_lot", "utility", "environment",
                "changeover", "maintenance_interval", "process_change")


def norm_key(s: str) -> str:
    s = normalize_alias(s or "")
    s = re.sub(r"[\.\,，。:：;；/\\()（）\[\]【】'\"“”‘’、]", "", s)
    return s.lower()


def key_matches(hyp_key: str, answer_key: str, aliases: list[str]) -> bool:
    """宽松写法匹配（只用于 type = other）。"""
    h = norm_key(hyp_key)
    if not h:
        return False
    for c in [answer_key, *aliases]:
        n = norm_key(c)
        if not n:
            continue
        if n == h or (len(n) >= 2 and n in h):
            return True
    return False


def _vocab(cause_type: str, fac: Factory, scene_lots: list[str] | None) -> list[tuple[str, str]]:
    """(归一后的写法, 规范取值) 列表；班次字母另行处理。"""
    pairs: list[tuple[str, str]] = []
    if cause_type == "shift":
        for s in fac.data["shifts"]:
            for a in s.get("aliases", []) + [s["name"]]:
                pairs.append((norm_key(a), s["code"]))
    elif cause_type in ("operator", "maintenance_induced"):
        role = "operator" if cause_type == "operator" else "technician"
        for o in fac.data["operators"]:
            if o["role"] != role:
                continue
            pairs.append((norm_key(o["code"]), o["code"]))
            for n in o.get("nicknames", []):
                pairs.append((norm_key(n), o["code"]))
    elif cause_type == "material_lot":
        for lot in scene_lots or []:
            pairs.append((norm_key(lot), lot))
    elif cause_type == "utility":
        for a in fac.data["assets"]:
            pairs.append((norm_key(a["id"]), a["id"]))
            pairs.append((norm_key(a["name"]), a["id"]))
            if a["id"] in fac.equipment:
                for al in fac.equipment[a["id"]]["aliases"]:
                    pairs.append((norm_key(al), a["id"]))
    elif cause_type == "environment":
        for w in ("temperature", "温度", "气温", "室温"):
            pairs.append((norm_key(w), "temperature"))
        for w in ("humidity", "湿度", "潮湿"):
            pairs.append((norm_key(w), "humidity"))
    elif cause_type == "changeover":
        for w in ("changeover", "换模", "换型"):
            pairs.append((norm_key(w), "changeover"))
    elif cause_type == "maintenance_interval":
        for mid in fac.modes:
            pairs.append((norm_key(mid), mid))
    elif cause_type == "process_change":
        for pid, p in fac.params.items():
            pairs.append((norm_key(pid), pid))
            pairs.append((norm_key(p["name"]), pid))
    return [(a, c) for a, c in pairs if a]


_SHIFT_LETTER = re.compile(r"(?<![A-Za-z0-9])([ABCabc])(?![A-Za-z0-9])")


def resolve_key(cause_type: str, key: str, fac: Factory | None = None, scene_lots: list[str] | None = None,
                answer: dict | None = None) -> set[str]:
    """把 cause_key 解析成该类型的规范取值集合（最长写法优先，已匹配的位置不再重复匹配）。

    answer 给出时，其 aliases 也作为指向答案 key 的写法。
    """
    fac = fac or load_factory()
    if cause_type not in ENTITY_TYPES:
        return set()
    pairs = _vocab(cause_type, fac, scene_lots)
    if answer is not None:
        pairs += [(norm_key(a), answer["key"]) for a in answer.get("aliases", []) if norm_key(a)]
        pairs.append((norm_key(answer["key"]), answer["key"]))
    pairs.sort(key=lambda p: -len(p[0]))
    text = norm_key(key)
    taken = [False] * len(text)
    found: set[str] = set()
    for alias, canon in pairs:
        start = 0
        while True:
            i = text.find(alias, start)
            if i < 0:
                break
            j = i + len(alias)
            if not any(taken[i:j]):
                # 编号后紧跟数字的不算（防 OP01 命中 OP011 之类）
                if not (alias[-1].isdigit() and j < len(text) and text[j].isdigit()):
                    found.add(canon)
                    for k in range(i, j):
                        taken[k] = True
            start = i + 1
    if cause_type == "shift":
        for m in _SHIFT_LETTER.finditer(key or ""):
            found.add(m.group(1).upper())
    return found


def is_multi_value(hyp: dict, fac: Factory | None = None, scene_lots: list[str] | None = None) -> bool:
    """按假设自己声明的类型，cause_key 是否解析出 ≥ 2 个不同规范取值（「多取值假设」）。"""
    t = hyp.get("cause_type", "")
    if t not in ENTITY_TYPES:
        return False
    return len(resolve_key(t, hyp.get("cause_key", ""), fac, scene_lots)) >= 2


def scope_matches(hyp_equipment: list[str], answer_equipment: list[str], fac: Factory | None = None) -> bool:
    fac = fac or load_factory()
    H = set(fac.expand_scope(hyp_equipment))
    if not H:
        return False
    if "*" in answer_equipment:
        return True
    T = set(fac.expand_scope(answer_equipment))
    inter = H & T
    return len(inter) >= 1 and len(inter) / len(H) >= SCOPE_PRECISION_FLOOR


def type_matches(hyp_type: str, answer_type: str, accepted: list[str]) -> bool:
    return hyp_type == answer_type or hyp_type in accepted


def structured_match(hyp: dict, answer: dict, fac: Factory | None = None, scene_lots: list[str] | None = None) -> str:
    """返回 'hit' / 'miss' / 'multi'（多取值，不命中） / 'needs_llm'（答案 type=other 且初筛通过）。

    hyp: {cause_type, cause_key, scope: {equipment: [...]}}；answer: Answer 的 dict 形式；
    scene_lots: 场景 materials 里的全部批次号（material_lot 的规范取值表）。
    """
    fac = fac or load_factory()
    if not scope_matches(hyp.get("scope", {}).get("equipment", []), answer["scope"]["equipment"], fac):
        return "miss"
    accepted = answer.get("accepted_types", [])
    if answer["type"] == "other":
        if key_matches(hyp.get("cause_key", ""), answer["key"], answer.get("aliases", [])):
            return "hit"
        return "needs_llm"
    if not type_matches(hyp.get("cause_type", ""), answer["type"], accepted):
        return "miss"
    lots = list(scene_lots or [])
    if answer["type"] == "material_lot" and answer["key"] not in lots:
        lots.append(answer["key"])
    found = resolve_key(answer["type"], hyp.get("cause_key", ""), fac, lots, answer)
    if len(found) >= 2:
        return "multi"
    return "hit" if found == {answer["key"]} else "miss"


def is_hit(result: str) -> bool:
    return result == "hit"
