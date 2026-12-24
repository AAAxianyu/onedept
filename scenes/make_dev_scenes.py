"""生成开发场景（合成）。只用于开发自测，不是封存集。"""
import json, sys
from pathlib import Path
OUT = Path(sys.argv[1])
BASE = {"schema_version": "scene/1", "synthetic": True, "factory": "demo-yc-autoparts-v1", "start_date": "2027-01-04"}
def S(**kw):
    d = dict(BASE); d.update(kw); return d
scenes = []

scenes.append(S(scene_id="dev-004-operator-press", title="开发场景（合成）：冲压线某位顶班操作人当班时模具与送料故障多",
  days=42, seed=1004, signal_strength="strong", tags=["开发场景", "结构化可见", "操作人", "轮班"],
  roster={"overrides": [
    {"role": "operator", "code": "OP16", "equipment": ["L2"], "shifts": ["B"], "days": [7, 20]},
    {"role": "operator", "code": "OP16", "equipment": ["L2"], "shifts": ["A"], "days": [21, 34]},
    {"role": "operator", "code": "OP16", "equipment": ["L2"], "shifts": ["C"], "days": [35, 41]}]},
  streams=[{"stream_id": "pr-co", "kind": "changeover", "assets": ["L2"], "label": "换模", "days": [0, 41],
            "rate": {"per_hour": {"A": 0.02, "B": 0.02, "C": 0.01}}, "logged": True}],
  root_causes=[{"rc_id": "rc1", "summary": "顶班操作人送料对位习惯不规范，模具与送料机易卡",
    "answer": {"type": "operator", "key": "OP16", "aliases": ["老沈"], "scope": {"equipment": ["L2"], "fault_categories": ["tooling", "mechanical"]}},
    "active_days": [7, 41], "factor": {"kind": "operator_on_duty", "operator": "OP16"},
    "effect": {"equipment": ["L2"], "modes": ["PR.die", "PR.feeder", "PR.quality"], "multiplier": 5},
    "visibility": "structured", "leak_terms": ["操作不规范", "老沈操作"]}],
  fixes=[{"fix_id": "fx-train", "label": "对顶班操作人做送料对位培训并跟岗一周", "kind": "training", "correct": True, "targets": ["rc1"], "residual": 0.2},
         {"fix_id": "fx-die-polish", "label": "冲压模具全部抛光一遍", "kind": "maintenance", "correct": False}],
  report_style={"distractors": ["今天原材料到得晚", "班长说下午开会", "叉车电瓶没电了"]}))

scenes.append(S(scene_id="dev-005-repair-spoken", title="开发场景（合成）：某位维修人修过的加工中心容易再坏（维修人不记录）",
  days=42, seed=1005, signal_strength="strong", tags=["开发场景", "仅口语", "维修引入"],
  roster={"repairer_logged": False, "overrides": [{"role": "technician", "code": "MT02", "shifts": ["A", "B"], "days": [5, 41]}]},
  root_causes=[{"rc_id": "rc1", "summary": "维修人复装夹具与主轴附件时力矩不到位，修后短期内易复发",
    "answer": {"type": "maintenance_induced", "key": "MT02", "aliases": ["小何", "何师傅"], "scope": {"equipment": ["L3"], "fault_categories": ["mechanical", "hydraulic"]}},
    "active_days": [5, 41], "factor": {"kind": "technician_recent_repair", "technician": "MT02", "within_hours": 96},
    "effect": {"equipment": ["L3"], "modes": ["CNC.spindle", "CNC.fixture", "CNC.coolant"], "multiplier": 8},
    "visibility": "spoken_only",
    "clues": {"prob": 0.5, "phrases": ["何师傅前两天刚弄过这台", "上回小何修完就一直不太对劲", "小何昨天才来拧过"]},
    "leak_terms": ["力矩不到位", "没装好"]}],
  fixes=[{"fix_id": "fx-torque", "label": "维修复装统一用力矩扳手并由第二人复核", "kind": "maintenance", "correct": True, "targets": ["rc1"], "residual": 0.1},
         {"fix_id": "fx-spindle", "label": "更换 3 台加工中心主轴轴承", "kind": "component", "correct": False,
          "side_effect": {"equipment": ["L3"], "modes": ["CNC.spindle"], "factor": 0.9}}],
  report_style={"distractors": ["老许今天休假", "今天来了两个新学徒", "车间广播在放通知"]}))

