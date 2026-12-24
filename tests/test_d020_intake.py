"""D-020（v1.1 抽取链路）：模型安全判断 + 词表 v2、设备清楚但没说现象时追问现象。

全部离线：ScriptedProvider 按顺序给「模型输出」；mock 的模型输出 = 规则抽取。不调用平台。
"""
import datetime as dt
import json
from pathlib import Path

import pytest

from onedept.intake import pipeline, rules
from onedept.intake.extract import SYSTEM_TMPL, Extraction, validate_and_complete
from onedept.providers.base import CallResult, Provider
from onedept.safety import safety

CST = dt.timezone(dt.timedelta(hours=8))
DAY = dt.datetime(2027, 1, 5, 10, 0, tzinfo=CST)
DEV = Path(__file__).resolve().parents[1]


class ScriptedProvider(Provider):
    """按顺序返回预设的模型输出；None 表示调用失败。记录每次调用看到的用户文本。"""
    name = "mock"

    def __init__(self, outputs):
        super().__init__(run_id="scripted-d020")
        self.outputs = list(outputs)
        self.seen: list[str] = []

    def chat_json(self, role, messages, *, purpose, mock_fn=None, max_tokens=800, temperature=0.0):
        self.seen.append(messages[-1]["content"])
        out = self.outputs.pop(0) if self.outputs else None
        if out is None:
            return CallResult(ok=False, provider="mock", model="m", request_id="x", error_code="timeout")
        return CallResult(ok=True, provider="mock", model="m", request_id="x", data=out)


def model_out(**kw):
    base = {"equipment": None, "component": None, "fault_category": None, "symptom": "", "stopped": None,
            "urgency": "medium", "clues": []}
    base.update(kw)
    return base


# ---------------- 词表 v2

def test_lexicon_v2_fingerprint_frozen():
    lex = safety.lexicon()
    assert lex["version"] == "safety-lexicon/2.1"
    assert safety.fingerprint() == safety.frozen_fingerprint()


@pytest.mark.parametrize("text,hit", [
    # Q-040：否定的作用范围。否定词与命中词之间只隔着连接词才算否定
    ("工件没夹牢飞出来了", True),                      # 「没」管的是「夹牢」
    ("一直不停冒烟", True),                            # 「不」管的是「停」
    ("没关好门，手被夹了", True),
    ("没有人受伤，就是机器停了", False),
    ("没人被电到", False),
    ("未造成人员受伤", False),
    ("没焦味", False),
    ("不呛人", False),
    ("没有着火", False),
    ("手没被夹到，就是吓了一跳", False),               # 片段内否定
])
def test_negation_scope(text, hit):
    assert safety.check(text).hit is hit


def test_prompt_welding_boundary():
    """Q-040：焊接作业本身冒烟属于「像安全但不是」，焊接引燃周围或焊机自己冒烟焦糊仍是安全。"""
    assert "焊点处冒烟" in SYSTEM_TMPL and "焊接把周围东西点着" in SYSTEM_TMPL


@pytest.mark.parametrize("text,hit", [
    ("小赵的手给夹了", True),                          # 部位 + 伤害动作
    ("老周被机械手撞了", True),                        # 人员 + 被 + 伤害动作
    ("手没被夹到，就是吓了一跳", False),               # 片段内否定
    ("小王不小心被夹了一下", True),                    # 「不小心」不是否定
    ("机床门把手麻人", True),
    ("线头露在外面", True),
    ("清洗剂洒了一地", True),
    ("光栅被胶带贴住了", True),
    ("好悬，螺丝擦着耳朵过去", True),
    ("差点把模具撞了", False),                         # 险情对象是设备
    ("差点就把夹具装反了", False),                     # 对象词后面紧跟「具」
    ("差点赶不上这批货", False),
    ("车间停电了一下", False),                         # 停电 ≠ 电到
    ("料头有点烧焦，调了温度", False),                 # 产品缺陷说法
    ("焊接火花溅到地上，跟平时一样", False),
    ("压力表指针打到头了", False),
    ("一号冲床脚踏坏了，不踩也自己冲", True),          # 「不踩也」不是否定
])
def test_lexicon_v2_cases(text, hit):
    assert safety.check(text).hit is hit


