"""E3 机制测试的快速版（3 个种子、3 个开发场景）；完整版 20 个种子用命令行：
python -m onedept.evals.e3 run --scenes scenes/dev --out runs/e3-dev-<日期>/e3.json
"""
import shutil
from pathlib import Path

from onedept.evals import e3

SCENES = Path(__file__).resolve().parent.parent / "scenes" / "dev"


def test_e3_quick(tmp_path):
    for n in ("dev-001-night-air.json", "dev-009-dual.json", "dev-015-cooling-trend.json"):
        shutil.copy(SCENES / n, tmp_path / n)
    rep = e3.run(str(tmp_path), e3.SEEDS[:3])
    rows = {(r["scene_id"], r["fix_id"]): r for r in rep["rows"]}
    # 错误整改从不判「下降」（含背景故障率逐日下降的 dev-015）
    assert rep["summary"]["wrong_fix_false_decrease"] == 0
    # 无对照组（储气罐覆盖全部同类设备）：真实减少约 80% 也只判数据不足，前后率比只作描述（D-012）
    r = rows[("dev-001-night-air", "fx-air-tank")]
    assert r["true_reduction_in_scope"] >= 0.5 and r["status_counts"] == {"insufficient_data": 3}
    assert all(x["controlled"] is False and "生效前后率比" in x["reasons"][0] for x in r["results"])
    # 有对照组（同类设备里只有部分受影响）：正确整改能判「下降」
    r = rows[("dev-009-dual", "fx-hold")]
    assert any(x["status"] == "decreased" and x["controlled"] for x in r["results"])
    assert all(r["pass"] for r in rep["rows"]) and rep["pass"]
    assert "合成" in rep["note"]


def test_e3_summary_untestable_not_counted_as_pass():
    rows = [{"scene_id": "a", "fix_id": "f1", "correct": True, "pass": True, "untestable": False, "n": 2,
             "status_counts": {"decreased": 2}},
            {"scene_id": "a", "fix_id": "f2", "correct": True, "pass": True, "untestable": True, "n": 2,
             "status_counts": {"insufficient_data": 2}},
            {"scene_id": "a", "fix_id": "f3", "correct": False, "pass": True, "untestable": False, "n": 2,
             "status_counts": {"no_significant_change": 2}},
            {"scene_id": "b", "skipped": "too short"}]
    rep = e3.summarize(rows)
    assert rep["summary"]["passed"] == 2 and rep["summary"]["untestable_in_window"] == ["a/f2"]
    # D-012：未能检验单列，不计入通过个数，也不让总体判不通过
    assert rep["summary"]["failed"] == [] and rep["pass"] is True
    rows[2]["pass"] = False
    rep = e3.summarize(rows)
    assert rep["pass"] is False and rep["summary"]["failed"] == ["a/f3"]