scenes.append(S(scene_id="dev-006-night-confound", title="开发场景（合成）：注塑线夜班每小时故障高，但夜班只开 2.5 小时（暴露量混杂）",
  days=42, seed=1006, signal_strength="medium", tags=["开发场景", "暴露量混杂", "班次"],
  production={"overrides": [{"equipment": ["L1"], "shifts": ["A"], "days": [0, 41], "hours": 8.0},
                            {"equipment": ["L1"], "shifts": ["C"], "days": [0, 41], "hours": 2.5}]},
  root_causes=[{"rc_id": "rc1", "summary": "夜班开机时模温与料温未到位就投产",
    "answer": {"type": "shift", "key": "C", "aliases": ["夜班"], "scope": {"equipment": ["L1"], "fault_categories": ["thermal", "mechanical", "tooling"]}},
    "active_days": [4, 41], "factor": {"kind": "shift", "shifts": ["C"]},
    "effect": {"equipment": ["L1"], "modes": ["IM.heater", "IM.screw", "IM.hydraulic", "IM.mold"], "multiplier": 8},
    "visibility": "structured", "leak_terms": ["温度没到就开", "没预热"]}],
  fixes=[{"fix_id": "fx-preheat", "label": "夜班开机加 40 分钟预热确认，模温料温到位才投产", "kind": "process", "correct": True, "targets": ["rc1"], "residual": 0.15},
         {"fix_id": "fx-heater", "label": "更换 4 台注塑机加热圈", "kind": "component", "correct": False,
          "side_effect": {"equipment": ["L1"], "modes": ["IM.heater"], "factor": 0.9}}],
  report_style={"distractors": ["今天食堂排队太长了", "夜里有点冷", "早上班车晚了十分钟"]}))

scenes.append(S(scene_id="dev-007-changeover", title="开发场景（合成）：注塑机换模后两小时内模具与产品故障多",
  days=42, seed=1007, signal_strength="strong", tags=["开发场景", "结构化可见", "换模"],
  streams=[{"stream_id": "im-co", "kind": "changeover", "assets": ["L1"], "label": "换模", "days": [0, 41],
            "rate": {"per_hour": {"A": 0.035, "B": 0.03, "C": 0.01}}, "logged": True}],
  root_causes=[{"rc_id": "rc1", "summary": "换模后冷却水路接反或未排气，首件阶段模温不稳",
    "answer": {"type": "changeover", "key": "changeover", "aliases": ["换模后"], "scope": {"equipment": ["L1"], "fault_categories": ["tooling", "quality"]}},
    "active_days": [3, 41], "factor": {"kind": "after_event", "stream": "im-co", "within_minutes": 120, "same_asset": True},
    "effect": {"equipment": ["L1"], "modes": ["IM.mold", "IM.quality"], "trigger_prob": 0.5},
    "visibility": "structured", "clues": {"prob": 0.3, "phrases": ["刚换完模没多久", "首件就不太对"]},
    "leak_terms": ["水路接反", "没排气"]}],
  fixes=[{"fix_id": "fx-co-check", "label": "换模点检表加冷却水路确认和排气步骤", "kind": "process", "correct": True, "targets": ["rc1"], "residual": 0.1},
         {"fix_id": "fx-mold-clean", "label": "所有模具每周清洗一次", "kind": "maintenance", "correct": False}],
  report_style={"distractors": ["隔壁线叉车来回跑", "今天来了参观的客户", "空调有点吵"]}))