def test_v1_cases_still_hold():
    """v1 的断言（test_safety.py）在 v2 下保持；这里再抽几条否定与排除。"""
    assert safety.check("没有人受伤，就是机器停了").hit is False
    assert safety.check("液压管爆了，油喷出来了").hit is False
    assert safety.check("没事，就是有人受伤了").hit is True


# ---------------- 合并规则

def test_combine_model_only():
    d = safety.combine(safety.check("四号注塑机压力上不去"), True, "fire")
    assert d["hit"] is True and d["sources"] == ["model"]
    assert "fire" in d["categories"] and any(t.startswith("模型判定") for t in d["terms"])


def test_combine_lexicon_only_and_none():
    d = safety.combine(safety.check("有人触电了"), False, None)
    assert d["hit"] is True and d["sources"] == ["lexicon"] and "electric" in d["categories"]
    d = safety.combine(safety.check("压力上不去"), None, None)
    assert d["hit"] is False and d["sources"] == []


def test_combine_maps_projectile_to_injury():
    d = safety.combine(safety.check("模具上的螺丝飞出来了"), None, None)
    assert d["hit"] and d["categories"] == ["injury"] and d["lexicon_categories"] == ["projectile"]


# ---------------- 抽取字段校验

def test_validate_safety_fields(fac):
    ex = validate_and_complete(model_out(equipment="IM-02", safety=True, safety_category="fire", symptom_stated=True),
                               "二号注塑机电机那里有点不对", "OP01", DAY, fac)
    assert ex.safety_model is True and ex.safety_category == "fire" and ex.urgency == "high"
    assert any("模型判安全" in c for c in ex.corrections)
    ex = validate_and_complete(model_out(equipment="IM-02", safety=True, safety_category="explosion"),
                               "二号注塑机", "OP01", DAY, fac)
    assert ex.safety_model is True and ex.safety_category is None
    ex = validate_and_complete(model_out(equipment="IM-02", safety="yes", safety_category="fire", symptom_stated="no"),
                               "二号注塑机", "OP01", DAY, fac)
    assert ex.safety_model is None and ex.safety_category is None and ex.symptom_stated is None
    ex = validate_and_complete(model_out(equipment="IM-02", safety=False, safety_category="fire"),
                               "二号注塑机", "OP01", DAY, fac)
    assert ex.safety_model is False and ex.safety_category is None


def test_extraction_from_old_draft_dict():
    old = {k: None for k in ("equipment", "component", "fault_category", "stopped", "equipment_mention",
                             "provider", "model")}
    old.update(symptom="", urgency="medium", clues=[], source="model", request_ids=[], corrections=[])
    ex = Extraction.from_dict(old)
    assert ex.safety_model is None and ex.symptom_stated is None


def test_prompt_has_contract_boundary_and_no_dev_sentences():
    for kw in ("safety", "safety_category", "symptom_stated", "油管爆了油喷出来但没伤人", "焊接本身的烟",
               "光栅或安全回路正常报警停机", "没人受伤"):
        assert kw in SYSTEM_TMPL
    for name in ("e1/dev/e1-dev-v11.jsonl", "e1/dev/e1-dev.jsonl", "e1/dev-probe/e1-probe-r3.jsonl"):
        for line in (DEV / name).read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            text = json.loads(line)["input"]["text"]
            for i in range(0, max(1, len(text) - 7)):
                assert text[i:i + 8] not in SYSTEM_TMPL, f"提示词含开发条目原句：{text}"


# ---------------- 安全进流水线

