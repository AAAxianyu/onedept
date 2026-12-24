"""确定性抽取（模型失败时的回退，也是 mock 的替身函数）。

只用工厂公开的设备别名、部件与故障模式词典、通用关键词；不含任何针对测试样本的特判。
"""
from __future__ import annotations

import datetime as dt
import re

from ..factory import Factory, load_factory
from ..safety import safety

# 部件关键词：按设备类型，取自工厂故障模式词典的通用说法
COMPONENT_KEYWORDS: dict[str, dict[str, list[str]]] = {
    "injection_molding": {
        "heater": ["加热", "料筒温", "温度上不去", "温度报警", "温度往下掉", "加热圈", "温控"],
        "hydraulic": ["液压", "油压", "漏油", "油温", "合模压力", "油缸"],
        "mold": ["模具", "粘模", "顶出", "开模", "合模", "顶针", "模仁"],
        "screw": ["射嘴", "螺杆", "下料", "射不满", "堵料", "料斗"],
        "robot": ["机械手", "取件", "吸盘", "夹爪", "手臂"],
        "electrical": ["跳闸", "电机", "伺服", "电柜", "过载", "保险", "空开"],
        "control": ["屏幕", "程序", "死机", "参数", "触摸屏", "系统"],
        "product": ["缺料", "飞边", "披锋", "气泡", "银纹", "缩水", "发脆", "变形", "产品", "不良", "毛边", "烧焦"],
    },
    "stamping_press": {
        "clutch": ["离合", "制动", "刹车", "停不准"],
        "die": ["模具", "冲头", "毛刺", "崩", "跳屑", "废料", "凸模", "凹模"],
        "feeder": ["送料", "卡料", "料带", "跑偏", "校平"],
        "lube": ["润滑", "缺油", "导轨", "打油", "加油"],
        "guard": ["光栅", "安全回路", "双手按钮", "急停"],
        "slide": ["滑块", "曲轴", "连杆", "飞轮"],
        "product": ["尺寸", "起皱", "开裂", "压痕", "产品", "不良", "变形"],
    },
    "cnc_center": {
        "spindle": ["主轴"],
        "tool": ["断刀", "刀具", "崩刃", "刀库", "换刀", "磨损", "刀片"],
        "coolant": ["冷却液", "切削液", "乳化液"],
        "fixture": ["夹具", "夹紧", "夹不紧", "卡盘"],
        "airblow": ["吹气", "气检", "吹屑", "气密"],
        "control": ["程序", "坐标", "回零", "系统", "报警代码", "数控系统"],
        "product": ["尺寸", "超差", "光洁度", "孔位", "产品", "不良", "毛刺"],
    },
    "welding_robot": {
        "torch": ["送丝", "粘丝", "导电嘴", "焊枪", "喷嘴", "焊丝"],
        "gas": ["气孔", "保护气", "气流量", "二氧化碳", "氩气"],
        "servo": ["伺服", "关节", "本体", "突然停", "电机"],
        "clamp": ["夹具", "气缸", "夹不牢", "定位销"],
        "control": ["轨迹", "示教", "程序", "跑飞"],
        "product": ["焊偏", "虚焊", "焊穿", "焊缝", "产品", "不良", "咬边"],
    },
    "air_compressor": {
        "pressure": ["压力", "加载", "气压", "供气", "压不上"],
        "motor": ["跳闸", "电机", "烫"],
        "oil": ["油温", "跑油", "油气", "机油"],
        "dryer": ["冷干", "有水", "含水", "干燥"],
    },
    "chiller": {
        "cooling": ["水温", "制冷", "高压报警", "冷不下来"],
        "pump": ["水泵", "流量"],
    },
}
STOPPED_YES = ["停了", "停机", "停下", "不转", "趴窝", "罢工", "动不了", "开不起来", "起不来", "停线", "不动了",
               "跳闸", "停产", "趴下"]