scenes.append(S(scene_id="dev-008-pm-overdue", title="开发场景（合成）：冲压机润滑间隔偏长，保养后期润滑与滑块故障多",
  days=42, seed=1008, signal_strength="strong", tags=["开发场景", "结构化可见", "保养周期"],
  streams=[{"stream_id": "pr-lube", "kind": "pm_service", "assets": ["L2"], "label": "润滑保养", "days": [0, 41],
            "interval_days": 10, "component": "lube", "logged": True}],
  root_causes=[{"rc_id": "rc1", "summary": "润滑周期 10 天过长，6 天后油膜不足",
    "answer": {"type": "maintenance_interval", "key": "PR.lube", "aliases": ["润滑周期"], "scope": {"equipment": ["L2"], "fault_categories": ["lubrication", "mechanical"]}},
    "active_days": [0, 41], "factor": {"kind": "service_overdue", "stream": "pr-lube", "days_above": 5},
    "effect": {"equipment": ["L2"], "modes": ["PR.lube", "PR.slide"], "multiplier": 14},
    "visibility": "structured", "leak_terms": ["周期太长", "润滑不够"]}],
  fixes=[{"fix_id": "fx-lube-6d", "label": "冲压机润滑周期改为 6 天", "kind": "maintenance", "correct": True, "targets": ["rc1"], "residual": 0.1},
         {"fix_id": "fx-oil-brand", "label": "换一个牌子的润滑油", "kind": "material", "correct": False}],
  report_style={"distractors": ["今天模具库在盘点", "班长说下午开会", "下雨了路上堵"]}))

scenes.append(S(scene_id="dev-009-dual", title="开发场景（合成）：双根因——2 号注塑机保压时间改动后质量异常；焊接线湿度高时保护气与焊枪故障",
  days=42, seed=1009, signal_strength="medium", tags=["开发场景", "双根因", "结构化可见"],
  streams=[{"stream_id": "im2-hold", "kind": "param_change", "assets": ["IM-02"], "label": "工艺参数调整", "days": [0, 41],
            "schedule": [{"day": 8, "shift": "A", "minute": 90, "attrs": {"from": "6.5s", "to": "4.8s"}}], "component": "IM.hold_time", "logged": True},
           {"stream_id": "im-other", "kind": "param_change", "assets": ["IM-03"], "label": "工艺参数调整", "days": [0, 41],
            "schedule": [{"day": 15, "shift": "B", "minute": 60, "attrs": {"from": "60", "to": "65"}}], "component": "IM.mold_temp", "logged": True}],
  ambient=[{"variable": "humidity", "start": 66, "trend_per_day": 0.4, "shift_offsets": {"A": -2, "B": 0, "C": 8}, "noise": 4, "logged": True},
           {"variable": "temperature", "start": 12, "trend_per_day": 0.05, "shift_offsets": {"A": 3, "B": 2, "C": -3}, "noise": 1.5, "logged": True}],
  root_causes=[
    {"rc_id": "rc1", "summary": "保压时间缩短后缩痕与粘模增多",
     "answer": {"type": "process_change", "key": "IM.hold_time", "aliases": ["保压时间"], "scope": {"equipment": ["IM-02"], "fault_categories": ["quality", "tooling"]}},
     "active_days": [8, 41], "factor": {"kind": "after_event", "stream": "im2-hold", "within_minutes": 129600, "same_asset": True},
     "effect": {"equipment": ["IM-02"], "modes": ["IM.quality", "IM.mold"], "multiplier": 9},
     "visibility": "structured", "leak_terms": ["保压时间太短", "保压不够"]},
    {"rc_id": "rc2", "summary": "湿度高时焊丝与保护气路受潮，气孔与送丝卡滞增多",
     "answer": {"type": "environment", "key": "humidity", "aliases": ["湿度"], "scope": {"equipment": ["L4"], "fault_categories": ["pneumatic", "tooling", "quality"]}},
     "active_days": [0, 41], "factor": {"kind": "ambient", "variable": "humidity", "above": 72},
     "effect": {"equipment": ["L4"], "modes": ["WR.gas", "WR.torch", "WR.quality"], "multiplier": 6},
     "visibility": "structured", "leak_terms": ["受潮导致", "湿度太高"]}],
  fixes=[{"fix_id": "fx-hold", "label": "2 号注塑机保压时间恢复到 6.5 秒", "kind": "process", "correct": True, "targets": ["rc1"], "residual": 0.0},
         {"fix_id": "fx-dehum", "label": "焊接区加除湿机，焊丝入烘箱保存", "kind": "utility", "correct": True, "targets": ["rc2"], "residual": 0.2},
         {"fix_id": "fx-torch", "label": "两台焊接机器人更换焊枪", "kind": "component", "correct": False,
          "side_effect": {"equipment": ["L4"], "modes": ["WR.torch"], "factor": 0.9}}],
  report_style={"distractors": ["今天来了参观的客户", "这两天有点潮", "仓库说下周盘点"]}))