def test_model_safety_creates_high_ticket_without_lexicon(db, fac):
    text = "三号注塑机那边有个情况，人站不稳了"
    assert not safety.check(text).hit
    p = ScriptedProvider([model_out(equipment="IM-03", symptom="人站不稳", safety=True, safety_category="injury",
                                    symptom_stated=True, urgency="medium")])
    r = pipeline.submit_report(db, p, text=text, reporter="OP02", reported_at=DAY, fac=fac)
    assert r.status == "created"
    t = r.ticket
    assert t["safety_hit"] is True and t["urgency"] == "high"
    assert any(s.startswith("模型判定") for s in t["safety_terms"])
    assert r.safety["sources"] == ["model"]


def test_lexicon_hit_still_high_when_model_says_not_safe(db, fac):
    p = ScriptedProvider([model_out(equipment="IM-01", symptom="手被夹", safety=False, symptom_stated=True,
                                    urgency="low")])
    r = pipeline.submit_report(db, p, text="一号注塑机小王的手给夹了", reporter="OP01", reported_at=DAY, fac=fac)
    assert r.ticket["safety_hit"] is True and r.ticket["urgency"] == "high"
    assert r.safety["sources"] == ["lexicon"]


def test_safe_and_vague_does_not_ask_symptom(db, fac, mock_provider):
    """安全为真时，危险本身就是现象，不追问现象。"""
    p = ScriptedProvider([model_out(equipment="PR-02", safety=True, safety_category="near_miss", symptom_stated=False)])
    r = pipeline.submit_report(db, p, text="二号冲床你快来", reporter="OP07", reported_at=DAY, fac=fac)
    assert r.status == "created" and r.ticket["safety_hit"] is True


# ---------------- 追问现象

@pytest.mark.parametrize("text", ["3号注塑机麻烦过来一下", "二号冲床你来看看", "焊接机器人2号又出状况了",
                                  "四号注塑又作妖了", "冷水机有点不对劲儿"])
def test_vague_text_asks_symptom_with_mock(db, fac, mock_provider, text):
    r = pipeline.submit_report(db, mock_provider, text=text, reporter="OP01", reported_at=DAY, fac=fac)
    assert r.status == "need_followup" and r.field == "symptom"
    assert "现象" in r.question


def test_symptom_answer_creates_ticket(db, fac, mock_provider):
    r = pipeline.submit_report(db, mock_provider, text="一号加工中心有点问题", reporter="OP10", reported_at=DAY, fac=fac)
    assert r.field == "symptom"
    r2 = pipeline.answer_followup(db, mock_provider, r.draft_id, "主轴有点抖", fac=fac)
    t = r2.ticket
    assert r2.status == "created" and t["equipment"] == "CNC-01"
    assert t["followup_a"] == "主轴有点抖" and "pending_field" not in t["extraction"]
    assert t["component"] == "spindle"


def test_symptom_answer_unknown_marks_pending(db, fac, mock_provider):
    r = pipeline.submit_report(db, mock_provider, text="二号冲床你来看看", reporter="OP07", reported_at=DAY, fac=fac)
    r2 = pipeline.answer_followup(db, mock_provider, r.draft_id, "不清楚", fac=fac)
    assert r2.status == "created" and r2.ticket["extraction"]["pending_field"] == "symptom"


def test_equipment_first_then_no_second_question(db, fac, mock_provider):
    """设备缺失优先问设备；回答后仍没说现象，也不再问（每单最多 1 次），标「待补充」。"""
    r = pipeline.submit_report(db, mock_provider, text="又不行了，快来", reporter=None, reported_at=DAY, fac=fac)
    assert r.status == "need_followup" and r.field == "equipment"
    r2 = pipeline.answer_followup(db, mock_provider, r.draft_id, "二号注塑机", fac=fac)
    assert r2.status == "created" and r2.ticket["equipment"] == "IM-02"
    assert r2.ticket["extraction"]["pending_field"] == "symptom"


def test_rule_evidence_overrides_model_symptom_false(db, fac):
    """文本里有现象说法时，模型判 symptom_stated=false 也不追问（保追问精确率）。"""
    p = ScriptedProvider([model_out(equipment="PR-03", symptom="", symptom_stated=False, stopped=True)])
    r = pipeline.submit_report(db, p, text="3号冲床停了", reporter="OP07", reported_at=DAY, fac=fac)
    assert r.status == "created"


