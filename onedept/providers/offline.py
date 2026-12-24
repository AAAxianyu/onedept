"""offline provider（D-012「统计模式」）：不接任何模型，也不写任何调用记录。

与 mock 不同：mock 调用确定性替身并按 provider=mock 记日志（流程演示，数字不作材料）；
offline 是 Key 迟迟不到位时的备用路线——
- 上报抽取：只用规则抽取（确定性回退），来源记 offline；
- 侦探：走 B3 路径（代码统计出候选，代码直接成假设，不经模型）；
- B2（整段交给模型）：不运行。运行器（E2、卡组）直接不排 B2，记 skipped_systems = {"b2": "需平台模型，未运行"}；
  直接请求 B2 时抛 ModelRequired（接口回 409）。夜间记录契约（nightrecord/1，冻结）不加新状态；
- 核查回报解析：只用规则判定建议；
- 调用日志：一条都不写（`_log` 直接拒绝），界面徽标写「统计模式 · 未接平台模型」。
统计模式在开发场景上的结果可进备用材料，须标「合成场景、未接平台模型」；mock 卡组与数字仍不进材料。
"""
from __future__ import annotations

from typing import Any, Callable

from .base import CallResult, Provider

OFFLINE_BADGE = "统计模式 · 未接平台模型"
OFFLINE_NOTE = "统计模式：未接平台模型，所有环节用确定性规则与统计（不产生任何模型调用）"
B2_SKIPPED = "需平台模型，未运行"


class ModelRequired(RuntimeError):
    """统计模式下请求了只能靠模型完成的环节（B2）。"""


def is_offline(provider: Any) -> bool:
    """provider 本身或其包装（E2 的抽取缓存包装有 .inner）是 offline。"""
    return getattr(getattr(provider, "inner", provider), "name", None) == "offline"


class OfflineProvider(Provider):
    name = "offline"

    def _none(self, role: str) -> CallResult:
        # 不调用替身函数、不记日志：调用方见 is_offline() 应当根本不走到这里，走到了也只返回「未调用」
        return CallResult(ok=False, provider="offline", model="", request_id="", error_code="offline")

    def chat_json(self, role: str, messages: list[dict], *, purpose: str, mock_fn: Callable[[], Any],
                  max_tokens: int = 800, temperature: float = 0.0) -> CallResult:
        return self._none(role)

    def embed(self, texts, *, purpose, mock_fn) -> CallResult:
        return self._none("embed")

    def rerank(self, query, docs, *, purpose, mock_fn) -> CallResult:
        return self._none("rerank")

    def transcribe(self, audio, filename, *, purpose, mock_fn) -> CallResult:
        return self._none("asr")

    def _log(self, res, role, purpose, status, attempt=1) -> None:  # noqa: D401
        raise RuntimeError("offline provider 不写调用记录")
