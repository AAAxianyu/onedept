"""Provider 接口：gateway、mock、offline 三种实现同一接口（offline = 统计模式，不调用模型、不记日志，见 offline.py）。

调用方传入 role（决定模型 ID）与 purpose（日志里的用途标签）。mock 不生成「模型输出」：
它调用调用方给的确定性替身函数（mock_fn），并把结果明确标为 provider=mock，日志写 calls-mock.jsonl。
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .. import config
from . import calllog


class BudgetExceeded(RuntimeError):
    pass


BALANCE_REASON = "平台余额不足"
# 平台表示「没钱了」的错误码：HTTP 402 一律算；其他状态码时看响应体 error.code / error.type（D-017 §2b）
BALANCE_CODES = {"insufficient_balance", "insufficient_quota"}


class InsufficientBalance(BudgetExceeded):
    """平台余额不足（HTTP 402 / insufficient_balance）：不重试、不回退，整次运行立即中止（D-017 §2b）。

    继承 BudgetExceeded，所以产品入口、E1、E2、卡组构建都按花费上限同样处理，只是中止原因写「平台余额不足」。
    result 是被拒那次调用的 CallResult（已写进调用日志），便于连通测试报出请求编号。"""

    def __init__(self, msg: str, result: "CallResult | None" = None):
        super().__init__(msg)
        self.result = result


def abort_reason(e: BaseException) -> str:
    """中止原因的统一写法：余额不足写「平台余额不足」，本地花费上限写「花费上限：…」。"""
    return BALANCE_REASON if isinstance(e, InsufficientBalance) else f"花费上限：{e}"


# 各角色输出 token 上限（D-017 §2c）。开发场景 mock 干跑里各角色输出的最大估算值（字符 × 0.7）：
# extract 197、detective 1153、baseline_b2 910；这里至少留 2.5 倍，并给推理型输出（推理 token 计入上限）留出空间。
# 不计费的上限：模型写完就停，实际花费按实际 token 算；预估只用于花费上限的事前核对。
# B2 与侦探同一模型、同一上限，对照公平。
MAX_TOKENS = {
    "extract": 1024,
    "verify_parse": 512,
    "detective": 3072,
    "baseline_b2": 3072,
    "judge": 512,
    "check": 64,
}


class ProviderError(RuntimeError):
    def __init__(self, code: str, msg: str = ""):
        super().__init__(msg or code)
        self.code = code


@dataclass
class CallResult:
    ok: bool
    provider: str
    model: str
    request_id: str
    data: Any = None
    text: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_cny: float = 0.0
    latency_ms: int = 0
    fallback_from: str | None = None
    error_code: str | None = None
    extra: dict = field(default_factory=dict)

    def public(self) -> dict:
        """可展示给界面的字段（与日志白名单一致，不含正文）。"""
        return {"provider": self.provider, "model": self.model, "request_id": self.request_id, "ok": self.ok,
                "prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
                "cost_cny": self.cost_cny, "latency_ms": self.latency_ms, "fallback_from": self.fallback_from,
                "error_code": self.error_code}


THINK_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.S | re.I)


def strip_reasoning(text: str) -> str:
    """去掉推理型模型写在正文里的 <think>…</think>（D-017 §2c）；没闭合的 <think> 说明推理被截断，整段丢掉。"""
    t = THINK_RE.sub("", text or "")
    m = re.search(r"<think(?:ing)?>", t, re.I)
    if m:
        t = t[:m.start()]
    return t.strip()


def message_text(message: Any) -> tuple[str | None, int]:
    """OpenAI 兼容响应里 choices[0].message 的正文与推理文字长度。

    正文可能是字符串、分段列表（[{"type": "text", "text": …}]）或 None；推理文字可能在 reasoning_content /
    reasoning 字段里，只记长度，不当作答案解析。"""
    if not isinstance(message, dict):
        return None, 0
    c = message.get("content")
    if isinstance(c, list):
        c = "".join(p.get("text") or "" for p in c if isinstance(p, dict) and p.get("type", "text") == "text")
    r = message.get("reasoning_content") or message.get("reasoning") or ""
    return (c if isinstance(c, str) else None), (len(r) if isinstance(r, str) else 0)


def parse_json_text(text: str) -> Any:
    """从模型输出里取 JSON（容忍 <think> 推理段、```json 围栏与前后杂字）。失败抛 ValueError。"""
    if text is None:
        raise ValueError("empty")
    t = strip_reasoning(text)
    if not t:
        raise ValueError("empty")
    m = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if m:
        t = m.group(1).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    for open_, close in (("{", "}"), ("[", "]")):
        i, j = t.find(open_), t.rfind(close)
        if 0 <= i < j:
            try:
                return json.loads(t[i:j + 1])
            except json.JSONDecodeError:
                continue
    raise ValueError("no json")


class Provider:
    name = "base"

    def __init__(self, roles: config.ModelRoles | None = None, run_id: str | None = None,
                 allow_fallback: bool = True):
        self.roles = roles or config.ModelRoles.load()
        self.run_id = run_id or f"adhoc-{uuid.uuid4().hex[:8]}"
        self.allow_fallback = allow_fallback

    # 子类实现
    def chat_json(self, role: str, messages: list[dict], *, purpose: str, mock_fn: Callable[[], Any],
                  max_tokens: int = 800, temperature: float = 0.0) -> CallResult:
        raise NotImplementedError

    def embed(self, texts: list[str], *, purpose: str, mock_fn: Callable[[], Any]) -> CallResult:
        raise NotImplementedError

    def rerank(self, query: str, docs: list[str], *, purpose: str, mock_fn: Callable[[], Any]) -> CallResult:
        raise NotImplementedError

    def transcribe(self, audio: bytes, filename: str, *, purpose: str, mock_fn: Callable[[], Any]) -> CallResult:
        raise NotImplementedError

    def _log(self, res: CallResult, role: str, purpose: str, status: str, attempt: int = 1) -> None:
        calllog.write({
            "provider": self.name, "run_id": self.run_id, "role": role, "purpose": purpose, "model": res.model,
            "status": status, "request_id": res.request_id, "latency_ms": res.latency_ms,
            "prompt_tokens": res.prompt_tokens, "completion_tokens": res.completion_tokens,
            "cost_cny": res.cost_cny, "fallback_from": res.fallback_from, "error_code": res.error_code,
            "attempt": attempt,
        })


def get_provider(name: str | None = None, *, run_id: str | None = None, allow_fallback: bool = True,
                 transport=None) -> Provider:
    name = (name or config.provider_name()).lower()
    if name == "mock":
        from .mock import MockProvider
        return MockProvider(run_id=run_id, allow_fallback=allow_fallback)
    if name == "gateway":
        from .gateway import GatewayProvider
        return GatewayProvider(run_id=run_id, allow_fallback=allow_fallback, transport=transport)
    if name == "offline":
        from .offline import OfflineProvider
        return OfflineProvider(run_id=run_id, allow_fallback=allow_fallback)
    raise ValueError(f"未知 provider: {name}")
