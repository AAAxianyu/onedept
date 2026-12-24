"""gateway provider：经 OpenCSG AI Gateway（OpenAI 兼容）调用平台模型（平台指向以主办方通知为准）。

- base_url、Key、模型 ID 全部走配置；Key 只从 dev/.env.local 或进程环境读，不进日志。
- 重试：超时、408、5xx 最多重试 2 次（间隔 0.8、1.6 秒）；429（限流）最多重试 3 次，分别等 2 / 5 / 10 秒，
  响应带 Retry-After 时按它等（最多 60 秒）（D-021）；可选同角色回退模型（正式运行关闭回退）。
- 余额不足（HTTP 402，或响应体 error.code / error.type 为 insufficient_balance）：记一行调用日志后抛
  InsufficientBalance，不重试、不回退，由上层把整次运行中止（D-017 §2b）。
- 单次请求超时按角色取 config/models.json 的 timeouts_s（D-019：extract / verify_parse 30 秒，detective 90 秒，
  baseline_b2 120 秒，judge 60 秒），回退模型沿用同一角色的超时；构造参数 timeout 只用于 GET /models。
- 额外请求参数（D-018）：按角色与实际发出的模型取 config/models.json 的 request_params（glm 关推理用
  thinking.type = disabled，qwen 用 enable_thinking = false），回退模型带它自己的参数。
- 输出解析（D-017 §2c）：记录 finish_reason 与推理 token；finish_reason = length 时记 output_truncated，
  不当成 invalid_output；正文里的 <think> 推理段与 ```json 围栏都会剥掉。
- 花费上限两级：单次运行（run_id）与累计（calls-gateway.jsonl 全部行），超限拒绝启动/拒绝调用。
- 嵌入、重排的接口形态按 OpenAI 兼容形态实现（实测不符时只改这里）。
- 转写（D-027）：平台的 /audio/transcriptions 对 qwen3-asr-flash 返回 model_not_found，改走 /chat/completions，
  音频以 base64 data URL 放进 input_audio；文本取 choices[0].message.content；花费按 usage.seconds × 价目，
  没有 seconds 时按 wav 头算时长，再没有按字节数估计（extra 里记 cost_basis）。不带 request_params。
"""
from __future__ import annotations

import base64
import datetime as dt
import io
import re
import time
import uuid
import wave
from typing import Any, Callable

import httpx

from .. import config
from . import calllog, pricing
from .base import (BALANCE_CODES, BudgetExceeded, CallResult, InsufficientBalance, Provider, ProviderError,
                   message_text, parse_json_text)

RETRY_STATUS = {408, 429, 500, 502, 503, 504}
OTHER_RETRIES = 2                          # 超时、408、5xx：最多重试 2 次
RATE_LIMIT_BACKOFF_S = (2.0, 5.0, 10.0)    # D-021：429 的第 1、2、3 次重试前分别等这么久
RETRY_AFTER_MAX_S = 60.0                   # Retry-After 给得再长也最多等 60 秒


class Budget:
    def __init__(self, run_id: str, run_cap: float, total_cap: float):
        self.run_id, self.run_cap, self.total_cap = run_id, run_cap, total_cap

    def spent(self) -> tuple[float, float]:
        return calllog.total_cost("gateway", self.run_id), calllog.total_cost("gateway")

    def check_start(self) -> None:
        _, total = self.spent()
        if total >= self.total_cap:
            raise BudgetExceeded(f"累计花费 {total:.4f} 元已达上限 {self.total_cap} 元，拒绝启动")

    def check_call(self, est: float) -> None:
        run, total = self.spent()
        if run + est > self.run_cap:
            raise BudgetExceeded(f"本次运行预计花费将超过 {self.run_cap} 元（已用 {run:.4f}）")
        if total + est > self.total_cap:
            raise BudgetExceeded(f"累计花费预计将超过 {self.total_cap} 元（已用 {total:.4f}）")


