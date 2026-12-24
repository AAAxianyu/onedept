"""按平台价目折算费用（元）。价目来自 config/pricing.json（AI Gateway 模型列表存证）。"""
from __future__ import annotations

import datetime as dt
from functools import lru_cache

from ..config import CONFIG_DIR, load_json

CST = dt.timezone(dt.timedelta(hours=8))


@lru_cache(maxsize=1)
def _table() -> dict:
    return load_json(CONFIG_DIR / "pricing.json")["models"]


def _in_window(now: dt.datetime, start: str, end: str) -> bool:
    hm = now.astimezone(CST).strftime("%H:%M")
    if start <= end:
        return start <= hm < end
    return hm >= start or hm < end  # 跨午夜


def token_prices(model: str, now: dt.datetime | None = None) -> tuple[float, float]:
    """(输入 元/百万token, 输出 元/百万token)；未知模型按 0 计并由调用方标注。"""
    e = _table().get(model)
    if not e or "input_per_m" not in e:
        return 0.0, 0.0
    now = now or dt.datetime.now(CST)
    for tp in e.get("time_prices", []):
        if _in_window(now, tp["start"], tp["end"]):
            return float(tp["input_per_m"]), float(tp["output_per_m"])
    return float(e["input_per_m"]), float(e["output_per_m"])


def known(model: str) -> bool:
    return model in _table()


def token_cost(model: str, prompt_tokens: int, completion_tokens: int, now: dt.datetime | None = None) -> float:
    pi, po = token_prices(model, now)
    return round(prompt_tokens / 1e6 * pi + completion_tokens / 1e6 * po, 8)


def asr_cost(model: str, seconds: float) -> float:
    e = _table().get(model) or {}
    return round(float(e.get("per_1000_seconds", 0.0)) * seconds / 1000.0, 8)
