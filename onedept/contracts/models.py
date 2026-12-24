"""公开接口约定的机器可校验形式（pydantic 模型 → JSON Schema 冻结在 dev/contracts/schemas/）。

场景文件（scene/1）、E1 条目（e1item/1）、假设与运行记录（hypothesis/1、nightrecord/1）。
说明文档见 dev/contracts/README.md。改动这些模型等于改动冻结契约：须在 QUESTIONS.md 说明并报思考对话。
"""
from __future__ import annotations

import datetime as dt
from typing import Annotated, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

ShiftCode = Literal["A", "B", "C"]
CategoryCode = Literal["electrical", "hydraulic", "pneumatic", "mechanical", "lubrication",
                       "thermal", "tooling", "control", "quality", "other"]
UrgencyCode = Literal["high", "medium", "low"]
RootCauseType = Literal["shift", "operator", "maintenance_induced", "material_lot", "utility",
                        "environment", "changeover", "maintenance_interval", "process_change",
                        "other", "none"]
DayRange = Annotated[list[int], Field(min_length=2, max_length=2, description="[起始日, 结束日]，含两端，0 起算")]
IdStr = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,47}$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- 场景文件 scene/1

class ProductionOverride(Strict):
    equipment: list[str] = Field(description="设备编号、产线代码或 '*'")
    shifts: list[ShiftCode] = Field(default_factory=lambda: ["A", "B", "C"])
    days: DayRange
    hours: Optional[float] = Field(default=None, ge=0, le=8, description="该班运行小时（绝对值）")
    factor: Optional[float] = Field(default=None, ge=0, le=3, description="在默认小时上乘的系数")

    @model_validator(mode="after")
    def _one(self):
        if (self.hours is None) == (self.factor is None):
            raise ValueError("hours 与 factor 必须二选一")
        return self


class Production(Strict):
    hours: Optional[dict[ShiftCode, float]] = Field(default=None, description="默认每班运行小时；缺省用工厂默认")
    rest_weekdays: Optional[list[int]] = Field(default=None, description="休息日（0=周一 … 6=周日）；缺省用工厂默认")
    jitter: float = Field(default=0.08, ge=0, le=0.5)
    overrides: list[ProductionOverride] = Field(default_factory=list)


class RosterOverride(Strict):
    role: Literal["operator", "technician"]
    code: str = Field(description="操作人或维修人代号（OPxx / MTxx）")
    equipment: list[str] = Field(default_factory=list, description="role=operator 时必填：设备编号或产线代码")
    shifts: list[ShiftCode]
    days: DayRange


class Roster(Strict):
    logged: bool = Field(default=True, description="排班（谁在哪台机器当班）是否进入结构化记录")
    repairer_logged: bool = Field(default=True, description="维修人代号是否写入异常单结案记录")
    overrides: list[RosterOverride] = Field(default_factory=list)


class StreamRate(Strict):
    per_hour: dict[ShiftCode, float] = Field(description="各班每运行小时的平均事件数（泊松）")


class ScheduledEvent(Strict):
    day: int = Field(ge=0)
    shift: ShiftCode
    minute: Optional[int] = Field(default=None, ge=0, lt=480, description="班内第几分钟；缺省随机")
    attrs: dict[str, Union[str, float, int]] = Field(default_factory=dict)


class EventStream(Strict):
    stream_id: IdStr
    kind: Literal["utility_alarm", "changeover", "param_change", "pm_service"]
    assets: list[str] = Field(description="utility_alarm：公用设施编号；其余：设备编号或产线代码")
    label: str = Field(description="事件的中文标签，结构化记录里显示，如「供气压力低报警」；不得写出因果")
    days: DayRange
    rate: Optional[StreamRate] = None
    schedule: list[ScheduledEvent] = Field(default_factory=list)
    interval_days: Optional[float] = Field(default=None, gt=0, description="pm_service 周期（天）")
    component: Optional[str] = Field(default=None, description="pm_service / param_change 涉及的部件或参数编号")
    logged: bool = Field(default=True, description="是否进入结构化事件记录")
    spoken: Optional["SpokenMention"] = Field(default=None, description="事件后近时段的上报里顺带提到它的概率与说法")

    @model_validator(mode="after")
    def _source(self):
        n = sum(x is not None and x != [] for x in (self.rate, self.schedule, self.interval_days))
        if n != 1:
            raise ValueError("rate / schedule / interval_days 必须且只能给一个")
        if self.kind == "pm_service" and not self.component:
            raise ValueError("pm_service 需要 component")
        return self