class GatewayProvider(Provider):
    name = "gateway"

    def __init__(self, run_id=None, allow_fallback=True, transport=None, timeout: float = 30.0):
        super().__init__(run_id=run_id, allow_fallback=allow_fallback)
        self.base_url = (config.env("OPC_GATEWAY_BASE_URL") or "").rstrip("/")
        key = config.env("OPC_GATEWAY_API_KEY") or ""
        if not self.base_url:
            raise ProviderError("no_base_url", "未配置 OPC_GATEWAY_BASE_URL")
        if not key:
            raise ProviderError("no_key", "未配置 OPC_GATEWAY_API_KEY（只放 dev/.env.local）")
        run_cap, total_cap = config.budget_caps()
        self.budget = Budget(self.run_id, run_cap, total_cap)
        self.budget.check_start()
        self._client = httpx.Client(base_url=self.base_url, timeout=timeout, transport=transport,
                                    headers={"Authorization": f"Bearer {key}"})
        del key

    # ---------------- 底层 ----------------
    def _post(self, path: str, *, timeout: float, json_body=None, files=None, data=None
              ) -> tuple[httpx.Response | None, int, str | None]:
        """返回 (响应, 时延毫秒, 错误代码)。timeout 为这次请求的超时秒数（按角色取，D-019）。"""
        t0 = time.perf_counter()
        try:
            r = self._client.post(path, json=json_body, files=files, data=data, timeout=timeout)
        except httpx.TimeoutException:
            return None, int((time.perf_counter() - t0) * 1000), "timeout"
        except httpx.HTTPError as e:
            return None, int((time.perf_counter() - t0) * 1000), type(e).__name__
        lat = int((time.perf_counter() - t0) * 1000)
        if r.status_code >= 400:
            return r, lat, _error_code(r)
        return r, lat, None

    def _request_id(self, r: httpx.Response | None, body: dict | None) -> str:
        if body and isinstance(body, dict) and body.get("id"):
            return str(body["id"])[:64]
        if r is not None:
            for h in ("x-request-id", "x-oneapi-request-id", "request-id"):
                if r.headers.get(h):
                    return r.headers[h][:64]
        return "local-" + uuid.uuid4().hex[:12]

    def _with_retries(self, role: str, purpose: str, model: str, est_cost: float,
                      do: Callable[[str], tuple[CallResult, str]]) -> CallResult:
        """do(model) -> (结果, 状态)。超时、408、5xx 重试 2 次；429 重试 3 次（2 / 5 / 10 秒或按 Retry-After）；
        失败后按需回退到同角色回退模型。每次等待记在结果的 extra["retry_waits_s"]。"""
        models = [model]
        fb = self.roles.fallbacks.get(role)
        if self.allow_fallback and fb and fb != model:
            models.append(fb)
        last: CallResult | None = None
        waits: list[float] = []
        for mi, m in enumerate(models):
            attempt = 0
            while True:
                attempt += 1
                try:
                    self.budget.check_call(est_cost)
                except BudgetExceeded:
                    res = CallResult(ok=False, provider="gateway", model=m, request_id="local-refused-" + uuid.uuid4().hex[:8],
                                     error_code="budget")
                    self._log(res, role, purpose, "budget_refused", attempt)
                    raise
                res, status = do(m)
                if mi > 0:
                    res.fallback_from = model
                self._log(res, role, purpose, status, attempt)
                if res.error_code == "insufficient_balance":     # 换模型、重试都没用：整次运行中止
                    raise InsufficientBalance(f"{m} 返回余额不足（insufficient_balance），不重试、不回退", result=res)
                if res.ok:
                    res.extra["retry_waits_s"] = waits
                    return res
                last = res
                wait = _retry_wait(res, attempt)
                if wait is None:
                    break
                waits.append(wait)
                time.sleep(wait)
        assert last is not None
        last.extra["retry_waits_s"] = waits
        return last

    def list_models(self) -> dict:
        """GET /models（运行手册第 1 步回读模型列表存证用；不计费、不写调用日志）。"""
        r = self._client.get("/models")
        r.raise_for_status()
        return r.json()

    # ---------------- 接口 ----------------
    def chat_json(self, role, messages, *, purpose, mock_fn=None, max_tokens=800, temperature=0.0) -> CallResult:
        model = self.roles.model_for(role)
        prompt_chars = sum(len(m.get("content", "")) for m in messages)
        pi, po = pricing.token_prices(model)
        est = (prompt_chars * 1.0) / 1e6 * pi + max_tokens / 1e6 * po
        tmo = self.roles.timeout_for(role)

        def do(m: str):
            params = self.roles.request_params(role, m)
            body = {"model": m, "messages": messages, "temperature": temperature, "max_tokens": max_tokens,
                    "response_format": {"type": "json_object"}, **params}
            r, lat, err = self._post("/chat/completions", json_body=body, timeout=tmo)
            if err == "http_400":  # 部分模型不支持 response_format，去掉再试一次
                body.pop("response_format")
                r, lat2, err = self._post("/chat/completions", json_body=body, timeout=tmo)
                lat += lat2
            js = None
            if r is not None and not err:
                try:
                    js = r.json()
                except ValueError:
                    err = "bad_json_envelope"
                if js is not None and not isinstance(js, dict):
                    js, err = None, "bad_json_envelope"
            res = CallResult(ok=False, provider="gateway", model=m, request_id=self._request_id(r, js), latency_ms=lat,
                             error_code=err)
            res.extra["timeout_s"] = tmo
            if err:
                res.extra["retry_after_s"] = _retry_after(r)
                return res, "timeout" if err == "timeout" else "error"
            usage = js.get("usage") or {}
            res.prompt_tokens = int(usage.get("prompt_tokens") or 0)
            res.completion_tokens = int(usage.get("completion_tokens") or 0)
            res.cost_cny = pricing.token_cost(m, res.prompt_tokens, res.completion_tokens)
            details = usage.get("completion_tokens_details") or {}
            rt = (details.get("reasoning_tokens") if isinstance(details, dict) else None) or usage.get("reasoning_tokens")
            pdet = usage.get("prompt_tokens_details") or {}
            cached = pdet.get("cached_tokens") if isinstance(pdet, dict) else None
            choices = js.get("choices")
            choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
            fr = choice.get("finish_reason")
            text, reasoning_chars = message_text(choice.get("message"))
            res.text = text
            res.extra.update(finish_reason=fr, reasoning_tokens=int(rt or 0), reasoning_chars=reasoning_chars,
                             cached_tokens=int(cached or 0), max_tokens=max_tokens, request_params=params)
            if fr == "length":              # 输出写到 max_tokens 被截断（推理 token 也计入）：单独报，不混进 invalid_output
                res.error_code = "output_truncated"
                return res, "invalid_output"
            if fr == "content_filter":
                res.error_code = "content_filtered"
                return res, "invalid_output"
            try:
                res.data = parse_json_text(text)
                res.ok = True
                return res, "ok"
            except ValueError:
                res.error_code = "invalid_output"
                return res, "invalid_output"

        return self._with_retries(role, purpose, model, est, do)

    def embed(self, texts, *, purpose, mock_fn=None) -> CallResult:
        model = self.roles.model_for("embed")
        pi, _ = pricing.token_prices(model)
        est = sum(len(t) for t in texts) / 1e6 * pi

        def do(m: str):
            r, lat, err = self._post("/embeddings", json_body={"model": m, "input": texts},
                                     timeout=self.roles.timeout_for("embed"))
            js = r.json() if (r is not None and not err) else None
            res = CallResult(ok=False, provider="gateway", model=m, request_id=self._request_id(r, js), latency_ms=lat,
                             error_code=err)
            if err:
                res.extra["retry_after_s"] = _retry_after(r)
                return res, "timeout" if err == "timeout" else "error"
            usage = js.get("usage") or {}
            res.prompt_tokens = int(usage.get("prompt_tokens") or usage.get("total_tokens") or 0)
            res.cost_cny = pricing.token_cost(m, res.prompt_tokens, 0)
            try:
                res.data = [d["embedding"] for d in sorted(js["data"], key=lambda d: d.get("index", 0))]
                res.ok = True
                return res, "ok"
            except (KeyError, TypeError):
                res.error_code = "invalid_output"
                return res, "invalid_output"

        return self._with_retries("embed", purpose, model, est, do)

    def rerank(self, query, docs, *, purpose, mock_fn=None) -> CallResult:
        model = self.roles.model_for("rerank")
        pi, _ = pricing.token_prices(model)
        est = (len(query) * len(docs) + sum(len(d) for d in docs)) / 1e6 * pi

        def do(m: str):
            r, lat, err = self._post("/rerank", timeout=self.roles.timeout_for("rerank"),
                                     json_body={"model": m, "query": query, "documents": docs, "top_n": len(docs)})
            js = r.json() if (r is not None and not err) else None
            res = CallResult(ok=False, provider="gateway", model=m, request_id=self._request_id(r, js), latency_ms=lat,
                             error_code=err)
            if err:
                res.extra["retry_after_s"] = _retry_after(r)
                return res, "timeout" if err == "timeout" else "error"
            usage = js.get("usage") or {}
            res.prompt_tokens = int(usage.get("total_tokens") or usage.get("prompt_tokens") or 0)
            res.cost_cny = pricing.token_cost(m, res.prompt_tokens, 0)
            try:
                items = js.get("results") or js.get("data")
                res.data = [(int(x["index"]), float(x.get("relevance_score", x.get("score")))) for x in items]
                res.ok = True
                return res, "ok"
            except (KeyError, TypeError, ValueError):
                res.error_code = "invalid_output"
                return res, "invalid_output"

        return self._with_retries("rerank", purpose, model, est, do)

    def transcribe(self, audio, filename, *, purpose, mock_fn=None) -> CallResult:
        """语音转写（D-027）：走 /chat/completions，音频放在 input_audio 里；/audio/transcriptions 不再使用。"""
        model = self.roles.model_for("asr")
        fmt, mime, fmt_src = audio_format(audio, filename, mp4_format=mp4_format())
        wav_secs = _wav_seconds(audio) if fmt == "wav" else None
        est_secs = wav_secs if wav_secs is not None else _estimate_seconds(audio)
        est = pricing.asr_cost(model, est_secs)
        data_url = f"data:{mime};base64," + base64.b64encode(audio).decode("ascii")
        tmo = self.roles.timeout_for("asr")

        def do(m: str):
            body = {"model": m, "stream": False, "messages": [{"role": "user", "content": [
                {"type": "input_audio", "input_audio": {"data": data_url, "format": fmt}}]}]}
            r, lat, err = self._post("/chat/completions", json_body=body, timeout=tmo)
            js = None
            if r is not None and not err:
                try:
                    js = r.json()
                except ValueError:
                    err = "bad_json_envelope"
                if js is not None and not isinstance(js, dict):
                    js, err = None, "bad_json_envelope"
            res = CallResult(ok=False, provider="gateway", model=m, request_id=self._request_id(r, js), latency_ms=lat,
                             error_code=err)
            res.extra.update(timeout_s=tmo, audio_format=fmt, audio_format_source=fmt_src, audio_bytes=len(audio))
            if err:
                res.extra["retry_after_s"] = _retry_after(r)
                return res, "timeout" if err == "timeout" else "error"
            usage = js.get("usage") if isinstance(js.get("usage"), dict) else {}
            res.prompt_tokens = _int(usage.get("prompt_tokens"))
            res.completion_tokens = _int(usage.get("completion_tokens"))
            secs = _num(usage.get("seconds"))
            if secs is not None:
                basis = "usage_seconds"
            elif wav_secs is not None:
                secs, basis = wav_secs, "wav_header"
            else:
                secs, basis = est_secs, "estimate_bytes"
            res.cost_cny = pricing.asr_cost(m, secs)
            res.extra.update(audio_seconds=secs, cost_basis=basis)
            choices = js.get("choices")
            choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
            res.extra["finish_reason"] = choice.get("finish_reason")
            text, _ = message_text(choice.get("message"))
            text = (text or "").strip()
            if not text:
                res.error_code = "invalid_output"
                return res, "invalid_output"
            res.text = res.data = text
            res.ok = True
            return res, "ok"

        return self._with_retries("asr", purpose, model, est, do)


