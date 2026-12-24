"""D-025：演示页「选整改」两个选项的取法。

规则：「对的」选项取正确整改里，所针对根因（targets → reveal.root_causes[].scope.equipment）与本卡
effect_scope.equipment 有交集的第一条；都没有交集才退回第一条正确整改。「错的」选项是第一条错误整改。
?auto=1&fix=correct|wrong 走同一规则。

- 用 node 把 tm.js 里 fixpick:begin / fixpick:end 之间的 pickFixes() 原样抽出来执行，拿正式卡组
  decks/formal-20261224 的 C1–C4 和几张人造卡测；
- 另写一份 Python 等价实现，结果须与 node 逐卡一致（没有 node 时只跑 Python 这一份）。
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

DEV = Path(__file__).resolve().parent.parent
TM_JS = DEV / "onedept" / "web" / "static" / "tm" / "tm.js"
DECK = DEV / "decks" / "formal-20261224"

EXPECT_FORMAL = {  # D-025 检验方式第 2 条
    "C1": ("fx-a12-first", "fx-a12-valve"),
    "C2": ("fx-a04-warm", "fx-a04-night"),
    "C3": ("fx-a03-spm", "fx-a03-punch"),
    "C4": (None, None),  # 空白卡没有整改
}


def _slim(card: dict) -> dict:
    """只留选择规则会读的字段，传给 node 的数据小一些。"""
    return {
        "card_id": card.get("card_id"),
        "fixes": [{"fix_id": f["fix_id"], "correct": f.get("correct"), "targets": f.get("targets")} for f in card.get("fixes", [])],
        "reveal": {"root_causes": [{"rc_id": r.get("rc_id"), "scope": r.get("scope")}
                                   for r in (card.get("reveal") or {}).get("root_causes", [])]},
        "effect_scope": card.get("effect_scope"),
    }


def _formal_cards() -> dict[str, dict]:
    if not DECK.is_dir():
        pytest.skip("没有正式卡组 decks/formal-20261224")
    return {c: _slim(json.loads((DECK / f"{c}.json").read_text(encoding="utf-8"))) for c in EXPECT_FORMAL}


def _fx(fid, correct, targets):
    return {"fix_id": fid, "correct": correct, "targets": targets}


def _rc(rid, equip):
    return {"rc_id": rid, "scope": {"equipment": equip, "fault_categories": []}}


SYNTH = {
    # 两条正确整改都与范围无交集 → 退回第一条正确整改
    "no_overlap": {"card_id": "X1", "effect_scope": {"equipment": ["CNC-01"]},
                   "reveal": {"root_causes": [_rc("rc1", ["IM-03"]), _rc("rc2", ["PR-01"])]},
                   "fixes": [_fx("w1", False, []), _fx("c1", True, ["rc1"]), _fx("c2", True, ["rc2"])]},
    # 第二条正确整改才有交集 → 取第二条（C1 的情形，顺序打乱）
    "second_hits": {"card_id": "X2", "effect_scope": {"equipment": ["PR-02"]},
                    "reveal": {"root_causes": [_rc("rc1", ["IM-03", "IM-04"]), _rc("rc2", ["PR-01", "PR-02"])]},
                    "fixes": [_fx("c1", True, ["rc1"]), _fx("w1", False, []), _fx("c2", True, ["rc2"]), _fx("w2", False, [])]},
    # 两条都有交集 → 取第一条
    "both_hit": {"card_id": "X3", "effect_scope": {"equipment": ["IM-03", "PR-01"]},
                 "reveal": {"root_causes": [_rc("rc1", ["IM-03"]), _rc("rc2", ["PR-01"])]},
                 "fixes": [_fx("c1", True, ["rc1"]), _fx("c2", True, ["rc2"]), _fx("w1", False, [])]},
    # targets 指向不存在的根因、范围为空 → 退回第一条正确整改
    "dangling_target": {"card_id": "X4", "effect_scope": {"equipment": []},
                        "reveal": {"root_causes": [_rc("rc1", ["IM-03"])]},
                        "fixes": [_fx("c1", True, ["rc9"]), _fx("c2", True, ["rc1"]), _fx("w1", False, [])]},
    # 没有正确整改 → 「对的」为空，页面只给错的那一个
    "no_correct": {"card_id": "X5", "effect_scope": {"equipment": ["IM-03"]},
                   "reveal": {"root_causes": [_rc("rc1", ["IM-03"])]},
                   "fixes": [_fx("w1", False, []), _fx("w2", False, [])]},
}
EXPECT_SYNTH = {
    "no_overlap": ("c1", "w1"),
    "second_hits": ("c2", "w1"),
    "both_hit": ("c1", "w1"),
    "dangling_target": ("c1", "w1"),
    "no_correct": (None, "w1"),
}


def pick_fixes_py(card: dict) -> tuple[str | None, str | None]:
    """与 tm.js 的 pickFixes() 等价的 Python 实现。"""
    fixes = card.get("fixes") or []
    rcs = ((card.get("reveal") or {}).get("root_causes")) or []
    scope = set(((card.get("effect_scope") or {}).get("equipment")) or [])

    def rc_equip(rid):
        rc = next((r for r in rcs if r.get("rc_id") == rid), None)
        return ((rc or {}).get("scope") or {}).get("equipment") or []

    right = [f for f in fixes if f.get("correct")]
    in_scope = next((f for f in right if any(scope & set(rc_equip(t)) for t in (f.get("targets") or []))), None)
    correct = in_scope or (right[0] if right else None)
    wrong = next((f for f in fixes if not f.get("correct")), None)
    return (correct and correct["fix_id"], wrong and wrong["fix_id"])


_NODE_RUNNER = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[process.argv.length - 1], 'utf8');   // node -e 时参数从 argv[1] 起
const m = src.match(/\/\* fixpick:begin \*\/([\s\S]*?)\/\* fixpick:end \*\//);
if (!m) { console.error('no fixpick block'); process.exit(2); }
const ctx = vm.createContext({});            // 空上下文：函数只能用自己的参数，用了页面里的东西就会报错
vm.runInContext(m[1] + '\nthis.pickFixes = pickFixes;', ctx);
const cards = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = {};
for (const [k, c] of Object.entries(cards)) {
  const r = ctx.pickFixes(c);
  out[k] = [r.correct ? r.correct.fix_id : null, r.wrong ? r.wrong.fix_id : null];
}
process.stdout.write(JSON.stringify(out));
"""


