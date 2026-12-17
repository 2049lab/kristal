"""快速结构化决策模型（`/chat/completions` + `response_format.type = "questions"`），docs/internals/llm.md §2.5。

通过通用 OpenAI 兼容网关发起结构化问题判别（`noul` 二元判别、`choice` 选项归类、`score` 分档打分），
供记忆切面准入过滤与轻量路由使用。配置位于模型配置的 `[jev]` 表（必需配置项；离线测试或未部署独立决策服务时可设 `provider = "mock"`）。
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

import httpx

from kristal.domain.ports import DecisionModel, QuestionSpec

from .openai_compat import Endpoint, OpenAICompatClient, extract_json, header_pairs

QUESTION_TYPES = ("noul", "choice", "score")
PROVIDERS = ("openai", "mock")
_KEYS = {"provider", "base_url", "api_key_env", "auth_header", "extra_headers", "model", "timeout_seconds",
         "max_retries", "concurrency"}
_ENDPOINT_KEYS = ("base_url", "auth_header", "timeout_seconds", "max_retries", "concurrency")


class JevConfigError(ValueError):
    """快速决策模型配置不合法或缺失：启动即失败。"""


def normalize_questions(questions: Mapping[str, QuestionSpec | Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """校验并规整 questions 定义，确保生产调用与离线 Mock 遵守完全一致的协议约束。"""
    if not questions:
        raise ValueError("questions 不能为空")
    out: dict[str, dict[str, Any]] = {}
    for key, raw in questions.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("问题键名必须是非空字符串")
        q = raw.to_dict() if isinstance(raw, QuestionSpec) else dict(raw)
        qtype = q.get("type")
        if qtype not in QUESTION_TYPES:
            raise ValueError(f"问题 {key!r} 的 type 只能是 {QUESTION_TYPES}：{qtype!r}")
        inst = q.get("instructions")
        if not isinstance(inst, str) or not inst.strip():
            raise ValueError(f"问题 {key!r} 必须提供非空 instructions")
        entry: dict[str, Any] = {"type": qtype, "instructions": inst.strip()}
        crit = q.get("criteria")
        if qtype == "noul":
            if crit is not None:
                raise ValueError(f"noul 问题 {key!r} 不接受 criteria")
        elif qtype == "choice":
            if not isinstance(crit, Mapping) or not crit or not all(
                isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip() for k, v in crit.items()
            ):
                raise ValueError(f"choice 问题 {key!r} 的 criteria 必须是非空的 {{选项: 说明}} 对象")
            entry["criteria"] = {k: v.strip() for k, v in crit.items()}
        elif qtype == "score":
            if not isinstance(crit, (list, tuple)) or len(crit) < 2 or not all(
                isinstance(v, str) and v.strip() for v in crit
            ):
                raise ValueError(f"score 问题 {key!r} 的 criteria 必须是至少 2 档的字符串数组")
            entry["criteria"] = [v.strip() for v in crit]
        out[key] = entry
    return out


class OpenAIJevModel(DecisionModel):
    """基于通用 OpenAI 兼容客户端（`/chat/completions`）的 JEV 快速决策模型实现。"""

    def __init__(self, ep: Endpoint, model: str, client: httpx.Client | None = None):
        self.ep = ep
        self.model = model
        self.client = OpenAICompatClient(ep, client=client)

    def request_body(self, content: str | list[dict[str, Any]],
                     questions: Mapping[str, QuestionSpec | Mapping[str, Any]], *,
                     system: str = "") -> dict[str, Any]:
        spec_map = normalize_questions(questions)
        messages: list[dict[str, Any]] = []
        if system.strip():
            messages.append({"role": "system", "content": system.strip()})
        messages.append({"role": "user", "content": content})
        return {
            "model": self.model,
            "stream": False,
            "messages": messages,
            "response_format": {
                "type": "questions",
                "questions": spec_map,
            },
        }

    def ask(self, content: str | list[dict[str, Any]],
            questions: Mapping[str, QuestionSpec | Mapping[str, Any]], *,
            system: str = "", trace: str = "-") -> dict[str, Any]:
        body = self.request_body(content, questions, system=system)
        text = self.client.complete(body, task="jev.ask", stage="jev", entry="jev", trace=trace)
        parsed = extract_json(text)
        answers = parsed.get("answers") if isinstance(parsed.get("answers"), dict) and set(parsed) == {"answers"} else parsed
        return dict(answers)


class MockDecisionModel(DecisionModel):
    """离线确定性快速决策实现：同样严格校验 questions 协议结构，并返回与真实 JEV 一致的结构化判别字典。"""

    def ask(self, content: str | list[dict[str, Any]],
            questions: Mapping[str, QuestionSpec | Mapping[str, Any]], *,
            system: str = "", trace: str = "-") -> dict[str, Any]:
        spec_map = normalize_questions(questions)
        out: dict[str, Any] = {}
        for key, q in spec_map.items():
            if q["type"] == "noul":
                out[key] = {"type": "noul", "noul": 1.0}
            elif q["type"] == "choice":
                opts = list(q["criteria"])
                first = opts[0]
                out[key] = {
                    "type": "choice",
                    "choice": first,
                    "confidence": 1.0,
                    "probabilities": {k: (1.0 if k == first else 0.0) for k in opts},
                }
            else:
                crit = q["criteria"]
                mid = len(crit) // 2
                out[key] = {
                    "type": "score",
                    "score": float(mid),
                    "confidence": 1.0,
                    "legend": {str(i): label for i, label in enumerate(crit)},
                    "probabilities": {str(i): (1.0 if i == mid else 0.0) for i in range(len(crit))},
                }
        return out


def build_decision_model(raw: Mapping[str, Any], secret: Callable[[str], str | None], *,
                         client: httpx.Client | None = None) -> DecisionModel:
    """从模型配置字典构建快速决策模型；作为必需段，缺失或密钥为空时启动即报错。"""
    cfg = raw.get("jev")
    if cfg is None:
        raise JevConfigError("模型配置缺少必需的 [jev] 快速决策模型配置（本地测试或未部署时可配 provider = 'mock'）")
    if not isinstance(cfg, dict):
        raise JevConfigError("jev 必须是对象（TOML 的表 / JSON 对象）")
    unknown = set(cfg) - _KEYS
    if unknown:
        raise JevConfigError(f"jev 有不认识的字段：{sorted(unknown)}，可用 {sorted(_KEYS)}")
    provider = cfg.get("provider", "openai")
    if provider not in PROVIDERS:
        raise JevConfigError(f"jev.provider 只能是 {PROVIDERS}：{provider!r}")
    if provider == "mock":
        return MockDecisionModel()
    if not cfg.get("base_url") or not cfg.get("api_key_env") or not cfg.get("model"):
        raise JevConfigError("jev 需要 base_url、api_key_env、model")
    key = secret(cfg["api_key_env"])
    if not key:
        raise JevConfigError(f"jev 的密钥环境变量 {cfg['api_key_env']} 为空")
    try:
        headers = header_pairs(cfg.get("extra_headers"), "jev")
    except ValueError as e:
        raise JevConfigError(str(e)) from None
    ep = Endpoint(**{k: cfg[k] for k in _ENDPOINT_KEYS if k in cfg},
                  **({} if "timeout_seconds" in cfg else {"timeout_seconds": 10.0}),
                  api_key=key, extra_headers=headers)
    return OpenAIJevModel(ep, str(cfg["model"]), client=client)