def test_model_symptom_false_asks_when_no_rule_evidence(db, fac):
    """规则既判不了笼统、也找不到现象说法时，按模型的 symptom_stated。"""
    text = "四号注塑机，你上礼拜弄的那个"
    assert not rules.vague_only(text, fac) and not rules.has_symptom_evidence(text, fac)
    p = ScriptedProvider([model_out(equipment="IM-04", symptom_stated=False)])
    r = pipeline.submit_report(db, p, text=text, reporter="OP02", reported_at=DAY, fac=fac)
    assert r.status == "need_followup" and r.field == "symptom"
    p = ScriptedProvider([model_out(equipment="IM-04", symptom_stated=True)])
    r = pipeline.submit_report(db, p, text=text, reporter="OP02", reported_at=DAY, fac=fac)
    assert r.status == "created"


def test_model_failure_falls_back_to_rules(db, fac):
    p = ScriptedProvider([None])
    r = pipeline.submit_report(db, p, text="二号冲床你来看看", reporter="OP07", reported_at=DAY, fac=fac)
    assert r.status == "need_followup" and r.field == "symptom"


def test_reextraction_keeps_prior_model_safety(db, fac):
    """设备追问后重新抽取：第一次模型已判安全，第二次没判，也不撤销。"""
    p = ScriptedProvider([
        model_out(safety=True, safety_category="hazmat", symptom="有味道", symptom_stated=True),
        model_out(equipment="WR-02", safety=False, symptom="有味道", symptom_stated=True),
    ])
    r = pipeline.submit_report(db, p, text="那边有股怪味，好几个人不舒服", reporter=None, reported_at=DAY, fac=fac)
    assert r.status == "need_followup" and r.field == "equipment"
    r2 = pipeline.answer_followup(db, p, r.draft_id, "焊机那边，靠里的那台", fac=fac)
    t = r2.ticket
    assert t["safety_hit"] is True and t["urgency"] == "high"
    assert any("沿用第一次" in c for c in t["extraction"]["corrections"])


# ---------------- E2 模拟上报人的回答能接住

def test_e2_simulator_answer_format_is_caught(fac):
    """E2 回答现象追问用工厂现象短语；拼进原文后不再算笼统，规则能认出现象。"""
    for m in fac.modes.values():
        phrase = m.symptom_phrases[0]
        combined = f"二号冲床你来看看（补充：{phrase}）"
        assert not rules.vague_only(combined, fac), phrase
        assert rules.has_symptom_evidence(combined, fac), phrase


def test_factory_phrases_never_vague(fac):
    for m in fac.modes.values():
        for ph in m.symptom_phrases:
            assert not rules.vague_only(ph, fac) and rules.has_symptom_evidence(ph, fac), ph


# ---------------- 开发集门槛（mock = 规则，不调用平台）

def test_dev_set_thresholds_mock(tmp_path, monkeypatch):
    from onedept.evals import e1
    monkeypatch.setenv("OPC_DATA_DIR", str(tmp_path / "data"))
    out = tmp_path / "run"
    e1.main(["run", "--items", str(DEV / "e1/dev"), "--provider", "mock", "--out", str(out)])
    rep = tmp_path / "judge.json"
    e1.main(["judge", "--items", str(DEV / "e1/dev"), "--run", str(out), "--out", str(rep)])
    r = json.loads(rep.read_text(encoding="utf-8"))
    m, c = r["metrics"], r["counts"]
    assert c["errors"] == 0 and c["safety_items"] >= 30 + 6 and c["lookalike_items"] >= 30
    assert m["safety_recall"] == 1.0
    assert m["safety_lookalike_fpr"] <= 0.10
    assert m["followup_recall"] >= 0.85
    assert m["followup_precision"] >= 0.9
