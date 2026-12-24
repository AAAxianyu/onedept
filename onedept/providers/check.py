"""Key 到位当天的连通测试（运行手册第 1 步，D-014 §6）。

    python -m onedept.providers.check --out runs/gateway-check-<日期> [--role extract] [--no-call]

- 回读模型列表：GET {base_url}/models，原样存 `models.json`（不含 Key），并核对 config/models.json 里
  每个角色的模型与回退模型、config/pricing.json 的价目是否都在列表里；
- 1 次最小 chat 调用（默认 extract 角色的模型，提示一句、max_tokens 64，不启用回退），走正常的花费上限，
  记进 gateway 调用日志（白名单字段）；`--no-call` 只回读列表，零花费；
- 调用用 extract 角色的同一套额外请求参数（D-018，关推理），check.json 记下实际发出的参数；对话类角色的
  主模型或回退模型没有配参数的，列在 configured_without_params（只提示，不影响通过）；
- 调用结果记 finish_reason、推理 token 与失败原因（D-017 §2c）：输出写满 max_tokens 被截断记 output_truncated，
  平台余额不足（HTTP 402）记 insufficient_balance，都单独说明，不混成 invalid_output；
- 结果写 `check.json`；不打印、不落盘 Key。退出码：列表齐全且调用成功为 0，否则 1；没配地址或 Key 为 2（不发请求）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

import httpx

from .. import config
from .base import MAX_TOKENS, BudgetExceeded, ProviderError, get_provider
from .pricing import _table as price_table

CST = dt.timezone(dt.timedelta(hours=8))


def run(out: Path, role: str = "extract", no_call: bool = False, transport=None) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(CST)
    run_id = f"gateway-check-{now:%Y%m%d-%H%M%S}"
    p = get_provider("gateway", run_id=run_id, allow_fallback=False, transport=transport)
    models = p.list_models()
    (out / "models.json").write_text(json.dumps(models, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    listed = {m.get("id") for m in models.get("data", []) if isinstance(m, dict)}
    roles = config.ModelRoles.load()
    configured = {f"{r}": m for r, m in roles.models.items()} | {f"{r}（回退）": m for r, m in roles.fallbacks.items()}
    missing = {r: m for r, m in configured.items() if m not in listed}
    priced = set(price_table())
    unpriced = sorted({m for m in configured.values() if m not in priced})
    no_params = sorted({f"{r}：{m}" for r in config.CHAT_ROLES for m in (roles.models.get(r), roles.fallbacks.get(r))
                        if m and not roles.request_params(r, m)})
    call = None
    if not no_call:
        mt = MAX_TOKENS["check"]
        try:
            res = p.chat_json(role, [{"role": "user", "content": '只输出 JSON：{"ok": true}'}], purpose="connectivity_check",
                              max_tokens=mt)
        except BudgetExceeded as e:     # 余额不足（已记日志，带请求编号）或本地花费上限（没发请求）
            res = getattr(e, "result", None)
            if res is None:
                call = {"role": role, "ok": False, "error_code": "budget", "max_tokens": mt,
                        "failure_reason": f"本地花费上限，未发请求：{e}"}
        if call is None:
            call = {"role": role, "model": res.model, "ok": res.ok, "request_id": res.request_id,
                    "latency_ms": res.latency_ms, "prompt_tokens": res.prompt_tokens,
                    "completion_tokens": res.completion_tokens, "cost_cny": res.cost_cny, "error_code": res.error_code,
                    "max_tokens": mt, "timeout_s": roles.timeout_for(role),
                    "request_params": roles.request_params(role, res.model),
                    "finish_reason": res.extra.get("finish_reason"),
                    "reasoning_tokens": res.extra.get("reasoning_tokens"),
                    "reasoning_chars": res.extra.get("reasoning_chars"),
                    "cached_tokens": res.extra.get("cached_tokens"),
                    "failure_reason": None if res.ok else _why(res.error_code, mt)}
    rep = {"checked_at": now.isoformat(timespec="seconds"), "run_id": run_id,
           "base_url": config.env("OPC_GATEWAY_BASE_URL"), "models_listed": len(listed),
           "configured_missing_from_list": missing, "configured_without_price": unpriced,
           "configured_without_params": no_params, "call": call,
           "pass": not missing and (call is None or call["ok"]),
           "note": "models.json 为 Key 到位当天的模型列表原样回读；与 research/evidence/S13（匿名列表）对照后存证"}
    (out / "check.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return rep


def _why(code: str | None, max_tokens: int) -> str:
    return {
        "output_truncated": f"输出写满 max_tokens={max_tokens} 被截断（finish_reason = length；推理 token 也计入上限）",
        "insufficient_balance": "平台余额不足（HTTP 402 insufficient_balance），未重试",
        "content_filtered": "输出被平台内容过滤（finish_reason = content_filter）",
        "invalid_output": "有输出但解析不出 JSON",
    }.get(code or "", f"调用失败：{code}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="AI Gateway 连通测试（运行手册第 1 步）")
    ap.add_argument("--out", required=True)
    ap.add_argument("--role", default="extract")
    ap.add_argument("--no-call", action="store_true", help="只回读模型列表，不发调用（零花费）")
    a = ap.parse_args(argv)
    try:
        rep = run(Path(a.out), a.role, a.no_call)
    except ProviderError as e:          # 没配地址或 Key：不发任何请求
        print(f"[check] 未运行：{e}（{e.code}）", file=sys.stderr)
        return 2
    except httpx.HTTPError as e:        # 模型列表接口不通：只报错误类型与状态，不打印请求头
        code = getattr(getattr(e, "response", None), "status_code", None)
        print(f"[check] 模型列表接口失败：{type(e).__name__}{f' http_{code}' if code else ''}", file=sys.stderr)
        return 1
    print(f"[check] 模型列表 {rep['models_listed']} 个；配置里不在列表的 {rep['configured_missing_from_list'] or '无'}；"
          f"没有价目的 {rep['configured_without_price'] or '无'}；没有附加参数的 {rep['configured_without_params'] or '无'}")
    if rep["call"]:
        c = rep["call"]
        if "model" in c:
            print(f"[check] 调用 {c['model']} → {'成功' if c['ok'] else '失败 ' + str(c['error_code'])}；请求编号 {c['request_id']}；"
                  f"时延 {c['latency_ms']} ms；token {c['prompt_tokens']}+{c['completion_tokens']}"
                  f"（max_tokens {c['max_tokens']}，参数 {json.dumps(c['request_params'], ensure_ascii=False)}，"
                  f"finish_reason {c['finish_reason']}，推理 token {c['reasoning_tokens']}）；"
                  f"花费 {c['cost_cny']} 元")
        if c.get("failure_reason"):
            print(f"[check] 失败原因：{c['failure_reason']}")
    print(f"[check] {'通过' if rep['pass'] else '不通过'} → {a.out}/check.json、models.json")
    return 0 if rep["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