scenes.append(S(scene_id="dev-010-other-spoken", title="开发场景（合成）：2 号加工中心夹具定位松动，只在口语里能听出来（弱信号）",
  days=42, seed=1010, signal_strength="weak", tags=["开发场景", "仅口语", "其他类型", "弱信号"],
  root_causes=[{"rc_id": "rc1", "summary": "CNC-02 夹具定位销磨损，工件定位松动",
    "answer": {"type": "other", "key": "定位销磨损", "aliases": ["定位销", "销子"], "judge_hint": "2 号加工中心夹具定位销磨损、工件定位松动",
               "scope": {"equipment": ["CNC-02"], "fault_categories": ["hydraulic", "quality"]}},
    "active_days": [6, 41], "factor": {"kind": "always"},
    "effect": {"equipment": ["CNC-02"], "modes": ["CNC.fixture", "CNC.quality"], "multiplier": 4},
    "visibility": "mixed",
    "clues": {"prob": 0.6, "phrases": ["定位销那里晃得厉害", "工件夹上去有点松动", "销子摸着有台阶"]},
    "leak_terms": ["磨损导致", "定位销坏了"]}],
  fixes=[{"fix_id": "fx-pin", "label": "更换 2 号加工中心夹具定位销并加入月度点检", "kind": "component", "correct": True, "targets": ["rc1"], "residual": 0.0},
         {"fix_id": "fx-hyd", "label": "2 号加工中心液压站换油", "kind": "maintenance", "correct": False}],
  report_style={"distractors": ["今天刀具到货了", "班长说下午开会", "隔壁在搬设备"]}))

scenes.append(S(scene_id="dev-013-power-mixed", title="开发场景（合成）：配电电压波动后各线电气故障增多（有记录，口语也提到）",
  days=42, seed=1013, signal_strength="medium", tags=["开发场景", "混合可见", "公用动力"],
  streams=[{"stream_id": "pd-dip", "kind": "utility_alarm", "assets": ["PD-01"], "label": "电压波动", "days": [0, 41],
            "rate": {"per_hour": {"A": 0.05, "B": 0.06, "C": 0.04}}, "logged": True,
            "spoken": {"within_minutes": 30, "prob": 0.3, "phrases": ["灯闪了一下", "刚才车间灯暗了一下"]}}],
  root_causes=[{"rc_id": "rc1", "summary": "电压骤降使伺服与控制板复位",
    "answer": {"type": "utility", "key": "PD-01", "aliases": ["配电房", "电压"], "scope": {"equipment": ["*"], "fault_categories": ["electrical", "control"]}},
    "active_days": [3, 41], "factor": {"kind": "after_event", "stream": "pd-dip", "within_minutes": 30},
    "effect": {"equipment": ["L1", "L3", "L4"], "modes": ["IM.electrical", "IM.control", "CNC.control", "WR.servo", "WR.control"], "trigger_prob": 0.06},
    "visibility": "mixed", "clues": {"prob": 0.3, "phrases": ["屏幕黑了一下又亮了", "伺服报警自己复位了"]},
    "leak_terms": ["电压不稳导致", "电网问题"]}],
  fixes=[{"fix_id": "fx-ups", "label": "控制柜加稳压与不间断电源", "kind": "utility", "correct": True, "targets": ["rc1"], "residual": 0.1},
         {"fix_id": "fx-board", "label": "更换各线控制板", "kind": "component", "correct": False}],
  report_style={"distractors": ["今天食堂排队太长了", "空调有点吵", "下午要来检查"]}))