# 音频格式（D-027、Q-047）：先看内容开头的特征字节，再看文件名后缀；后缀不认识就按后缀原样透传，由平台决定收不收；
# 没有后缀按 wav。mp4 容器（ISO 媒体，Safari 录音、iOS 录音机）填 m4a 还是 mp4 由 OPC_ASR_MP4_FORMAT 定，缺省 m4a。
AUDIO_MIME = {"wav": "audio/wav", "mp3": "audio/mpeg", "m4a": "audio/mp4", "mp4": "audio/mp4", "webm": "audio/webm",
              "ogg": "audio/ogg", "aac": "audio/aac", "amr": "audio/amr", "3gp": "audio/3gpp"}
AUDIO_EXT = {".wav": "wav", ".wave": "wav", ".mp3": "mp3", ".m4a": "MP4", ".mp4": "MP4", ".webm": "webm", ".weba": "webm",
             ".ogg": "ogg", ".oga": "ogg", ".opus": "ogg", ".aac": "aac", ".amr": "amr", ".3gp": "3gp"}
MP4_FORMATS = ("m4a", "mp4")
EST_BYTES_PER_SECOND = 2000.0   # 判断不了时长时按 16 kbps 估计（压缩音频通常码率更高，估计偏多，不会少算）


def mp4_format() -> str:
    v = (config.env("OPC_ASR_MP4_FORMAT", "m4a") or "m4a").strip().lower()
    return v if v in MP4_FORMATS else "m4a"


