"""运行配置：路径、环境变量（.env.local）、模型角色与价目。

Key 只从 dev/.env.local 或进程环境读取，绝不写入日志或导出文件。
"""
from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

DEV_DIR = Path(__file__).resolve().parent.parent
CONTRACTS_DIR = DEV_DIR / "contracts"
CONFIG_DIR = DEV_DIR / "config"
DATA_DIR = Path(os.environ.get("OPC_DATA_DIR", DEV_DIR / "data"))


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def env_file() -> Path:
    """配置文件：默认 dev/.env.local；在代码冻结快照里运行时用 OPC_ENV_FILE 指回 dev/.env.local（快照不含密钥）。"""
    return Path(os.environ.get("OPC_ENV_FILE") or (DEV_DIR / ".env.local"))


def env(name: str, default: str | None = None) -> str | None:
    """进程环境优先，其次 .env.local（见 env_file）。"""
    if name in os.environ:
        return os.environ[name]
    return _parse_env_file(env_file()).get(name, default)


def load_json(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


# 对话类角色（走 chat/completions，会带 request_params）；embed / rerank 不走对话接口；
# asr 自 D-027 起也走 chat/completions（音频放在 input_audio 里），但不带 request_params，不在此列
CHAT_ROLES = ("extract", "followup", "clue", "verify_parse", "detective", "baseline_b2", "judge")
# 额外请求参数不得覆盖的键（D-018）
RESERVED_PARAMS = {"model", "messages", "max_tokens", "stream", "n"}
# 单次请求超时（秒）：config/models.json 的 timeouts_s 没写 default 时用它（D-019）
DEFAULT_TIMEOUT_S = 30.0
MAX_TIMEOUT_S = 600.0


@dataclass
class ModelRoles:
    """角色 → 模型 ID、回退模型与额外请求参数。全部来自 config/models.json；模型 ID 可由环境变量 OPC_MODEL_<ROLE> 覆盖。

    额外请求参数（D-018）：by_model[模型] 是默认，by_role[角色][模型] 优先；按实际发出的模型取，所以回退模型带它自己的参数。
    单次请求超时（D-019）：timeouts_s[角色]，没列的角色用 timeouts_s.default（再没有就是 30 秒）；回退模型沿用同一角色的超时。
    """

    models: dict[str, str] = field(default_factory=dict)
    fallbacks: dict[str, str] = field(default_factory=dict)
    params_by_model: dict[str, dict] = field(default_factory=dict)
    params_by_role: dict[str, dict[str, dict]] = field(default_factory=dict)
    timeouts: dict[str, float] = field(default_factory=dict)

    @classmethod
    def load(cls) -> "ModelRoles":
        data = load_json(CONFIG_DIR / "models.json")
        models = dict(data["roles"])
        fallbacks = dict(data.get("fallbacks", {}))
        for role in list(models):
            override = env(f"OPC_MODEL_{role.upper()}")
            if override:
                models[role] = override
        rp = data.get("request_params") or {}
        by_model = {m: p for m, p in (rp.get("by_model") or {}).items() if not m.startswith("_")}
        by_role = {r: {m: p for m, p in v.items() if not m.startswith("_")}
                   for r, v in (rp.get("by_role") or {}).items() if not r.startswith("_")}
        for where, p in [(f"by_model.{m}", p) for m, p in by_model.items()] + \
                        [(f"by_role.{r}.{m}", p) for r, v in by_role.items() for m, p in v.items()]:
            if not isinstance(p, dict):
                raise ValueError(f"config/models.json request_params.{where} 须为对象")
            bad = RESERVED_PARAMS & set(p)
            if bad:
                raise ValueError(f"config/models.json request_params.{where} 不得覆盖 {sorted(bad)}")
        timeouts = {}
        for k, v in (data.get("timeouts_s") or {}).items():
            if k.startswith("_"):
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= MAX_TIMEOUT_S:
                raise ValueError(f"config/models.json timeouts_s.{k} 须为 0–{MAX_TIMEOUT_S:g} 秒之间的数，现为 {v!r}")
            timeouts[k] = float(v)
        return cls(models=models, fallbacks=fallbacks, params_by_model=by_model, params_by_role=by_role,
                   timeouts=timeouts)

    def model_for(self, role: str) -> str:
        if role not in self.models:
            raise KeyError(f"未配置的模型角色: {role}")
        return self.models[role]

    def request_params(self, role: str, model: str) -> dict:
        """这个角色用这个模型时随请求体附加的参数（深拷贝，调用方改了也不影响配置）。没有配置时为空。"""
        p = self.params_by_role.get(role, {}).get(model)
        if p is None:
            p = self.params_by_model.get(model, {})
        return copy.deepcopy(p)

    def timeout_for(self, role: str) -> float:
        """这个角色单次请求的超时秒数（D-019）。"""
        return self.timeouts.get(role, self.timeouts.get("default", DEFAULT_TIMEOUT_S))

    def timeouts_by_role(self) -> dict[str, float]:
        """运行记录用：每个已配置角色实际生效的超时秒数。"""
        return {r: self.timeout_for(r) for r in self.models}

    def describe(self) -> dict:
        """运行记录用：各对话角色的主模型、回退模型及各自实际会带的参数（D-018）。"""
        out = {}
        for r in CHAT_ROLES:
            if r not in self.models:
                continue
            m, fb = self.models[r], self.fallbacks.get(r)
            out[r] = {"model": m, "params": self.request_params(r, m)}
            if fb:
                out[r] |= {"fallback": fb, "fallback_params": self.request_params(r, fb)}
        return out


def budget_caps() -> tuple[float, float]:
    """(单次运行上限, 累计上限)，单位元。"""
    run_cap = float(env("OPC_BUDGET_RUN_CNY", "5") or 5)
    total_cap = float(env("OPC_BUDGET_TOTAL_CNY", "16") or 16)
    return run_cap, total_cap


def provider_name() -> str:
    return (env("OPC_PROVIDER", "mock") or "mock").strip().lower()
