"""模拟核查回报（scene-format.md §9）。

产品派出核查任务后，运行器在模拟器一侧调用 respond()：
1. 以 inconclusive_prob 回报「待定」；
2. 否则若假设按 judging.md 规则命中某个埋入的根因，以 detect_prob（根因级可覆盖）回报「证实」，其余「证伪」；
3. 不命中任何根因，以 false_confirm_prob 回报「证实」（误证实），其余「证伪」。

type=other 的根因在这里只按 key / aliases 匹配（不调判题模型）。随机数由场景种子、假设的归一取值、
派单晚次决定，同一场景同一输入结果可复现。回报文本只说查的结果，不写原因。
"""
from __future__ import annotations

import random

from ..contracts.judge import key_matches, norm_key, structured_match
from ..contracts.models import Scene
from ..factory import Factory, load_factory
from .engine import sub_seed

DEFAULT_PHRASES = {
    "confirmed": [
        "去现场看过了，确实对得上，记录和实物都吻合。",
        "查到了，跟单子上说的情况吻合。",
        "盯了一个班，果然有问题，现场看得出来。",
        "核过了，属实，确实是这么回事。",
    ],
    "refuted": [
        "查过了，没发现问题，一切正常。",
        "看了一圈，对不上，应该不是这个。",
        "现场都正常的，这一条可以排除。",
        "仔细核了，没有异常，跟这个没关系。",
    ],
    "inconclusive": [
        "还没查完，说不好。",
        "看了一下，吃不准，下次再盯一盯。",
        "今天没法确认，先待定。",
        "查了一半，不好说，要再看几天。",
    ],
}


def scene_lots(scene: Scene) -> list[str]:
    return [m.lot for m in scene.materials]


def matching_root_cause(scene: Scene, hyp: dict, fac: Factory | None = None) -> str | None:
    """假设命中的根因 rc_id（核查回报口径：other 只按 key/aliases 匹配）。"""
    fac = fac or load_factory()
    lots = scene_lots(scene)
    for rc in scene.root_causes:
        ans = rc.answer.model_dump()
        r = structured_match(hyp, ans, fac, lots)
        if r == "hit":
            return rc.rc_id
        if r == "needs_llm" and key_matches(hyp.get("cause_key", ""), ans["key"], ans.get("aliases", [])):
            return rc.rc_id
    return None


def respond(scene: Scene, hyp: dict, *, night: int, fac: Factory | None = None, attempt: int = 0) -> dict:
    """返回 {verdict, text, hit_rc}。hit_rc 只给运行器记录，不写进产品数据库。"""
    fac = fac or load_factory()
    v = scene.verification
    scope = ",".join(sorted(fac.expand_scope(hyp.get("scope", {}).get("equipment", []))))
    r = random.Random(sub_seed(scene.seed, "verify", hyp.get("cause_type", ""), norm_key(hyp.get("cause_key", "")),
                               scope, night, attempt))
    hit = matching_root_cause(scene, hyp, fac)
    u_inc, u_main, u_text = r.random(), r.random(), r.random()
    if u_inc < v.inconclusive_prob:
        verdict = "inconclusive"
    elif hit:
        rc = next(x for x in scene.root_causes if x.rc_id == hit)
        p = rc.detect_prob if rc.detect_prob is not None else v.detect_prob
        verdict = "confirmed" if u_main < p else "refuted"
    else:
        verdict = "confirmed" if u_main < v.false_confirm_prob else "refuted"
    pool = (v.phrases or {}).get(verdict) or DEFAULT_PHRASES[verdict]
    text = pool[int(u_text * len(pool)) % len(pool)]
    return {"verdict": verdict, "text": text, "hit_rc": hit}
