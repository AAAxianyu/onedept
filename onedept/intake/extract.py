"""字段抽取：平台模型抽取 → 代码校验并补全 → 失败时确定性回退。

「代码算事实、模型写、代码校验并补全」：设备编号、部件、故障大类、紧急度都必须落在工厂词典内，
不在词典里的值丢弃并由确定性规则补回；故障大类优先由「设备类型 + 部件」推出。
提示词不含任何开发集或保留集句子（避免泄漏措辞），只给工厂词典与字段说明。
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from functools import lru_cache

from ..factory import Factory, load_factory
from ..providers.base import MAX_TOKENS, Provider
from ..safety.safety import CONTRACT_CATEGORIES
from . import rules

URG_ORDER = {"low": 0, "medium": 1, "high": 2}
CLUE_KINDS = {"symptom", "material", "person", "environment", "operation", "utility", "time", "other"}


@lru_cache(maxsize=2)
def _factory_brief(factory_id: str) -> str:
    fac = load_factory()
    lines = ["设备表（编号 名称 常见叫法）："]
    for e in fac.equipment.values():
        al = [a for a in e["aliases"] if "#" not in a][:3]
        lines.append(f"- {e['id']} {e['name']} {'/'.join(al)}")
    lines.append("部件表（按设备类型：部件编号 名称 → 故障大类）：")
    for t in fac.types.values():
        comps = "；".join(f"{m['component']} {m['component_name']}→{m['category']}" for m in t["failure_modes"])
        lines.append(f"- {t['name']}：{comps}")
    lines.append("故障大类：" + "、".join(f"{c} {v['name']}" for c, v in fac.categories.items()))
    lines.append("紧急度：" + "；".join(f"{u['code']}={u['rule']}" for u in fac.data["urgency_levels"]))
    lines.append("人员称呼与代号：" + "、".join(f"{n}={o['code']}" for o in fac.data["operators"] for n in o.get("nicknames", [])))
    return "\n".join(lines)


SYSTEM_TMPL = """你是工厂设备部的报修记录员。把一条口语报修整理成 JSON，只输出 JSON，不要解释。
字段：
- equipment：设备编号，只能从设备表里选；原文没说清是哪台就填 null，不要猜。
- equipment_mention：原文里指代设备的说法（没有就填 null）。
- component：部件编号，只能从该设备类型的部件表里选；判断不了填 null。
- fault_category：故障大类代码。
- symptom：现象，10 到 30 字，忠于原文。
- stopped：是否已经停机，true / false；原文没提填 null。
- urgency：high / medium / low，按紧急度规则。
- clues：原文里可能有助于找共同原因的线索列表，每条 {{"kind": 类型, "text": 原文片段, "value": 规范值}}；
  kind 只能是 symptom / material / person / environment / operation / utility / time / other；
  提到人时 value 写代号，提到批次时 value 写批次号；没有就给空列表。只摘录原文，不要推测原因。
- safety：是否涉及人身安全，true / false。下列任一情况填 true：
  已经有人受伤，或人的身体被夹、压、砸、割、划、烫、撞、卷入、绞入、电到，或摔倒磕伤；
  有人身伤害的现实风险；着火、明火，设备、电气、线缆或周围物品冒烟、焦糊味、火星；
  漏电、触电、设备外壳或把手带电发麻、电线裸露或泡水；
  危险品或有毒有害、可燃的气体液体泄漏（制冷剂、化学品、清洗剂、气瓶、燃气等），呛人、熏得头晕；
  安全防护失效（光栅、急停、安全门、围栏、联锁、双手按钮、护罩被屏蔽、短接、绑住、拆除、坏了，或开着照样动作）；
  险情（差点伤到人、东西飞出来擦着人过去、机器突然动作扫过人面前）。
  下列「像安全但不是」填 false：油管爆了油喷出来但没伤人也没着火；
  焊接本身的烟、弧光和火花飞溅（焊接作业时焊点处冒烟、焊完就散，是正常工艺现象；但焊接把周围东西点着、
  焊机或线缆自己冒烟焦糊仍填 true）；
  光栅或安全回路正常报警停机、急停按下后正常停机；电机、主轴、油温发烫或温度高但没有人受伤；跳闸、停电、电压低；
  料或产品烧焦、有焦痕黑点（工艺缺陷）；刀具或零件崩坏但被防护门挡住；只碰坏了设备、模具或工件；
  正常生产的气味。原文说「没人受伤」「人没事」时按原意，再看剩下的内容是否还有上面的危险（例如仍在冒烟就是 true）。