scenes.append(S(scene_id="dev-015-cooling-trend", title="开发场景（合成）：入春降温——注塑车间偏热时加热与液压故障多，随车间温度回落逐渐减少（整条线同型设备，无对照组）",
  days=42, seed=1015, signal_strength="medium", tags=["开发场景", "背景趋势下降", "无对照组", "D-012"],
  ambient=[{"variable": "temperature", "start": 31, "trend_per_day": -0.2, "shift_offsets": {"A": 2, "B": 1, "C": -2}, "noise": 1.0, "logged": True}],
  root_causes=[
    {"rc_id": "rc1", "summary": "车间温度高于 28 度时料筒温控与液压油温难以稳定，加热与液压故障增多；入春后温度逐日回落，故障随之减少",
     "answer": {"type": "environment", "key": "temperature", "aliases": ["温度", "车间温度"], "scope": {"equipment": ["L1"], "fault_categories": ["thermal", "hydraulic"]}},
     "active_days": [0, 41], "factor": {"kind": "ambient", "variable": "temperature", "above": 28},
     "effect": {"equipment": ["L1"], "modes": ["IM.heater", "IM.hydraulic"], "multiplier": 3},
     "visibility": "structured", "leak_terms": ["温度太高导致", "太热导致"]}],
  fixes=[{"fix_id": "fx-vent", "label": "注塑车间加装排风降温，料筒加隔热罩", "kind": "utility", "correct": True, "targets": ["rc1"], "residual": 0.2},
         {"fix_id": "fx-heater-band", "label": "四台注塑机统一更换加热圈", "kind": "component", "correct": False}],
  report_style={"distractors": ["仓库说下周盘点", "今天来了两个新学徒"]}))

scenes.append(S(scene_id="dev-011-blank-busy", title="开发场景（合成）：空白对照——事件多、批次有记录、像线索的闲话多",
  days=42, seed=1011, signal_strength="none", tags=["开发场景", "空白对照", "暴露量混杂"],
  production={"overrides": [{"equipment": ["CNC-01"], "shifts": ["A", "B", "C"], "days": [0, 41], "hours": 8.0},
                            {"equipment": ["L2"], "shifts": ["C"], "days": [10, 20], "hours": 0}]},
  streams=[{"stream_id": "ac2-lowp", "kind": "utility_alarm", "assets": ["AC-02"], "label": "供气压力低报警", "days": [0, 41],
            "rate": {"per_hour": {"A": 0.08, "B": 0.08, "C": 0.12}}, "logged": True,
            "spoken": {"within_minutes": 40, "prob": 0.3, "phrases": ["气压表针往下掉了一截"]}},
           {"stream_id": "ch-hot", "kind": "utility_alarm", "assets": ["CH-01"], "label": "冷却水温高报警", "days": [0, 41],
            "rate": {"per_hour": {"A": 0.04, "B": 0.04, "C": 0.02}}, "logged": True},
           {"stream_id": "co", "kind": "changeover", "assets": ["L1", "L2"], "label": "换模", "days": [0, 41],
            "rate": {"per_hour": {"A": 0.03, "B": 0.03, "C": 0.01}}, "logged": True},
           {"stream_id": "pm", "kind": "pm_service", "assets": ["L2"], "label": "润滑保养", "days": [0, 41], "interval_days": 12, "component": "lube", "logged": True},
           {"stream_id": "cnc-feed", "kind": "param_change", "assets": ["CNC-01"], "label": "工艺参数调整", "days": [0, 41],
            "schedule": [{"day": 10, "shift": "A", "attrs": {"from": "800", "to": "900"}}], "component": "CNC.feed", "logged": True}],
  materials=[{"lot": "PA66-2501A", "material": "PA66 粒料", "equipment": ["L1"], "days": [[0, 20]], "logged": True,
              "spoken": {"prob": 0.2, "phrases": ["料袋上写的2501A"]}},
             {"lot": "PA66-2501B", "material": "PA66 粒料", "equipment": ["L1"], "days": [[21, 41]], "logged": True,
              "spoken": {"prob": 0.2, "phrases": ["今天换的是2501B那批料"]}}],
  ambient=[{"variable": "temperature", "start": 8, "trend_per_day": 0.2, "shift_offsets": {"A": 3, "B": 2, "C": -3}, "noise": 1.5, "logged": True}],
  report_style={"distractors": ["小何今天来过一趟", "空压机那边有点吵", "这两天有点潮", "刚换完模没多久", "老沈今天顶班"], "distractor_prob": 0.3}))

