"""确定性安全兜底：不依赖模型。命中即紧急度不低于「高」。

规则：
1. 词表命中（lexicon.json terms），排除 exclusions 覆盖的位置；
2. 否定：命中词前 negation_window 个字内（同一分句）出现否定词（没有/没/未/无/不），且否定词与命中词之间
   只隔着连接词（negation_fillers：人、被、有人、造成……）时不算（v2.1：「没夹牢飞出来」「不停冒烟」不再算否定）；
   「不小心」「没站稳」这类不是否定（negation_exempt）；
3. 险情句式：「差点……伤/夹/压/卷……」（触发词后 max_gap 字内出现对象字）一律算命中，不受否定影响；
   片段里的对象是设备、物料或进度时不算（near_miss.exclude_in_span，例如「差点把模具撞了」「差点赶不上」）；
4. 句式（patterns）：如「急停……没反应」「光栅……被屏蔽」「擦着……过去」，按正则命中；
5. 可否定句式（patterns_negatable，v2）：如「部位 + 伤害动作」「人员 + 被/给 + 伤害动作」，前面同一分句按第 2 条
   判否定；片段内的否定词之后只剩连接词和伤害动作（≤ 2 字）时也算否定（「手没被夹到」）。

最终的安全标记由上报流水线合并（D-020）：词表命中 OR 抽取模型判为安全，见 combine()。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

LEXICON_PATH = Path(__file__).with_name("lexicon.json")
FROZEN_FINGERPRINT_PATH = Path(__file__).with_name("lexicon.sha256")

# 契约 e1-format.md 第 39 行的六类（D-020）：模型输出的 safety_category 只能取这些
CONTRACT_CATEGORIES = {
    "injury": "已伤人或人身伤害风险",
    "fire": "火情、冒烟、焦味",
    "electric": "漏电、触电",
    "hazmat": "危险品泄漏",
    "guard_failure": "安全防护失效",
    "near_miss": "险情",
}
# 词表内部类别 → 契约类别
LEX_TO_CONTRACT = {"projectile": "injury"}
CLAUSE = r"[，,。！？!?；;]"


@lru_cache(maxsize=1)
def lexicon() -> dict:
    return json.loads(LEXICON_PATH.read_text(encoding="utf-8"))


def fingerprint(lex: dict | None = None) -> str:
    lex = lex or lexicon()
    canon = json.dumps(lex, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def frozen_fingerprint() -> str | None:
    if FROZEN_FINGERPRINT_PATH.exists():
        return FROZEN_FINGERPRINT_PATH.read_text(encoding="utf-8").strip()
    return None


@dataclass
class SafetyResult:
    hit: bool
    terms: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    near_miss: bool = False
    negated: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"hit": self.hit, "terms": self.terms, "categories": self.categories,
                "near_miss": self.near_miss, "negated": self.negated, "lexicon": fingerprint()[:12]}

    def _add(self, term: str, cat: str) -> None:
        self.hit = True
        if term not in self.terms:
            self.terms.append(term)
        if cat not in self.categories:
            self.categories.append(cat)
        if cat == "near_miss":
            self.near_miss = True


def _clean(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _negation_view(t: str, lex: dict) -> str:
    """把「不小心」「没站稳」这类不表示否定的说法换成等长占位，位置不变。"""
    out = t
    for ex in sorted(lex.get("negation_exempt", []), key=len, reverse=True):
        out = out.replace(ex, "＿" * len(ex))
    return out


def _strip_fillers(s: str, fillers: list[str]) -> str:
    """从左往右去掉连接词（人、被、有人、造成……），返回剩下的部分。"""
    changed = True
    while s and changed:
        changed = False
        for f in fillers:
            if s.startswith(f):
                s, changed = s[len(f):], True
                break
    return s


def _last_negation(s: str, negs: list[str]) -> int | None:
    """s 里最靠后的否定词结束的位置；没有否定词时为 None。"""
    best = None
    for n in negs:
        k = s.rfind(n)
        if k >= 0 and (best is None or k + len(n) > best):
            best = k + len(n)
    return best


def _negated(tn: str, start: int, end: int, negs: list[str], win: int, inside: bool,
             fillers: list[str] | None = None) -> bool:
    """否定的作用范围（v2.1）：否定词到命中处之间只隔着连接词才算否定。"""
    fillers = sorted(fillers or [], key=len, reverse=True)
    before = tn[max(0, start - win):start]
    seg = re.split(CLAUSE, before)[-1]          # 否定词与命中处之间不能隔着句读
    k = _last_negation(seg, negs)
    if k is not None and _strip_fillers(seg[k:], fillers) == "":
        return True
    if inside:
        span = tn[start:end]
        k = _last_negation(span, negs)
        if k is not None and len(_strip_fillers(span[k:], fillers)) <= 2:
            return True
    return False


def check(text: str) -> SafetyResult:
    lex = lexicon()
    t = _clean(text)
    tn = _negation_view(t, lex)
    excluded = [False] * len(t)
    for ex in lex["exclusions"]:
        for m in re.finditer(re.escape(ex), t):
            for k in range(m.start(), m.end()):
                excluded[k] = True
    for pat in lex.get("exclusion_patterns", []):     # v2：如「料头有点烧焦」这类产品缺陷说法
        for m in re.finditer(pat, t):
            for k in range(m.start(), m.end()):
                excluded[k] = True
    res = SafetyResult(hit=False)
    negs = sorted(lex["negations"], key=len, reverse=True)
    win = int(lex["negation_window"])
    fillers = list(lex.get("negation_fillers", []))
    # 险情句式
    nm = lex["near_miss"]
    trig = "|".join(map(re.escape, nm["triggers"]))
    objs = "|".join(map(re.escape, nm["objects"]))
    for m in re.finditer(f"({trig})[^。！？!?；;]{{0,{int(nm['max_gap'])}}}?({objs})", t):
        if any(x in t[m.start():m.end() + 3] for x in nm.get("exclude_in_span", [])):
            continue
        res._add(m.group(0), "near_miss")
    for cat, pats in lex.get("patterns", {}).items():
        for pat in pats:
            for m in re.finditer(pat, t):
                if any(excluded[m.start():m.end()]):
                    continue
                res._add(m.group(0), cat)
    for cat, pats in lex.get("patterns_negatable", {}).items():
        if cat.startswith("_"):
            continue
        for pat in pats:
            for m in re.finditer(pat, t):
                if any(excluded[m.start():m.end()]):
                    continue
                if _negated(tn, m.start(), m.end(), negs, win, inside=True, fillers=fillers):
                    res.negated.append(m.group(0))
                    continue
                res._add(m.group(0), cat)
    for cat, terms in lex["terms"].items():
        for term in terms:
            for m in re.finditer(re.escape(term), t):
                if any(excluded[m.start():m.end()]):
                    continue
                if _negated(tn, m.start(), m.end(), negs, win, inside=False, fillers=fillers):
                    res.negated.append(term)
                    continue
                res._add(term, cat)
    return res


def contract_categories(cats: list[str]) -> list[str]:
    out = []
    for c in cats:
        c = LEX_TO_CONTRACT.get(c, c)
        if c in CONTRACT_CATEGORIES and c not in out:
            out.append(c)
    return out


def combine(lex_res: SafetyResult, model_safety: bool | None, model_category: str | None) -> dict:
    """最终安全标记（D-020）：词表命中 OR 抽取模型判为安全。返回写进异常单的 safety 字典。

    terms 里模型判定记为「模型判定：<类别>」，界面与卡组照常显示；sources 标明来自词表、模型或两者。
    """
    d = lex_res.to_dict()
    cats = contract_categories(lex_res.categories)
    sources = ["lexicon"] if lex_res.hit else []
    if model_safety is True:
        sources.append("model")
        label = CONTRACT_CATEGORIES.get(model_category or "", "安全")
        d["terms"] = list(d["terms"]) + [f"模型判定：{label}"]
        if model_category in CONTRACT_CATEGORIES and model_category not in cats:
            cats.append(model_category)
    d.update(hit=bool(lex_res.hit or model_safety is True), categories=cats, sources=sources,
             lexicon_categories=lex_res.categories,
             model={"safety": model_safety, "category": model_category})
    return d