class SpokenMention(Strict):
    within_minutes: int = Field(default=60, ge=1, le=1440)
    prob: float = Field(ge=0, le=1)
    phrases: list[str] = Field(min_length=1)


class MaterialLot(Strict):
    lot: IdStr
    material: str = Field(description="物料名，如「PA66 粒料」「焊丝」「冷却液」")
    kind: Literal["raw_material", "consumable", "spare_part"] = "raw_material"
    supplier: Optional[str] = None
    equipment: list[str]
    days: list[DayRange] = Field(min_length=1)
    logged: bool = Field(default=True, description="批次切换是否进入结构化事件记录（material_change）")
    spoken: Optional[SpokenMention] = Field(default=None, description="使用期间上报里提到该批次的概率与说法（within_minutes 忽略）")


class AmbientSpec(Strict):
    variable: Literal["temperature", "humidity"]
    start: float
    trend_per_day: float = 0.0
    shift_offsets: dict[ShiftCode, float] = Field(default_factory=lambda: {"A": 0.0, "B": 0.0, "C": 0.0})
    noise: float = Field(default=1.0, ge=0)
    logged: bool = True


# ---- 根因机制（factor） ----

class FAlways(Strict):
    kind: Literal["always"]


class FShift(Strict):
    kind: Literal["shift"]
    shifts: list[ShiftCode] = Field(min_length=1)


class FOperatorOnDuty(Strict):
    kind: Literal["operator_on_duty"]
    operator: str


class FTechRecentRepair(Strict):
    kind: Literal["technician_recent_repair"]
    technician: str
    within_hours: float = Field(gt=0, le=720)


class FLotInUse(Strict):
    kind: Literal["lot_in_use"]
    lot: str


class FAfterEvent(Strict):
    kind: Literal["after_event"]
    stream: str = Field(description="场景 streams 中的 stream_id")
    within_minutes: int = Field(ge=1, le=60 * 24 * 90)
    same_asset: bool = Field(default=False, description="true：只对事件发生在本设备时生效（换模、参数变更）")


class FAmbient(Strict):
    kind: Literal["ambient"]
    variable: Literal["temperature", "humidity"]
    above: Optional[float] = None
    below: Optional[float] = None

    @model_validator(mode="after")
    def _one(self):
        if (self.above is None) == (self.below is None):
            raise ValueError("above 与 below 必须二选一")
        return self


class FServiceOverdue(Strict):
    kind: Literal["service_overdue"]
    stream: str = Field(description="pm_service 类 stream_id")
    days_above: float = Field(gt=0)


class FAllOf(Strict):
    kind: Literal["all_of"]
    factors: list["Factor"] = Field(min_length=2)


Factor = Annotated[Union[FAlways, FShift, FOperatorOnDuty, FTechRecentRepair, FLotInUse, FAfterEvent,
                         FAmbient, FServiceOverdue, FAllOf], Field(discriminator="kind")]
FAllOf.model_rebuild()


class Effect(Strict):
    equipment: list[str] = Field(min_length=1, description="受影响设备：编号、产线代码或 '*'")
    modes: list[str] = Field(min_length=1, description="受影响的故障模式 mode_id（见 factory.json）")
    multiplier: Optional[float] = Field(default=None, gt=1, le=50, description="因素成立期间故障率乘数")
    trigger_prob: Optional[float] = Field(default=None, gt=0, le=1,
                                          description="仅 after_event：每次事件在每台受影响设备上触发一次故障的概率")

    @model_validator(mode="after")
    def _one(self):
        if (self.multiplier is None) == (self.trigger_prob is None):
            raise ValueError("multiplier 与 trigger_prob 必须二选一")
        return self


class Scope(Strict):
    equipment: list[str] = Field(min_length=1, description="设备编号、产线代码或 '*'")
    fault_categories: list[CategoryCode] = Field(default_factory=list)


class Answer(Strict):
    type: RootCauseType
    key: str = Field(min_length=1, description="关键取值；实体类必须是工厂或场景中的规范编号")
    aliases: list[str] = Field(default_factory=list, description="判题时也接受的写法")
    accepted_types: list[RootCauseType] = Field(default_factory=list, description="判题时也接受的其他类型")
    scope: Scope
    judge_hint: Optional[str] = Field(default=None, description="type=other 时给判题模型的标准答案描述")