scenes.append(S(scene_id="dev-012-blank-rotation", title="开发场景（合成）：空白对照——顶班操作人轮换、维修人不记录",
  days=35, seed=1012, signal_strength="none", tags=["开发场景", "空白对照"],
  roster={"repairer_logged": False, "overrides": [
    {"role": "operator", "code": "OP17", "equipment": ["L3"], "shifts": ["B"], "days": [5, 18]},
    {"role": "operator", "code": "OP17", "equipment": ["L3"], "shifts": ["C"], "days": [19, 34]},
    {"role": "operator", "code": "OP18", "equipment": ["L4"], "shifts": ["A"], "days": [10, 34]},
    {"role": "technician", "code": "MT03", "shifts": ["A"], "days": [14, 20]}]},
  report_style={"distractors": ["何师傅前两天刚弄过这台", "工件夹上去有点松动", "料摸着有点潮", "灯闪了一下"], "distractor_prob": 0.25}))

scenes.append(S(scene_id="dev-014-blank-confound", title="开发场景（合成）：空白对照——各线开班差异大（暴露量混杂）",
  days=28, seed=1014, signal_strength="none", tags=["开发场景", "空白对照", "暴露量混杂"],
  production={"overrides": [{"equipment": ["L3"], "shifts": ["B", "C"], "days": [0, 27], "hours": 0},
                            {"equipment": ["L1"], "shifts": ["C"], "days": [0, 27], "hours": 2.0},
                            {"equipment": ["L4"], "shifts": ["A"], "days": [7, 27], "factor": 1.07}]},
  streams=[{"stream_id": "ac1", "kind": "utility_alarm", "assets": ["AC-01"], "label": "供气压力低报警", "days": [0, 27],
            "rate": {"per_hour": {"A": 0.02, "B": 0.03, "C": 0.3}}, "logged": True}],
  ambient=[{"variable": "humidity", "start": 70, "trend_per_day": 0.3, "shift_offsets": {"A": -2, "B": 0, "C": 6}, "noise": 3, "logged": True}],
  report_style={"distractors": ["夜里有点冷", "今天来了两个新学徒"]}))

# ---- D-013 §1：背景对照的两类趋势场景（E3 用；趋势都通过现有格式的「环境」根因表达，不动模拟器） ----
ALL_PROD_MODES = ["IM.heater", "IM.hydraulic", "IM.mold", "IM.screw", "IM.robot", "IM.electrical", "IM.control", "IM.quality",
                  "PR.clutch", "PR.die", "PR.feeder", "PR.lube", "PR.guard", "PR.slide", "PR.quality",
                  "CNC.spindle", "CNC.tool", "CNC.coolant", "CNC.fixture", "CNC.airblow", "CNC.control", "CNC.quality",
                  "WR.torch", "WR.gas", "WR.servo", "WR.clamp", "WR.control", "WR.quality"]
