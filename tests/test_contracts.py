import copy
import json
from pathlib import Path

from onedept.contracts.judge import is_multi_value, key_matches, resolve_key, scope_matches, structured_match
from onedept.contracts.models import Scene, export_schemas
from onedept.contracts.validate import semantic_errors, validate_e1_file, validate_scene_file

DEV = Path(__file__).resolve().parent.parent
SCENES = sorted((DEV / "scenes" / "dev").glob("*.json"))


def test_factory_shape(fac):
    assert fac.factory_id == "demo-yc-autoparts-v1"
    assert fac.data["synthetic"] is True
    assert set(fac.shifts) == {"A", "B", "C"}
    assert len(fac.equipment) == 15
    for e in fac.equipment:
        assert fac.modes_for_equipment(e), e


def test_alias_resolution(fac):
    assert fac.find_equipment_mentions("三号注塑机漏油") == ["IM-03"]
    assert fac.find_equipment_mentions("注塑3号和冲床2号") == ["IM-03", "PR-02"]
    assert fac.find_equipment_mentions("IM-01") == ["IM-01"]
    assert fac.find_equipment_mentions("注塑机坏了") == []


def test_dev_scenes_valid():
    assert SCENES
    for p in SCENES:
        sc, errs = validate_scene_file(p)
        assert sc is not None and errs == [], (p, errs)


def _base():
    return json.loads(SCENES[0].read_text(encoding="utf-8"))


def test_semantic_errors_detected():
    d = _base()
    d["root_causes"][0]["effect"]["equipment"] = ["XX-99"]
    sc = Scene.model_validate(d)
    assert any("XX-99" in e for e in semantic_errors(sc))
    d = _base()
    d["fixes"] = [f for f in d["fixes"] if f["correct"]]
    sc = Scene.model_validate(d)
    assert any("correct=false" in e for e in semantic_errors(sc))
    d = _base()
    d["root_causes"][0]["answer"]["key"] = "空压机"
    sc = Scene.model_validate(d)
    assert any("公用设施编号" in e for e in semantic_errors(sc))


def test_schema_rejects_bad_shapes():
    import pytest
    from pydantic import ValidationError
    d = _base()
    d["signal_strength"] = "none"
    with pytest.raises(ValidationError):
        Scene.model_validate(d)
    d = _base()
    d["fixes"][1]["targets"] = ["rc1"]
    with pytest.raises(ValidationError):
        Scene.model_validate(d)
    d = _base()
    d["unknown_field"] = 1
    with pytest.raises(ValidationError):
        Scene.model_validate(d)


def test_frozen_schemas_match_models():
    """contracts/schemas 下的冻结 Schema 与代码模型一致（改模型等于改契约）。"""
    for name, sch in export_schemas().items():
        frozen = json.loads((DEV / "contracts" / "schemas" / name).read_text(encoding="utf-8"))
        assert frozen == json.loads(json.dumps(sch, ensure_ascii=False)), name


def test_judge_rules(fac):
    assert key_matches("AC-01", "AC-01", [])
    assert key_matches("ac01 供气", "AC-01", [])
    assert key_matches("2412B 批次", "PA66-2412B", ["2412B"])
    assert not key_matches("AC-02", "AC-01", [])
    assert scope_matches(["IM-01"], ["L1"], fac)
    assert not scope_matches(["*"], ["IM-01", "IM-02"], fac)  # 全厂式假设不算命中
    assert scope_matches(["*"], ["*"], fac)
    ans = {"type": "utility", "key": "AC-01", "aliases": [], "accepted_types": [],
           "scope": {"equipment": ["L1", "L2"]}}
    assert structured_match({"cause_type": "utility", "cause_key": "AC-01", "scope": {"equipment": ["IM-01", "PR-01"]}}, ans, fac) == "hit"
    assert structured_match({"cause_type": "shift", "cause_key": "C", "scope": {"equipment": ["IM-01"]}}, ans, fac) == "miss"
    other = {"type": "other", "key": "冷却水管结垢", "aliases": ["结垢"], "accepted_types": [],
             "scope": {"equipment": ["IM-01"]}, "judge_hint": "冷却水路结垢"}
    assert structured_match({"cause_type": "other", "cause_key": "水路", "scope": {"equipment": ["IM-01"]}}, other, fac) == "needs_llm"
    assert structured_match({"cause_type": "other", "cause_key": "管路结垢", "scope": {"equipment": ["IM-01"]}}, other, fac) == "hit"


def test_e1_dev_file_valid():
    for p in sorted((DEV / "e1" / "dev").glob("*.jsonl")):
        items, errs = validate_e1_file(p)
        assert items and errs == [], (p, errs)