STOPPED_NO = ["还能转", "还在跑", "还在生产", "没停", "凑合跑", "带病", "能用", "还能用", "照常生产"]
LOW_HINTS = ["轻微", "小问题", "不影响", "顺便", "有空", "不急", "空了", "外观"]
CLUE_PATTERNS = [
    ("material", r"(这批料|那批料|新料|批次|料袋|来料|换料|[A-Z]{1,5}\d{0,3}-?\d{3,5}[A-Z]?)"),
    ("utility", r"(空压机|气压表|气管|供气|冷却水|冷水机|停电|电压|跳了一下电|灯闪)"),
    ("environment", r"(太热|很热|闷热|天热|太冷|降温|升温|潮湿|返潮|湿度|结露|下雨|灰尘|粉尘)"),
    ("operation", r"(换模|换型|调了参数|改了参数|调参数|保养|加过油|刚修|修完|修过|换了个|开机|首件|交接班)"),
    ("time", r"(夜里|半夜|凌晨|晚上|早上刚|刚开机|下半夜|交班)"),
]


# 笼统说法（D-020）：去掉设备说法、人员称呼和这些词以后什么都不剩，就是「设备清楚但完全没说现象」，要追问现象。
# 只收通用的口头语、催促和笼统描述；「停了」「不动了」「异响」这类具体表现不在其中。
VAGUE_PHRASES = [
    "出了点问题", "出了问题", "有点问题", "有问题", "出问题", "老毛病", "有毛病", "出毛病", "毛病", "不对劲", "不太对",
    "不对", "不太好", "不好了", "不正常", "有情况", "有状况", "出状况", "出情况", "出故障", "有故障", "故障", "坏掉了",
    "坏掉", "坏了", "不行了", "不行", "不好使", "不灵了", "不灵", "作妖", "作怪", "闹脾气", "咋整", "咋弄", "咋回事",
    "怎么回事", "怎么了", "咋了", "啥情况", "什么情况", "有异常", "异常",
    "帮个忙", "帮忙", "麻烦", "过来一下", "过来看看", "过来看下", "过来瞧瞧", "过来", "过去", "来一下", "来一趟", "去一趟", "跑一趟", "看一下", "看一看", "看看", "看下",
    "瞧一下", "瞧瞧", "瞅瞅", "瞅一眼", "处理一下", "处理下", "弄一下", "弄下", "搞一下", "搞下", "修一下", "修下",
    "整一下", "找你", "找个人", "找人", "派个人", "来个人", "抽空", "有空", "赶紧", "赶快", "快点", "马上", "立刻",
    "师傅", "设备员", "报个修", "报修", "登记", "说一下", "跟你说", "我跟你讲", "补充", "不清楚", "不知道", "不晓得",
    "说不清", "有点事", "有事", "有点", "有些", "帮我看", "帮看", "晓得", "那个事", "那事", "瞄一眼", "瞄瞄", "瞄下", "看一眼",
    "上回修的", "上次修的", "上回那个", "上次那个", "又来了", "老样子", "还是那样", "老问题", "那个啥", "又是它", "是它", "那边", "这边", "那块儿", "那块", "这块儿", "这块", "那里", "这里", "那儿", "这儿", "那个", "这个",
    "一下", "一趟",
]
VAGUE_CHARS = set("又还也都就呢吧啊呀哦嘛哈喽了的得地你我他她它们来去过在有是请下快急喂哎诶嗯儿帮")
TYPE_WORDS = ["焊接机器人", "机器人", "加工中心", "冷却水机组", "注塑机", "注塑", "冲压机", "冲床", "冲压", "空压机",
              "气泵", "冷水机", "焊机", "CNC", "cnc", "机床", "机器", "机子", "机台", "设备", "那台", "这台"]
_NUM_EQ = re.compile(r"(?:[0-9]+|[一二三四五六七八九十两]+)\s*(?:号|#)\s*(?:机|设备|那台)?|#")
_PUNCT = re.compile(r"[\s，,。.！!？?；;：:、…—\-~～（）()「」“”\"'0-9A-Za-z]")