- safety_category：safety 为 true 时从 injury（已伤人或人身伤害风险）/ fire（着火冒烟焦味）/
  electric（漏电触电）/ hazmat（危险品泄漏）/ guard_failure（安全防护失效）/ near_miss（险情）中选一个，否则填 null。
- symptom_stated：原文有没有说出任何具体现象，true / false。报警、声音、气味、漏、温度、压力、停机或不动、
  动作不对、产品有问题都算 true；只有设备名，或只说「坏了」「有问题」「不对劲」「出状况」「过来看看」这类笼统说法，填 false。
{brief}"""


@dataclass
class Extraction:
    equipment: str | None
    component: str | None
    fault_category: str | None
    symptom: str
    stopped: bool | None
    urgency: str
    clues: list[dict]
    equipment_mention: str | None = None
    source: str = "fallback"          # model / mock / fallback
    provider: str | None = None
    model: str | None = None
    request_ids: list[str] = field(default_factory=list)
    corrections: list[str] = field(default_factory=list)   # 代码补全或丢弃了哪些字段
    # D-020：模型对安全与「说没说现象」的判断（模型没给或没调用模型时为 None）。最终安全 = 词表 OR safety_model
    safety_model: bool | None = None
    safety_category: str | None = None
    symptom_stated: bool | None = None
    # D-021：这份上报的每次抽取调用里，退回规则的原因（http_429、timeout、invalid_output……）；
    # 追问后重新抽取时累加，所以第一次退回、第二次成功的上报也看得出来
    fallback_reasons: list[str] = field(default_factory=list)

    FIELDS = ("equipment", "component", "fault_category", "symptom", "stopped", "urgency", "clues",
              "equipment_mention", "source", "provider", "model", "request_ids", "corrections",
              "safety_model", "safety_category", "symptom_stated", "fallback_reasons")

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.FIELDS}

    @classmethod
    def from_dict(cls, d: dict) -> "Extraction":
        """从草稿里存的 to_dict() 还原；旧草稿没有 D-020 的三个字段时取默认值。"""
        return cls(**{k: d[k] for k in cls.FIELDS if k in d})


def build_messages(text: str, reporter: str | None, reported_at: dt.datetime | None, fac: Factory) -> list[dict]:
    shift = rules.shift_from_time(reported_at)
    ctx = []
    if reporter:
        ctx.append(f"上报人代号：{reporter}")
    if reported_at:
        ctx.append(f"上报时间：{reported_at.strftime('%Y-%m-%d %H:%M')}（{fac.shifts[shift]['name']}）")
    return [
        {"role": "system", "content": SYSTEM_TMPL.format(brief=_factory_brief(fac.factory_id))},
        {"role": "user", "content": "\n".join(ctx + [f"报修原文：{text}"])},
    ]


def validate_and_complete(raw: dict, text: str, reporter: str | None, reported_at: dt.datetime | None,
                          fac: Factory) -> Extraction:
    """校验模型输出并用确定性规则补全。raw 可能缺字段或含非法值。"""
    corr: list[str] = []
    fb = rules.rule_extract(text, reporter, reported_at, fac)
    raw = raw if isinstance(raw, dict) else {}

    eq = raw.get("equipment")
    if eq is not None and eq not in fac.equipment:
        corr.append(f"equipment:{eq}→丢弃")
        eq = None
    mention = raw.get("equipment_mention") if isinstance(raw.get("equipment_mention"), str) else None
    if eq is None and mention:
        hits = fac.find_equipment_mentions(mention)
        if len(hits) == 1:
            eq = hits[0]
            corr.append("equipment:由原文说法解析")
    if eq is None and fb["equipment"]:
        eq = fb["equipment"]
        corr.append("equipment:规则补回")
    elif eq and fb["equipment_candidates"] and eq not in fb["equipment_candidates"]:
        # 原文明确提到的设备与模型给的不一致：以原文为准
        corr.append(f"equipment:{eq}→{fb['equipment']}（原文别名）")
        eq = fb["equipment"]

    comp = raw.get("component")
    if comp is not None and (eq is None or comp not in fac.components_for(eq)):
        corr.append(f"component:{comp}→丢弃")
        comp = None
    if comp is None and eq is not None and fb["component"]:
        comp = fb["component"]
        corr.append("component:规则补回")

    cat = raw.get("fault_category")
    if eq and comp:
        derived = fac.mode_for(eq, comp).category
        if cat != derived:
            if cat is not None:
                corr.append(f"fault_category:{cat}→{derived}（由部件推出）")
            cat = derived
    if cat is not None and cat not in fac.categories:
        corr.append(f"fault_category:{cat}→丢弃")
        cat = None
    if cat is None and fb["fault_category"]:
        cat = fb["fault_category"]
        corr.append("fault_category:规则补回")

    stopped = raw.get("stopped")
    if stopped not in (True, False, None):
        stopped = None
    if stopped is None and fb["stopped"] is not None:
        stopped = fb["stopped"]

    urg = raw.get("urgency")
    if urg not in URG_ORDER:
        if urg is not None:
            corr.append(f"urgency:{urg}→规则")
        urg = fb["urgency"]
    if stopped is True and URG_ORDER[urg] < URG_ORDER["high"]:
        urg = "high"
        corr.append("urgency:停机→high")

    sym = raw.get("symptom") if isinstance(raw.get("symptom"), str) else ""
    sym = sym.strip()[:60] or fb["symptom"]

    # D-020：模型的安全判断与类别；类别只能取契约六类，safety 不是 true 时不留类别
    saf = raw.get("safety") if raw.get("safety") in (True, False) else None
    scat = raw.get("safety_category")
    if scat is not None and scat not in CONTRACT_CATEGORIES:
        corr.append(f"safety_category:{scat}→丢弃")
        scat = None
    if saf is not True:
        scat = None
    if saf is True and urg != "high":
        urg = "high"
        corr.append("urgency:模型判安全→high")
    stated = raw.get("symptom_stated") if raw.get("symptom_stated") in (True, False) else None

    clues = []
    for c in raw.get("clues") or []:
        if not isinstance(c, dict):
            continue
        kind = c.get("kind") if c.get("kind") in CLUE_KINDS else "other"
        t = str(c.get("text") or "")[:40]
        v = str(c.get("value") or t)[:40]
        if not t:
            continue
        if kind == "person":
            codes = fac.find_operator_mentions(v + t)
            v = codes[0] if codes else v
        clues.append({"kind": kind, "text": t, "value": v})
    # 规则线索补充（模型漏掉的人名代号、批次号等）
    have = {(c["kind"], c["value"]) for c in clues}
    for c in fb["clues"]:
        if (c["kind"], c["value"]) not in have and c["kind"] in ("person", "material"):
            clues.append(c)
    return Extraction(equipment=eq, component=comp, fault_category=cat, symptom=sym, stopped=stopped, urgency=urg,
                      clues=clues, equipment_mention=mention, corrections=corr, safety_model=saf,
                      safety_category=scat, symptom_stated=stated)


def extract(text: str, reporter: str | None, reported_at: dt.datetime | None, provider: Provider,
            fac: Factory | None = None) -> Extraction:
    fac = fac or load_factory()
    if getattr(provider, "name", None) == "offline":
        # 统计模式（D-012）：不调用模型，只用规则抽取；不记调用、不留请求编号
        ex = validate_and_complete({}, text, reporter, reported_at, fac)
        ex.source = "offline"
        ex.provider, ex.model = "offline", None
        return ex
    msgs = build_messages(text, reporter, reported_at, fac)
    res = provider.chat_json("extract", msgs, purpose="intake.extract", max_tokens=MAX_TOKENS["extract"],
                             mock_fn=lambda: _mock_shape(rules.rule_extract(text, reporter, reported_at, fac)))
    if res.ok and isinstance(res.data, dict):
        ex = validate_and_complete(res.data, text, reporter, reported_at, fac)
        ex.source = "mock" if res.provider == "mock" else "model"
    else:
        ex = validate_and_complete({}, text, reporter, reported_at, fac)
        ex.source = "fallback"
        ex.fallback_reasons.append(res.error_code or "unknown")
        ex.corrections.append(f"模型调用失败（{res.error_code}），确定性回退")
    ex.provider, ex.model = res.provider, res.model
    ex.request_ids.append(res.request_id)
    return ex


def _mock_shape(fb: dict) -> dict:
    """mock 的「模型输出」= 规则抽取：safety 即词表，symptom_stated 即笼统说法判断（D-020）。"""
    return {k: fb[k] for k in ("equipment", "component", "fault_category", "symptom", "stopped", "urgency", "clues",
                               "safety", "safety_category", "symptom_stated")}