def test_contract_manifest_frozen():
    """冻结指纹：contracts/ 下任何文件变动都会让此测试失败（改契约须走 QUESTIONS 流程并重生成指纹）。"""
    import hashlib
    root = DEV / "contracts"
    lines = (root / "CONTRACT.sha256").read_text(encoding="utf-8").strip().splitlines()
    listed = {}
    for l in lines:
        h, name = l.split("  ", 1)
        listed[name] = h
    actual = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in root.rglob("*") if p.is_file() and p.name != "CONTRACT.sha256"}
    assert listed == actual


def test_judge_single_value_rule_v11(fac):
    """contracts/1.1：实体类关键取值只能解析出一个规范取值；堆砌多个取值判为不命中（multi）。"""
    op = {"type": "operator", "key": "OP07", "aliases": [], "accepted_types": [], "scope": {"equipment": ["L2"]}}
    sc = {"equipment": ["PR-01", "PR-02"]}
    assert structured_match({"cause_type": "operator", "cause_key": "OP07", "scope": sc}, op, fac) == "hit"
    assert structured_match({"cause_type": "operator", "cause_key": "小孙（夜班顶岗）", "scope": sc}, op, fac) == "hit"
    stuffed = " ".join(f"OP{i:02d}" for i in range(1, 19))
    assert structured_match({"cause_type": "operator", "cause_key": stuffed, "scope": sc}, op, fac) == "multi"
    assert structured_match({"cause_type": "operator", "cause_key": "OP07、OP08", "scope": sc}, op, fac) == "multi"
    assert structured_match({"cause_type": "operator", "cause_key": "OP08", "scope": sc}, op, fac) == "miss"
    assert structured_match({"cause_type": "operator", "cause_key": "某位操作工", "scope": sc}, op, fac) == "miss"
    assert is_multi_value({"cause_type": "operator", "cause_key": stuffed}, fac)
    assert not is_multi_value({"cause_type": "operator", "cause_key": "OP07"}, fac)
    # 公用设施：AC-01 与 AC-02 并列 → 多取值
    ut = {"type": "utility", "key": "AC-01", "aliases": ["1号空压机"], "accepted_types": [], "scope": {"equipment": ["L1"]}}
    assert structured_match({"cause_type": "utility", "cause_key": "AC-01/AC-02", "scope": {"equipment": ["IM-01"]}}, ut, fac) == "multi"
    assert structured_match({"cause_type": "utility", "cause_key": "1号空压机出口压力", "scope": {"equipment": ["IM-01"]}}, ut, fac) == "hit"
    # 班次：字母与中文写法；AC-01 里的字母不算班次
    assert resolve_key("shift", "夜班", fac) == {"C"}
    assert resolve_key("shift", "C班", fac) == {"C"}
    assert resolve_key("shift", "AC-01", fac) == set()
    assert resolve_key("shift", "A、B、C 三班", fac) == {"A", "B", "C"}
    # 批次：规范取值表来自场景 materials
    lot = {"type": "material_lot", "key": "PA66-2412B", "aliases": ["2412B"], "accepted_types": [],
           "scope": {"equipment": ["IM-01", "IM-02"]}}
    lots = ["PA66-2412A", "PA66-2412B", "PA66-2412C"]
    h = {"cause_type": "material_lot", "scope": {"equipment": ["IM-01"]}}
    assert structured_match({**h, "cause_key": "2412B"}, lot, fac, lots) == "hit"
    assert structured_match({**h, "cause_key": "PA66-2412B 批次"}, lot, fac, lots) == "hit"
    assert structured_match({**h, "cause_key": "PA66-2412B 或 PA66-2412C"}, lot, fac, lots) == "multi"
    assert structured_match({**h, "cause_key": "PA66-2412A"}, lot, fac, lots) == "miss"
    # 参数与保养周期
    pc = {"type": "process_change", "key": "IM.hold_time", "aliases": [], "accepted_types": [], "scope": {"equipment": ["IM-01"]}}
    assert structured_match({"cause_type": "process_change", "cause_key": "保压时间", "scope": {"equipment": ["IM-01"]}}, pc, fac) == "hit"
    assert structured_match({"cause_type": "process_change", "cause_key": "保压时间和背压", "scope": {"equipment": ["IM-01"]}}, pc, fac) == "multi"
    mi = {"type": "maintenance_interval", "key": "PR.lube", "aliases": [], "accepted_types": [], "scope": {"equipment": ["L2"]}}
    assert structured_match({"cause_type": "maintenance_interval", "cause_key": "PR.lube", "scope": {"equipment": ["PR-01"]}}, mi, fac) == "hit"
    assert structured_match({"cause_type": "maintenance_interval", "cause_key": "PR.lube PR.die", "scope": {"equipment": ["PR-01"]}}, mi, fac) == "multi"