def symptom_residual(text: str, fac: Factory) -> str:
    """去掉设备说法、人员称呼、笼统说法与口头语后剩下的文字（D-020）。为空表示没说任何具体现象。"""
    s = text or ""
    words = [a for e in fac.equipment.values() for a in e["aliases"] + [e["name"]]] + TYPE_WORDS
    words += [n for o in fac.data["operators"] for n in o.get("nicknames", [])]
    for w in sorted(set(words), key=len, reverse=True):
        s = s.replace(w, " ")
    s = _NUM_EQ.sub(" ", s)
    s = re.sub(r"\b(?:OP|MT)\d+\b", " ", s)
    for w in sorted(VAGUE_PHRASES, key=len, reverse=True):
        s = s.replace(w, " ")
    s = _PUNCT.sub("", s)
    return "".join(ch for ch in s if ch not in VAGUE_CHARS)


def vague_only(text: str, fac: Factory) -> bool:
    """只说了设备、催人来看、或「坏了」「有问题」这类笼统说法，没有任何具体现象。"""
    return symptom_residual(text, fac) == ""


# 现象的通用说法（D-020）：命中即「说了现象」，模型判 symptom_stated=false 也不追问（保追问精确率）。
PHENOMENON_WORDS = [
    "报警", "报错", "故障码", "代码", "异响", "响", "声音", "噪音", "叫", "漏", "滴", "渗", "冒", "烟", "味", "烫", "热",
    "温度", "压力", "气压", "油压", "水压", "流量", "卡", "堵", "断", "掉", "松", "裂", "崩", "抖", "振", "震", "晃",
    "转", "停", "不动", "动不了", "慢", "快", "跳闸", "不良", "废品", "毛刺", "刺", "气泡", "气孔", "麻点", "缺料",
    "飞边", "粘", "变形", "划痕", "黑点", "发白", "发黑", "缩", "超差", "尺寸", "偏", "歪", "不圆", "不准", "死机",
    "黑屏", "重启", "顿", "打不开", "合不上", "夹不住", "抓不住", "不够", "不凉", "不出", "上不去", "下不来",
    "降不下来", "不连续", "磨损", "坏了一个", "亮", "闪", "跑", "撞", "皱", "压痕", "光洁", "粗糙", "烧", "丢", "穿",
    "银纹", "咔", "哒", "嗒", "空", "不顺", "飞", "溅", "破", "脏", "锈", "臭",
]


def has_symptom_evidence(text: str, fac: Factory) -> bool:
    """去掉设备说法与笼统说法后，剩下的文字里有工厂现象短语、故障大类关键词或通用现象说法。"""
    res = symptom_residual(text, fac)
    if not res:
        return False
    exact = list(STOPPED_YES) + [p for m in fac.modes.values() for p in m.symptom_phrases]
    exact += [k for c in fac.categories.values() for k in c.get("keywords", [])]
    if any(w and w in (text or "") for w in exact):
        return True
    return any(w in res for w in PHENOMENON_WORDS)


def shift_from_time(ts: dt.datetime | None) -> str | None:
    if ts is None:
        return None
    h = ts.hour
    return "C" if h < 8 else ("A" if h < 16 else "B")


def resolve_equipment(text: str, reporter: str | None, fac: Factory, shift: str | None = None) -> tuple[str | None, list[str]]:
    """返回 (设备编号或 None, 候选列表)。别名最长匹配；仅「N号机」时用上报人默认负责的设备消歧。"""
    hits = fac.find_equipment_mentions(text)
    if len(hits) >= 1:
        return hits[0], hits
    m = re.search(r"([0-9一二三四五六七八九两])\s*号(?:机|设备|那台)?", text)
    if m and reporter:
        g = m.group(1)
        num = int(g) if g.isdigit() else {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
                                           "七": 7, "八": 8, "九": 9}[g]
        mine = equipment_of_reporter(reporter, fac, shift)
        cand = [e for e in mine if int(e.split("-")[1]) == num]
        if len(cand) == 1:
            return cand[0], cand
    return None, []