def audio_format(audio: bytes, filename: str | None, *, mp4_format: str = "m4a") -> tuple[str, str, str]:
    """返回 (format, mime, 依据)。依据为 content / filename / passthrough / default。"""
    mp4 = mp4_format if mp4_format in MP4_FORMATS else "m4a"
    head = audio[:16]
    fmt = None
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        fmt = "wav"
    elif head[:4] == b"\x1a\x45\xdf\xa3":           # EBML：webm / matroska
        fmt = "webm"
    elif head[4:8] == b"ftyp":                        # ISO 媒体：3gp 单列，其余按 mp4 容器
        fmt = "3gp" if head[8:11] in (b"3gp", b"3g2") else mp4
    elif head[:4] == b"OggS":
        fmt = "ogg"
    elif head[:5] == b"#!AMR":
        fmt = "amr"
    elif head[:3] == b"ID3":
        fmt = "mp3"
    elif len(head) > 1 and head[0] == 0xFF and (head[1] & 0xF6) == 0xF0:   # ADTS 帧头（layer 位为 00）：裸 AAC
        fmt = "aac"
    elif len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0 and (head[1] & 0x06):   # MPEG 音频帧头
        fmt = "mp3"
    if fmt:
        return fmt, AUDIO_MIME[fmt], "content"
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if filename and "." in filename else ""
    if ext in AUDIO_EXT:
        fmt = mp4 if AUDIO_EXT[ext] == "MP4" else AUDIO_EXT[ext]
        return fmt, AUDIO_MIME[fmt], "filename"
    if re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
        return ext[1:], f"audio/{ext[1:]}", "passthrough"
    return "wav", AUDIO_MIME["wav"], "default"


