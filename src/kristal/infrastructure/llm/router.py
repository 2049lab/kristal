"""按阶段选模型的生成器（docs/internals/llm.md §2）：实现 Generator 端口，业务代码不知道背后是哪个模型。

两层配置（主配置文件 kristal.toml 里的 [models.*]、[stages]，或单独的 .toml / .json 文件）：
- models：每个模型一条——连接（地址、密钥引用的环境变量名、认证方式）和这个模型特有的默认参数（模型名、温度、
  max_tokens、extra_body、超时、重试、并发）。`base` 继承另一条，只改几项（如同一个模型关掉思考）；
  `provider: mock` 表示用 PromptSpec 自带的 mock，不调外部；
- stages：阶段 → 用哪个模型 + 这个阶段的覆盖项（extra_body、max_tokens、temperature）。阶段由代码声明
  （每种记忆类型的 MemoryModel.stages、每个清洗规则包的理解阶段），按名字精确匹配，不回退。

优先级：阶段 > 模型 > 提示词自带的默认值；extra_body 从模型到阶段逐层合并。
配置错误（字段写错、引用了不存在的模型、base 成环、被用到的模型密钥为空、代码声明的阶段没配）在启动时就报错。
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from loguru import logger

from kristal.domain.ports import GenerationError, Generator, PromptSpec
from kristal.infrastructure.telemetry.logs import step

from .gemini import GEMINI_DEFAULT_AUTH_HEADER, GEMINI_DEFAULT_BASE_URL, GeminiClient
from .mock import MockGenerator
from .openai_compat import AUTH_HEADERS, Endpoint, OpenAICompatClient, Rejected, extract_json, header_pairs

PROVIDERS = ("openai", "gemini", "mock")
_CLIENT_BY_PROVIDER: dict[str, Callable[[Endpoint], Any]] = {
    "openai": OpenAICompatClient,
    "gemini": GeminiClient,
}
_MODEL_KEYS = {"base", "provider", "base_url", "api_key_env", "auth_header", "extra_headers", "model",
               "stream", "temperature", "max_tokens", "extra_body", "timeout_seconds", "max_retries", "concurrency"}
_ENDPOINT_KEYS = ("base_url", "api_key_env", "auth_header", "extra_headers", "timeout_seconds", "max_retries",
                  "concurrency")
_STAGE_KEYS = {"model", "stream", "extra_body", "max_tokens", "temperature", "timeout_seconds", "max_retries"}
OPTIONAL_MULTIMODAL_STAGES = frozenset({
    "observation.describe.image", "observation.describe.audio", "observation.describe.video"
})


class LlmConfigError(ValueError):
    """模型配置不合法：启动即失败。"""


@dataclass(frozen=True)
class ModelEntry:
    name: str
    provider: str
    model: str
    endpoint: dict[str, Any]
    temperature: float | None = None
    max_tokens: int | None = None
    extra_body: dict[str, Any] = field(default_factory=dict)
    stream: bool | None = None


@dataclass(frozen=True)
class StageEntry:
    name: str
    model: str
    extra_body: dict[str, Any] = field(default_factory=dict)
    max_tokens: int | None = None
    temperature: float | None = None
    timeout_seconds: float | None = None  # 这个阶段的单次超时（覆盖模型的）：读取时的规划要快速失败
    max_retries: int | None = None        # 这个阶段的重试次数（网络重试和输出不合格的重问都按它）
    stream: bool | None = None


SECTIONS = ("models", "stages", "multimodal", "asr", "jev", "embedding", "rerank")


def read_model_file(path: str | Path) -> dict[str, Any]:
    """单独的模型配置文件：.json 或 .toml，只能有 models、stages、embedding、rerank 四段。"""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
        raw = _obj(json.loads(text) if path.suffix == ".json" else tomllib.loads(text), str(path))
    except (OSError, ValueError) as e:
        raise LlmConfigError(f"读不了模型配置 {path}：{e}")
    unknown = set(raw) - set(SECTIONS)
    if unknown:
        raise LlmConfigError(f"{path} 只能有 {'、'.join(SECTIONS)}：多了 {sorted(unknown)}")
    return raw


def _obj(v: Any, where: str) -> dict[str, Any]:
    if not isinstance(v, dict):
        raise LlmConfigError(f"{where} 必须是对象（TOML 的表 / JSON 对象）")
    return v


def _resolve_models(raw: dict[str, Any]) -> dict[str, ModelEntry]:
    """展开 base 继承：字段逐个覆盖，extra_body 合并。"""
    flat: dict[str, dict[str, Any]] = {}

    def flatten(name: str, chain: tuple[str, ...]) -> dict[str, Any]:
        if name in flat:
            return flat[name]
        if name in chain:
            raise LlmConfigError(f"models 的 base 继承成环：{' → '.join(chain + (name,))}")
        if name not in raw:
            raise LlmConfigError(f"models.{chain[-1]}.base 引用了不存在的模型：{name}")
        cfg = _obj(raw[name], f"models.{name}")
        unknown = set(cfg) - _MODEL_KEYS
        if unknown:
            raise LlmConfigError(f"models.{name} 有不认识的字段：{sorted(unknown)}，可用 {sorted(_MODEL_KEYS)}")
        base = flatten(cfg["base"], chain + (name,)) if cfg.get("base") else {}
        merged = {**base, **{k: v for k, v in cfg.items() if k != "base"}}
        merged["extra_body"] = {**base.get("extra_body", {}), **_obj(cfg.get("extra_body", {}),
                                                                    f"models.{name}.extra_body")}
        flat[name] = merged
        return merged

    out = {}
    for name in raw:
        m = flatten(name, ())
        provider = m.get("provider", "openai")
        if provider not in PROVIDERS:
            raise LlmConfigError(f"models.{name}.provider 只能是 {PROVIDERS}：{provider}")
        if provider == "openai" and not (m.get("base_url") and m.get("api_key_env") and m.get("model")):
            raise LlmConfigError(f"models.{name} 需要 base_url、api_key_env、model（或经 base 继承）")
        if provider == "gemini" and not (m.get("api_key_env") and m.get("model")):
            raise LlmConfigError(f"models.{name} 需要 api_key_env、model（base_url 可省，默认官方 Gemini v1beta）")
        endpoint = {k: m[k] for k in _ENDPOINT_KEYS if k in m}
        if provider == "gemini":
            if not endpoint.get("base_url"):
                endpoint["base_url"] = GEMINI_DEFAULT_BASE_URL
            endpoint.setdefault("auth_header", GEMINI_DEFAULT_AUTH_HEADER)
        if "auth_header" in endpoint and endpoint["auth_header"] not in AUTH_HEADERS:
            raise LlmConfigError(f"models.{name}.auth_header 只能是 {AUTH_HEADERS}：{endpoint['auth_header']}")
        if "extra_headers" in endpoint:
            try:
                endpoint["extra_headers"] = header_pairs(endpoint["extra_headers"], f"models.{name}")
            except ValueError as e:
                raise LlmConfigError(str(e)) from None
        out[name] = ModelEntry(name, provider, m.get("model", name), endpoint,
                               m.get("temperature"), m.get("max_tokens"), m["extra_body"],
                               bool(m["stream"]) if m.get("stream") is not None else None)
    return out


def _resolve_stages(raw: dict[str, Any], models: dict[str, ModelEntry]) -> dict[str, StageEntry]:
    out = {}
    for name, cfg in raw.items():
        cfg = _obj(cfg, f"stages.{name}")
        unknown = set(cfg) - _STAGE_KEYS
        if unknown:
            raise LlmConfigError(f"stages.{name} 有不认识的字段：{sorted(unknown)}，可用 {sorted(_STAGE_KEYS)}")
        if cfg.get("model") not in models:
            raise LlmConfigError(f"stages.{name}.model 引用了不存在的模型：{cfg.get('model')!r}")
        out[name] = StageEntry(name, cfg["model"], _obj(cfg.get("extra_body", {}), f"stages.{name}.extra_body"),
                               cfg.get("max_tokens"), cfg.get("temperature"), cfg.get("timeout_seconds"),
                               cfg.get("max_retries"),
                               bool(cfg["stream"]) if cfg.get("stream") is not None else None)
    return out


DEFAULT_STAGE = "default"  # stages 里的兜底项：没单独配的阶段都用它（只想配一个模型时只写这一项）


class ModelRouter(Generator):
    def __init__(self, models: dict[str, ModelEntry], stages: dict[str, StageEntry],
                 secret: Callable[[str], str | None], client_factory: Callable[[Endpoint], Any] | None = None):
        self.models, self.stages = models, stages
        self.default = stages.get(DEFAULT_STAGE)
        self.mock = MockGenerator()
        self._clients: dict[str, Any] = {}
        shared: dict[tuple, Any] = {}
        for name in sorted({s.model for s in stages.values()}):  # 只为被用到的模型建连接、查密钥
            m = models[name]
            if m.provider == "mock":
                continue
            env = m.endpoint["api_key_env"]
            key = secret(env)
            if not key:
                raise LlmConfigError(f"模型 {name} 的密钥环境变量 {env} 为空（阶段 "
                                     f"{sorted(s.name for s in stages.values() if s.model == name)} 用到了它）")
            ep = Endpoint(**{k: v for k, v in m.endpoint.items() if k != "api_key_env"}, api_key=key)
            factory = client_factory or _CLIENT_BY_PROVIDER[m.provider]
            # 同一个协议、同一个连接、同一个模型名（如开 / 关思考的两条配置）共用一个客户端和并发上限
            ident = (m.provider, ep, m.model)
            self._clients[name] = shared.get(ident) or shared.setdefault(ident, factory(ep))

    @classmethod
    def from_file(cls, path: str | Path, secret: Callable[[str], str | None], **kw) -> "ModelRouter":
        return cls.from_dict(read_model_file(path), secret, **kw)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], secret: Callable[[str], str | None], **kw) -> "ModelRouter":
        models = _resolve_models(_obj(raw.get("models", {}), "models"))
        return cls(models, _resolve_stages(_obj(raw.get("stages", {}), "stages"), models), secret, **kw)

    def require(self, declared: Iterable[str]) -> None:
        """代码声明的阶段必须都配了模型；配了但没人声明的只告警（可能是改名后忘了删）。"""
        declared = set(declared)
        missing = sorted(declared - set(self.stages))
        if missing and self.default is None:
            raise LlmConfigError(f"这些阶段没有配置模型：{missing}（在模型配置的 stages 里补上，或配一个 {DEFAULT_STAGE}）")
        unused = sorted(set(self.stages) - declared - {DEFAULT_STAGE} - OPTIONAL_MULTIMODAL_STAGES)
        if unused:
            logger.warning("模型配置里有没被任何代码声明的阶段（忽略）：{}", unused)

    def describe(self) -> dict[str, str]:
        return {s.name: s.model for s in self.stages.values()}

    def stage(self, name: str) -> StageEntry | None:
        """这个阶段用哪一项配置：单独配了用它的，否则用 default，都没有为 None。"""
        return self.stages.get(name) or self.default

    def request_body(self, spec: PromptSpec, payload: dict[str, Any]) -> dict[str, Any]:
        st = self.stage(spec.stage)
        if st is None:
            raise Rejected(f"阶段 {spec.stage} 没有配置模型")
        m = self.models[st.model]
        temp = next((x for x in (st.temperature, m.temperature) if x is not None), spec.temperature)
        stream = next((x for x in (st.stream, m.stream) if x is not None), False)
        return {"model": m.model, "stream": bool(stream), "temperature": temp,
                "max_tokens": st.max_tokens or m.max_tokens or spec.max_tokens, **m.extra_body, **st.extra_body,
                "messages": [{"role": "system", "content": spec.system},
                             {"role": "user", "content": spec.render(payload)}]}

    def run(self, spec: PromptSpec, payload: dict[str, Any], *, trace: str = "-") -> dict[str, Any]:
        st = self.stage(spec.stage)
        if st is None:
            raise Rejected(f"阶段 {spec.stage} 没有配置模型")
        if self.models[st.model].provider == "mock":
            return self.mock.run(spec, payload, trace=trace)
        client = self._clients[st.model]
        body = self.request_body(spec, payload)
        tries = 3 if st.max_retries is None else st.max_retries + 1
        for attempt in range(tries):
            text = client.complete(body, task=spec.name, stage=spec.stage, entry=st.model, trace=trace,
                                   timeout=st.timeout_seconds, max_retries=st.max_retries, fix_round=attempt)
            try:
                out = spec.parse(extract_json(text), payload)
            except (ValueError, TypeError) as e:
                step("大模型调用", f"{spec.name} 的输出不合格（{e}）" + ("，把原文和原因反馈给模型重新输出" if attempt + 1 < tries
                                                                    else "，次数用完"),
                     _level="WARNING", task=spec.name, stage=spec.stage, entry=st.model, attempt=attempt, error=str(e),
                     output=text)
                if attempt + 1 >= tries:
                    break
                # 重试时把上一次的输出和不合格的原因告诉模型，让它照着改，而不是原样再问一遍
                body = {**body, "messages": body["messages"][:2] + [
                    {"role": "assistant", "content": text[:8000]},
                    {"role": "user", "content": f"上面的输出不合格：{str(e)[:200]}。请按要求修改后，重新输出完整的一个 JSON 对象。"}]}
                continue
            step("大模型调用", f"{spec.name} 的输出解析通过（第 {attempt + 1} 次）", task=spec.name, stage=spec.stage,
                 entry=st.model, result=out)
            return out
        raise GenerationError(f"{spec.name} 的输出 {tries} 次都不合格")