def _run_node(cards: dict) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("本机没有 node，只跑 Python 等价实现")
    p = subprocess.run([node, "-e", _NODE_RUNNER, str(TM_JS)], input=json.dumps(cards), capture_output=True,
                       text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return {k: tuple(v) for k, v in json.loads(p.stdout).items()}


def test_python_rule_on_formal_deck():
    cards = _formal_cards()
    assert {k: pick_fixes_py(c) for k, c in cards.items()} == EXPECT_FORMAL


def test_python_rule_on_synthetic_cards():
    assert {k: pick_fixes_py(c) for k, c in SYNTH.items()} == EXPECT_SYNTH


def test_tm_js_pickfixes_on_formal_deck_matches():
    cards = _formal_cards()
    got = _run_node(cards)
    assert got == EXPECT_FORMAL
    assert got == {k: pick_fixes_py(c) for k, c in cards.items()}


def test_tm_js_pickfixes_on_synthetic_cards_matches():
    got = _run_node(SYNTH)
    assert got == EXPECT_SYNTH
    assert got == {k: pick_fixes_py(c) for k, c in SYNTH.items()}


def test_show_fixes_and_auto_use_same_rule():
    """页面上的两个选项和 ?auto=1&fix=… 都只经 pickFixes() 取，不再各自 find 第一条。"""
    src = TM_JS.read_text(encoding="utf-8")
    body = src[src.index("function showFixes()"):src.index("async function chooseFix(")]
    assert "pickFixes(S.card)" in body
    assert "pk.correct" in body and "pk.wrong" in body
    assert not re.search(r"fixes\.(find|filter)\(", body), "showFixes 里不应再另取整改"