class Clues(Strict):
    prob: float = Field(ge=0, le=1, description="根因引发的故障上报中带线索短语的概率")
    phrases: list[str] = Field(min_length=1, description="线索短语：只描述现象或观察，不得写出因果")


class Verification(Strict):
    detect_prob: float = Field(default=0.8, ge=0, le=1, description="核查真因时得到「证实」的概率")
    false_confirm_prob: float = Field(default=0.05, ge=0, le=1, description="核查非因时误得「证实」的概率")
    inconclusive_prob: float = Field(default=0.1, ge=0, le=1, description="核查得到「待定」的概率（真因与非因同）")
    phrases: Optional[dict[Literal["confirmed", "refuted", "inconclusive"], list[str]]] = None


class RootCause(Strict):
    rc_id: IdStr
    summary: str = Field(description="编写者说明（侦探不可见，判题与泄漏检查使用）")
    answer: Answer
    active_days: DayRange
    factor: Factor
    effect: Effect
    visibility: Literal["structured", "spoken_only", "mixed"] = Field(
        description="因素是否出现在结构化记录里：structured / spoken_only（只能从口语看出）/ mixed")
    clues: Optional[Clues] = None
    detect_prob: Optional[float] = Field(default=None, ge=0, le=1, description="覆盖场景级 verification.detect_prob")
    leak_terms: list[str] = Field(default_factory=list, description="上报文本中禁止出现的词（直接说出根因的说法）")


class SideEffect(Strict):
    equipment: list[str]
    modes: list[str]
    factor: float = Field(gt=0, le=2, description="对基础故障率的乘数（<1 表示略有改善）")


class Fix(Strict):
    fix_id: IdStr
    label: str = Field(description="整改措施的中文描述（评委与界面可见）")
    kind: Literal["maintenance", "component", "material", "process", "training", "utility", "schedule", "other"]
    correct: bool
    targets: list[str] = Field(default_factory=list, description="被消除的 rc_id；correct=false 时必须为空")
    residual: float = Field(default=0.0, ge=0, le=1, description="整改后残留的超额故障率比例（0 = 完全消除）")
    side_effect: Optional[SideEffect] = None

    @model_validator(mode="after")
    def _consistent(self):
        if self.correct and not self.targets:
            raise ValueError("correct=true 的整改必须指定 targets")
        if not self.correct and self.targets:
            raise ValueError("correct=false 的整改 targets 必须为空")
        return self


class ReportStyle(Strict):
    distractor_prob: float = Field(default=0.2, ge=0, le=1)
    distractors: list[str] = Field(default_factory=list, description="干扰短语池：与故障无关的闲话或无关观察")
    false_clue_prob: float = Field(default=0.03, ge=0, le=0.5,
                                   description="非根因故障的上报里误带根因线索短语的概率")
    omit_equipment_prob: float = Field(default=0.05, ge=0, le=0.5, description="上报不提设备（触发追问）的概率")
    dialect_prob: float = Field(default=0.2, ge=0, le=1)
    extra_symptom_phrases: dict[str, list[str]] = Field(default_factory=dict, description="mode_id → 追加的症状说法")


class Scene(Strict):
    schema_version: Literal["scene/1"]
    scene_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,39}$")]
    title: str
    synthetic: Literal[True]
    factory: Literal["demo-yc-autoparts-v1"]
    start_date: dt.date
    days: int = Field(ge=14, le=120)
    seed: int = Field(ge=0)
    signal_strength: Literal["strong", "medium", "weak", "none"]
    tags: list[str] = Field(default_factory=list)
    notes: str = ""
    production: Production = Field(default_factory=Production)
    roster: Roster = Field(default_factory=Roster)
    streams: list[EventStream] = Field(default_factory=list)
    materials: list[MaterialLot] = Field(default_factory=list)
    ambient: list[AmbientSpec] = Field(default_factory=list)
    root_causes: list[RootCause] = Field(default_factory=list, max_length=3)
    fixes: list[Fix] = Field(default_factory=list)
    verification: Verification = Field(default_factory=Verification)
    report_style: ReportStyle = Field(default_factory=ReportStyle)
    leak_terms: list[str] = Field(default_factory=list, description="场景级禁止词")

    @model_validator(mode="after")
    def _blank(self):
        if self.signal_strength == "none" and self.root_causes:
            raise ValueError("signal_strength=none 的空白对照场景不得有 root_causes")
        if self.signal_strength != "none" and not self.root_causes:
            raise ValueError("有根因的场景 signal_strength 不能是 none；空白对照请设 none")
        for rc in self.root_causes:
            if rc.answer.type == "none":
                raise ValueError("root_causes 里不能用 type=none")
            if rc.active_days[1] >= self.days or rc.active_days[0] > rc.active_days[1]:
                raise ValueError(f"{rc.rc_id}.active_days 超出场景天数或顺序颠倒")
        return self