PR_MODES = ["PR.clutch", "PR.die", "PR.feeder", "PR.lube", "PR.guard", "PR.slide", "PR.quality"]

scenes.append(S(scene_id="dev-016-plantwide-trend", title="开发场景（合成）：全厂共同趋势——梅雨季结束全厂湿度回落，各线各类故障同步减少；加工中心另有夹具液压问题（同类设备全在整改范围内，无同类对照）",
  days=42, seed=1016, signal_strength="medium", tags=["开发场景", "背景趋势下降", "全厂共同趋势", "无同类对照", "D-013"],
  ambient=[{"variable": "humidity", "start": 84, "trend_per_day": -0.5, "shift_offsets": {"A": -2, "B": 0, "C": 5}, "noise": 3, "logged": True}],
  root_causes=[
    {"rc_id": "rc1", "summary": "加工中心夹具液压站压力偏低，夹具夹不紧、液压报警多",
     "answer": {"type": "other", "key": "CNC.fixture", "aliases": ["夹具液压站", "夹具液压"], "scope": {"equipment": ["L3"], "fault_categories": ["hydraulic"]},
                "judge_hint": "加工中心夹具液压站压力偏低导致夹具与液压故障"},
     "active_days": [0, 41], "factor": {"kind": "always"},
     "effect": {"equipment": ["L3"], "modes": ["CNC.fixture"], "multiplier": 4},
     "visibility": "structured", "leak_terms": ["液压站压力低", "夹具液压不够"]},
    {"rc_id": "rc2", "summary": "湿度高于 70 时全厂各类设备故障都偏多；梅雨季结束后湿度逐日回落，全厂故障同步减少",
     "answer": {"type": "environment", "key": "humidity", "aliases": ["湿度", "潮湿"], "scope": {"equipment": ["L1", "L2", "L3", "L4"], "fault_categories": []}},
     "active_days": [0, 41], "factor": {"kind": "ambient", "variable": "humidity", "above": 70},
     "effect": {"equipment": ["L1", "L2", "L3", "L4"], "modes": ALL_PROD_MODES, "multiplier": 2},
     "visibility": "structured", "leak_terms": ["受潮导致", "湿度太高导致"]}],
  fixes=[{"fix_id": "fx-fixture-pump", "label": "加工中心夹具液压站换泵并把压力调回 6 MPa", "kind": "component", "correct": True, "targets": ["rc1"], "residual": 0.2},
         {"fix_id": "fx-cnc-coolant", "label": "三台加工中心冷却液全部更换", "kind": "material", "correct": False}],
  report_style={"distractors": ["这两天总算不下雨了", "仓库说下周盘点"]}))

