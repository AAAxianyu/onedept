"""mock provider：不联网，调用确定性替身函数；结果与日志均标 provider=mock，花费记 0。

mock 结果只证明流程可用，不作材料（开发文档 §3.1）。
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Callable

from .base import CallResult, Provider


def _rid(payload: str) -> str:
    return "mock-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _approx_tokens(s: str) -> int:
    return max(1, int(len(s) * 0.7))


class MockProvider(Provider):
    name = "mock"

    def _run(self, role: str, purpose: str, mock_fn: Callable[[], Any], prompt_len_src: str) -> CallResult:
        t0 = time.perf_counter()
        model = self.roles.model_for(role)
        try:
            data = mock_fn()
            ok, err = True, None
        except Exception as e:  # 替身函数失败也按调用失败处理，走调用方的回退
            data, ok, err = None, False, type(e).__name__
        out = json.dumps(data, ensure_ascii=False, default=str) if data is not None else ""
        res = CallResult(ok=ok, provider="mock", model=model, request_id=_rid(purpose + prompt_len_src + out),
                         data=data, text=out, prompt_tokens=_approx_tokens(prompt_len_src),
                         completion_tokens=_approx_tokens(out), cost_cny=0.0,
                         latency_ms=int((time.perf_counter() - t0) * 1000), error_code=err)
        self._log(res, role, purpose, "ok" if ok else "error")
        return res

    def chat_json(self, role, messages, *, purpose, mock_fn, max_tokens=800, temperature=0.0) -> CallResult:
        src = "".join(m.get("content", "") for m in messages)
        return self._run(role, purpose, mock_fn, src)

    def embed(self, texts, *, purpose, mock_fn) -> CallResult:
        return self._run("embed", purpose, mock_fn, "".join(texts))

    def rerank(self, query, docs, *, purpose, mock_fn) -> CallResult:
        return self._run("rerank", purpose, mock_fn, query + "".join(docs))

    def transcribe(self, audio, filename, *, purpose, mock_fn) -> CallResult:
        # 按音频内容哈希匹配（不按文件名）：替身函数拿到的是内容哈希
        return self._run("asr", purpose, mock_fn, hashlib.sha256(audio).hexdigest())