def _estimate_seconds(audio: bytes) -> float:
    return max(1.0, len(audio) / EST_BYTES_PER_SECOND)


def _num(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if v >= 0 else None
    if isinstance(v, str):
        try:
            f = float(v)
        except ValueError:
            return None
        return f if f >= 0 else None
    return None


def _int(v) -> int:
    n = _num(v)
    return int(n) if n is not None else 0

def _retry_after(r: httpx.Response | None) -> float | None:
    """响应头 Retry-After：秒数或 HTTP 日期；没有或解析不了时为 None。"""
    if r is None:
        return None
    v = (r.headers.get("retry-after") or "").strip()
    if not v:
        return None
    try:
        return max(0.0, float(v))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(v)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return max(0.0, (when - dt.datetime.now(dt.timezone.utc)).total_seconds())


def _retry_wait(res: CallResult, attempt: int) -> float | None:
    """第 attempt 次调用失败后要等多久再试；None 表示不再重试。"""
    code = res.error_code or ""
    if code == "http_429":
        if attempt > len(RATE_LIMIT_BACKOFF_S):
            return None
        ra = res.extra.get("retry_after_s")
        return min(float(ra), RETRY_AFTER_MAX_S) if ra is not None else RATE_LIMIT_BACKOFF_S[attempt - 1]
    retryable = code == "timeout" or (code.startswith("http_") and code[5:].isdigit() and int(code[5:]) in RETRY_STATUS)
    if not retryable or attempt > OTHER_RETRIES:
        return None
    return min(4.0, 0.8 * attempt)


def _error_code(r: httpx.Response) -> str:
    """HTTP 错误的短代码：402 与响应体里的余额不足代码统一记 insufficient_balance，其余记 http_<状态码>。"""
    if r.status_code == 402:
        return "insufficient_balance"
    try:
        body = r.json()
    except ValueError:
        body = None
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict) and any(isinstance(err.get(k), str) and err[k] in BALANCE_CODES for k in ("code", "type")):
        return "insufficient_balance"
    return f"http_{r.status_code}"


def _wav_seconds(audio: bytes) -> float | None:
    try:
        with wave.open(io.BytesIO(audio)) as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:
        return None