scenes.append(S(scene_id="dev-017-press-only-trend", title="开发场景（合成）：只有冲压线有趋势——冲压车间新风改造后湿度逐日回落，冲压机各类故障随之减少，别的车间不受影响；另有送料机导轨问题（背景对照最不利的情况）",
  days=42, seed=1017, signal_strength="medium", tags=["开发场景", "背景趋势下降", "仅目标类型有趋势", "无同类对照", "D-013"],
  ambient=[{"variable": "humidity", "start": 84, "trend_per_day": -0.5, "shift_offsets": {"A": -2, "B": 0, "C": 5}, "noise": 3, "logged": True}],
  root_causes=[
    {"rc_id": "rc1", "summary": "冲压机送料机导轨磨损，送料卡滞多",
     "answer": {"type": "other", "key": "PR.feeder", "aliases": ["送料机导轨", "送料导轨"], "scope": {"equipment": ["L2"], "fault_categories": ["mechanical"]},
                "judge_hint": "冲压机送料机导轨磨损导致送料卡滞"},
     "active_days": [0, 41], "factor": {"kind": "always"},
     "effect": {"equipment": ["L2"], "modes": ["PR.feeder"], "multiplier": 4},
     "visibility": "structured", "leak_terms": ["导轨磨损", "导轨磨坏"]},
    {"rc_id": "rc2", "summary": "冲压车间湿度高于 70 时冲压机各类故障都偏多；新风改造后冲压车间湿度逐日回落，冲压机故障随之减少",
     "answer": {"type": "environment", "key": "humidity", "aliases": ["湿度", "潮湿"], "scope": {"equipment": ["L2"], "fault_categories": []}},
     "active_days": [0, 41], "factor": {"kind": "ambient", "variable": "humidity", "above": 70},
     "effect": {"equipment": ["L2"], "modes": PR_MODES, "multiplier": 2.5},
     "visibility": "structured", "leak_terms": ["受潮导致", "湿度太高导致"]}],
  fixes=[{"fix_id": "fx-feeder-rail", "label": "三台冲压机送料机导轨更换并重新校直", "kind": "component", "correct": True, "targets": ["rc1"], "residual": 0.2},
         {"fix_id": "fx-press-die", "label": "冲压模具全部换新", "kind": "component", "correct": False}],
  report_style={"distractors": ["新风机这两天一直开着", "今天来了两个新学徒"]}))

scenes.append(S(scene_id="dev-018-press-rising-trend", title="开发场景（合成）：只有冲压线有趋势（上升）——冲压车间新风机停用后湿度逐日上升，冲压机各类故障随之增多，别的车间不受影响；另有送料机导轨问题（背景对照对正确整改最不利的情况）",
  days=42, seed=1018, signal_strength="medium", tags=["开发场景", "背景趋势上升", "仅目标类型有趋势", "无同类对照", "D-013"],
  ambient=[{"variable": "humidity", "start": 60, "trend_per_day": 0.5, "shift_offsets": {"A": -2, "B": 0, "C": 5}, "noise": 3, "logged": True}],
  root_causes=[
    {"rc_id": "rc1", "summary": "冲压机送料机导轨磨损，送料卡滞多",
     "answer": {"type": "other", "key": "PR.feeder", "aliases": ["送料机导轨", "送料导轨"], "scope": {"equipment": ["L2"], "fault_categories": ["mechanical"]},
                "judge_hint": "冲压机送料机导轨磨损导致送料卡滞"},
     "active_days": [0, 41], "factor": {"kind": "always"},
     "effect": {"equipment": ["L2"], "modes": ["PR.feeder"], "multiplier": 4},
     "visibility": "structured", "leak_terms": ["导轨磨损", "导轨磨坏"]},
    {"rc_id": "rc2", "summary": "冲压车间湿度高于 70 时冲压机各类故障都偏多；新风机停用后冲压车间湿度逐日上升，冲压机故障随之增多",
     "answer": {"type": "environment", "key": "humidity", "aliases": ["湿度", "潮湿"], "scope": {"equipment": ["L2"], "fault_categories": []}},
     "active_days": [0, 41], "factor": {"kind": "ambient", "variable": "humidity", "above": 70},
     "effect": {"equipment": ["L2"], "modes": PR_MODES, "multiplier": 2.5},
     "visibility": "structured", "leak_terms": ["受潮导致", "湿度太高导致"]}],
  fixes=[{"fix_id": "fx-feeder-rail", "label": "三台冲压机送料机导轨更换并重新校直", "kind": "component", "correct": True, "targets": ["rc1"], "residual": 0.2},
         {"fix_id": "fx-press-die", "label": "冲压模具全部换新", "kind": "component", "correct": False}],
  report_style={"distractors": ["新风机坏了还没修", "今天来了两个新学徒"]}))

for s in scenes:
    (OUT / f"{s['scene_id']}.json").write_text(json.dumps(s, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
print(len(scenes))