EventStream.model_rebuild()


# ---------------------------------------------------------------- E1 条目 e1item/1

class E1Input(Strict):
    text: Optional[str] = Field(default=None, description="文字上报原文；kind=transcribe 时可空")
    audio_file: Optional[str] = Field(default=None, description="相对于条目文件所在目录的音频路径（wav/mp3/m4a）")
    reporter: Optional[str] = Field(default=None, description="上报人代号 OPxx/MTxx；未知可空")
    reported_at: Optional[dt.datetime] = Field(default=None, description="上报时间（含时区）；用于推断班次")
    followup_answer: Optional[str] = Field(default=None, description="若系统追问，上报人会怎么答（一句话）")


class E1Expected(Strict):
    equipment: Optional[str] = Field(default=None, description="设备编号；原文无法确定时为 null")
    component: Optional[str] = Field(default=None, description="部件编号（factory.json failure_modes.component）；无法确定为 null")
    fault_category: Optional[CategoryCode] = None
    stopped: Optional[bool] = Field(default=None, description="是否已停机；原文未提为 null")
    urgency: Optional[UrgencyCode] = None
    safety: Optional[bool] = None
    needs_followup: Optional[bool] = None
    followup_field: Optional[Literal["equipment", "symptom"]] = None
    transcript: Optional[str] = Field(default=None, description="kind=transcribe 的参考转写")
    clues: list["ClueLabel"] = Field(default_factory=list, description="可选：应抽出的口语线索（只报告，不设阈值）")


class ClueLabel(Strict):
    kind: Literal["symptom", "material", "person", "environment", "operation", "utility", "time", "other"]
    value: str


class E1Item(Strict):
    schema_version: Literal["e1item/1"]
    item_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,39}$")]
    kind: Literal["report", "transcribe"]
    synthetic: bool = Field(description="合成数据为 true；本人真人录音为 false 并在 tags 写明「本人录音」")
    input: E1Input
    expected: E1Expected
    tags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _kind(self):
        if self.kind == "report" and not self.input.text:
            raise ValueError("kind=report 需要 input.text")
        if self.kind == "transcribe" and not (self.input.audio_file and self.expected.transcript):
            raise ValueError("kind=transcribe 需要 input.audio_file 与 expected.transcript")
        return self


E1Expected.model_rebuild()


# ---------------------------------------------------------------- 假设与每晚运行记录

class HypothesisScope(Strict):
    equipment: list[str] = Field(default_factory=list)
    fault_categories: list[CategoryCode] = Field(default_factory=list)


class Hypothesis(Strict):
    hyp_id: str
    rank: int = Field(ge=1, le=3)
    cause_type: RootCauseType
    cause_key: str
    scope: HypothesisScope
    statement: str
    evidence_events: list[str] = Field(default_factory=list)
    evidence_stats: list[str] = Field(default_factory=list)
    confidence: Literal["high", "medium", "low"]
    recommend_check: bool
    check_action: Optional[str] = None


class NightRecord(Strict):
    schema_version: Literal["nightrecord/1"] = "nightrecord/1"
    scene_id: str
    system: Literal["detective", "b1", "b2", "b3"]
    night: int = Field(ge=0, description="第几晚（=当天日序号，0 起算），覆盖截至当天 24:00 的记录")
    date: dt.date
    hypotheses: list[Hypothesis] = Field(default_factory=list, max_length=3)
    raw_citations: int = Field(default=0, description="模型原始输出里引用的编号总数（校验前）")
    raw_citations_valid: int = Field(default=0, description="其中存在且属于当晚可见记录的数量")
    status: Literal["ok", "failed"] = "ok"
    error: Optional[str] = None
    calls: list[str] = Field(default_factory=list, description="本晚模型调用的请求编号")


def export_schemas() -> dict[str, dict]:
    return {
        "scene.schema.json": Scene.model_json_schema(),
        "e1item.schema.json": E1Item.model_json_schema(),
        "nightrecord.schema.json": NightRecord.model_json_schema(),
    }
