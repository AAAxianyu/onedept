"""演示工厂参考数据（公开接口约定 contracts/factory.json）的加载与查询。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .config import CONTRACTS_DIR, load_json

SHIFT_CODES = ("A", "B", "C")


@dataclass(frozen=True)
class FailureMode:
    mode_id: str
    equipment_type: str
    component: str
    component_name: str
    category: str
    base_rate_per_kh: float
    downtime_median: float
    downtime_p90: float
    symptom_phrases: tuple[str, ...]


class Factory:
    def __init__(self, data: dict):
        self.data = data
        self.factory_id: str = data["factory_id"]
        self.shifts = {s["code"]: s for s in data["shifts"]}
        self.categories = {c["code"]: c for c in data["fault_categories"]}
        self.urgency_levels = [u["code"] for u in data["urgency_levels"]]
        self.equipment = {e["id"]: e for e in data["equipment"]}
        self.types = {t["type"]: t for t in data["equipment_types"]}
        self.lines = {l["code"]: l for l in data["lines"]}
        self.assets = {a["id"]: a for a in data["assets"]}
        self.operators = {o["code"]: o for o in data["operators"]}
        self.modes: dict[str, FailureMode] = {}
        for t in data["equipment_types"]:
            for m in t["failure_modes"]:
                self.modes[m["mode_id"]] = FailureMode(
                    mode_id=m["mode_id"], equipment_type=t["type"], component=m["component"],
                    component_name=m["component_name"], category=m["category"],
                    base_rate_per_kh=float(m["base_rate_per_kh"]),
                    downtime_median=float(m["downtime_min"]["median"]),
                    downtime_p90=float(m["downtime_min"]["p90"]),
                    symptom_phrases=tuple(m["symptom_phrases"]),
                )
        self.params = {p["param_id"]: p for t in data["equipment_types"] for p in t["params"]}
        # 别名索引：按长度倒序，最长匹配优先
        alias_pairs = []
        for e in data["equipment"]:
            for a in e["aliases"] + [e["name"]]:
                alias_pairs.append((normalize_alias(a), e["id"]))
        alias_pairs.sort(key=lambda p: -len(p[0]))
        self._equipment_aliases = alias_pairs
        nick_pairs = []
        for o in data["operators"]:
            for n in o.get("nicknames", []):
                nick_pairs.append((n, o["code"]))
        nick_pairs.sort(key=lambda p: -len(p[0]))
        self._nicknames = nick_pairs

    # ---- 查询 ----
    def modes_for_equipment(self, equipment_id: str) -> list[FailureMode]:
        etype = self.equipment[equipment_id]["type"]
        return [m for m in self.modes.values() if m.equipment_type == etype]

    def mode_for(self, equipment_id: str, component: str) -> FailureMode | None:
        etype = self.equipment[equipment_id]["type"]
        for m in self.modes.values():
            if m.equipment_type == etype and m.component == component:
                return m
        return None

    def components_for(self, equipment_id: str) -> list[str]:
        return [m.component for m in self.modes_for_equipment(equipment_id)]

    def expand_scope(self, items: list[str]) -> list[str]:
        """把 '*'、产线代码、设备编号展开为设备编号列表（保持顺序、去重）。"""
        out: list[str] = []
        for it in items:
            if it == "*":
                cand = list(self.equipment)
            elif it in self.lines:
                cand = list(self.lines[it]["equipment"])
            elif it in self.equipment:
                cand = [it]
            else:
                cand = []
            for c in cand:
                if c not in out:
                    out.append(c)
        return out

    def find_equipment_mentions(self, text: str) -> list[str]:
        """在文本中查找设备别名，返回去重后的设备编号（按出现顺序）。"""
        norm = normalize_alias(text)
        hits: list[tuple[int, str]] = []
        taken = [False] * len(norm)
        for alias, eid in self._equipment_aliases:
            if not alias:
                continue
            start = 0
            while True:
                i = norm.find(alias, start)
                if i < 0:
                    break
                if not any(taken[i:i + len(alias)]):
                    # 防止 "IM-1" 命中 "IM-10" 之类：后一个字符不能是数字
                    j = i + len(alias)
                    if not (j < len(norm) and norm[j].isdigit() and alias[-1].isdigit()):
                        hits.append((i, eid))
                        for k in range(i, j):
                            taken[k] = True
                start = i + 1
        hits.sort()
        out: list[str] = []
        for _, eid in hits:
            if eid not in out:
                out.append(eid)
        return out

    def find_operator_mentions(self, text: str) -> list[str]:
        out: list[str] = []
        for nick, code in self._nicknames:
            if nick in text and code not in out:
                out.append(code)
        for m in re.finditer(r"\b(OP\d{2}|MT\d{2}|EQ\d{2})\b", text.upper()):
            if m.group(1) in self.operators and m.group(1) not in out:
                out.append(m.group(1))
        return out

    def equipment_type_name(self, equipment_id: str) -> str:
        return self.types[self.equipment[equipment_id]["type"]]["name"]


_CN_DIGITS = {"零": "0", "一": "1", "二": "2", "两": "2", "三": "3", "四": "4", "五": "5",
              "六": "6", "七": "7", "八": "8", "九": "9"}


def normalize_alias(s: str) -> str:
    """别名归一：去空白与连字符、大写、中文数字转阿拉伯数字（仅单字数字）。"""
    s = s.upper()
    s = re.sub(r"[\s\-_－—#＃]", "", s)
    s = "".join(_CN_DIGITS.get(ch, ch) for ch in s)
    s = s.replace("十", "10")
    return s


@lru_cache(maxsize=4)
def load_factory(path: str | None = None) -> Factory:
    p = Path(path) if path else CONTRACTS_DIR / "factory.json"
    return Factory(load_json(p))