def equipment_of_reporter(reporter: str, fac: Factory, shift: str | None = None) -> list[str]:
    out = []
    for grp in fac.data["default_roster"]["operators"]:
        shifts = [shift] if shift else ["A", "B", "C"]
        if any(grp.get(s) == reporter for s in shifts):
            out += grp["equipment"]
    return out


def guess_component(text: str, equipment: str | None, fac: Factory) -> str | None:
    if not equipment:
        return None
    etype = fac.equipment[equipment]["type"]
    best, best_score = None, 0
    for comp, kws in COMPONENT_KEYWORDS.get(etype, {}).items():
        score = sum(len(k) for k in kws if k in text)
        if score > best_score:
            best, best_score = comp, score
    return best


def guess_category_without_equipment(text: str, fac: Factory) -> str | None:
    best, best_score = None, 0
    for code, c in fac.categories.items():
        score = sum(len(k) for k in c["keywords"] if k in text)
        if score > best_score:
            best, best_score = code, score
    return best


STOPPED_NO_RE = r"(凑合.{0,2}(跑|转|用|干)|还在.{0,2}(跑|转|生产|干)|没停|继续(干|跑|生产)|接着(干|跑))"


def guess_stopped(text: str) -> bool | None:
    if any(k in text for k in STOPPED_NO) or re.search(STOPPED_NO_RE, text):
        return False
    if any(k in text for k in STOPPED_YES):
        return True
    return None


def extract_clues(text: str, fac: Factory) -> list[dict]:
    clues = []
    for kind, pat in CLUE_PATTERNS:
        for m in re.finditer(pat, text):
            clues.append({"kind": kind, "text": m.group(0), "value": m.group(0)})
    for code in fac.find_operator_mentions(text):
        clues.append({"kind": "person", "text": code, "value": code})
    seen, out = set(), []
    for c in clues:
        k = (c["kind"], c["value"])
        if k not in seen:
            seen.add(k)
            out.append(c)
    return out


def symptom_text(text: str, equipment_aliases: list[str]) -> str:
    s = text
    for a in sorted(equipment_aliases, key=len, reverse=True):
        s = s.replace(a, "")
    s = re.sub(r"^[，,。\s]*(喂|那个|跟你说一下|报修一下|麻烦登记一下|设备员|哎|我跟你讲)[，,。\s]*", "", s)
    return s.strip("，,。 ")[:60]


def rule_extract(text: str, reporter: str | None = None, reported_at: dt.datetime | None = None,
                 fac: Factory | None = None) -> dict:
    fac = fac or load_factory()
    shift = shift_from_time(reported_at)
    eq, cands = resolve_equipment(text, reporter, fac, shift)
    comp = guess_component(text, eq, fac)
    cat = None
    if eq and comp:
        mode = fac.mode_for(eq, comp)
        cat = mode.category if mode else None
    if cat is None:
        cat = guess_category_without_equipment(text, fac)
    stopped = guess_stopped(text)
    sres = safety.check(text)
    if sres.hit or stopped:
        urgency = "high"
    elif any(k in text for k in LOW_HINTS):
        urgency = "low"
    else:
        urgency = "medium"
    aliases = fac.equipment[eq]["aliases"] + [fac.equipment[eq]["name"]] if eq else []
    sym = symptom_text(text, aliases)
    cats = safety.contract_categories(sres.categories)
    return {
        "equipment": eq,
        "equipment_candidates": cands,
        "component": comp,
        "fault_category": cat,
        "symptom": sym if (comp or cat or len(sym) >= 2) else "",
        "stopped": stopped,
        "urgency": urgency,
        "clues": extract_clues(text, fac),
        # D-020：规则一侧的安全判断（= 词表）与「说没说现象」；mock 的替身函数也用它们
        "safety": sres.hit,
        "safety_category": cats[0] if cats else None,
        "symptom_stated": not vague_only(text, fac),
    }
