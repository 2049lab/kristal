"""快速结构化决策模型（TypeSafe 原生 `/systemone` 与通用 OpenAI 兼容 `/chat/completions`），docs/internals/llm.md §2.4。

支持三种标准 provider（零私有网关耦合，开源开箱即用）：
- `openai`（默认）：标准 `/chat/completions` + `response_format = {"type": "questions", "questions": ...}`（仅发送 `user` 消息）；
- `typesafe`：TypeSafe 官方原生 `/systemone` 协议（请求 `{model, state, questions}`，响应 `{model, answers, usage}`）；
- `mock`：离线确定性实现（对通用单测保序返回，对认知透镜切片按客观特征给出确定性三档判别）。

真实客户端均具备连接池、进程内并发信号量、指数退避重试（网络超时 / 传输闪断 / 5xx / 残缺响应自动重试，429 抛 RateLimited）与可观测日志。
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
from typing import Any, Callable, Mapping

import httpx

from kristal.domain.ports import DecisionModel, GenerationError, QuestionSpec, RateLimited
from kristal.infrastructure.telemetry import langfuse
from kristal.infrastructure.telemetry.logs import step

from .openai_compat import Endpoint, OpenAICompatClient, Rejected, auth_headers, extract_json, header_pairs

QUESTION_TYPES = ("noul", "choice", "score")
PROVIDERS = ("openai", "typesafe", "mock")
_KEYS = {
    "provider", "base_url", "api_key_env", "auth_header", "extra_headers",
    "model", "timeout_seconds", "max_retries", "concurrency",
}
_ENDPOINT_KEYS = ("base_url", "auth_header", "timeout_seconds", "max_retries", "concurrency")

_SOCIAL_KEYWORDS = re.compile(
    r"(妈妈|母亲|爸爸|父亲|老婆|妻子|老公|丈夫|哥哥|姐姐|弟弟|妹妹|姥姥|外婆|爷爷|奶奶|"
    r"同事|朋友|好友|老友|同学|室友|导师|mentor|老板|主管|团队|搭档|项目组|"
    r"和[^\s，。！？]{1,8}(聊|讨论|吃饭|见面|约|商量|合作)|"
    r"小苏|林工|张总|陈明|周岚)",
    re.IGNORECASE,
)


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
                if not isinstance(crit, Mapping) or set(crit) != {"true", "false"} or not all(
                    isinstance(v, str) and v.strip() for v in crit.values()
                ):
                    raise ValueError(f"noul 问题 {key!r} 的 criteria 只能省略或提供 {{'true': ..., 'false': ...}}")
                entry["criteria"] = {k: v.strip() for k, v in crit.items()}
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


def _merge_state(content: str | list[dict[str, Any]], system: str) -> str | list[dict[str, Any]]:
    """Jev System One 仅接收待评估内容（不接收 role=system 消息）；若调用方给了 system 前缀则合并进评估内容。"""
    s = system.strip()
    if not s:
        return content
    if isinstance(content, str):
        return f"{s}\n\n{content}" if content else s
    return [{"type": "text", "text": s}, *content]


def _validate_answers(parsed: Any, spec_map: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(parsed, Mapping):
        raise ValueError("JEV 响应不是 JSON 对象")
    raw_ans = parsed.get("answers") if isinstance(parsed.get("answers"), Mapping) else parsed
    missing = [k for k in spec_map if k not in raw_ans]
    if missing:
        raise ValueError(f"JEV 响应缺少问题结果：{missing[:5]}")
    return dict(raw_ans)


class OpenAIJevModel(DecisionModel):
    """基于通用 OpenAI 兼容客户端（`/chat/completions` + `response_format.type = "questions"`）的 JEV 决策模型实现。"""

    def __init__(self, ep: Endpoint, model: str, client: httpx.Client | None = None):
        self.ep = ep
        self.model = model
        self._owns_client = client is None
        self.client = OpenAICompatClient(ep, client=client)

    def close(self) -> None:
        if self._owns_client:
            self.client._client.close()

    def request_body(self, content: str | list[dict[str, Any]],
                     questions: Mapping[str, QuestionSpec | Mapping[str, Any]], *,
                     system: str = "") -> dict[str, Any]:
        spec_map = normalize_questions(questions)
        merged = _merge_state(content, system)
        return {
            "model": self.model,
            "stream": False,
            "messages": [{"role": "user", "content": merged}],
            "response_format": {
                "type": "questions",
                "questions": spec_map,
            },
        }

    def ask(self, content: str | list[dict[str, Any]],
            questions: Mapping[str, QuestionSpec | Mapping[str, Any]], *,
            system: str = "", trace: str = "-") -> dict[str, Any]:
        spec_map = normalize_questions(questions)
        body = self.request_body(content, spec_map, system=system)
        # OpenAICompatClient.complete 内置网络超时、连接异常与 5xx 的指数退避重试（默认 max_retries=2 共 3 次）
        text = self.client.complete(body, task="jev.ask", stage="jev", entry="jev", trace=trace)
        return _validate_answers(extract_json(text), spec_map)


class TypeSafeJevModel(DecisionModel):
    """TypeSafe 官方原生协议（`POST /v1/systemone`：`{model, state, questions}` -> `{answers, usage}`）实现。"""

    def __init__(self, ep: Endpoint, model: str, client: httpx.Client | None = None):
        self.ep = ep
        self.model = model
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=httpx.Timeout(ep.timeout_seconds, connect=10), trust_env=False)
        self._slots = threading.BoundedSemaphore(max(1, ep.concurrency))

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    @property
    def url(self) -> str:
        base = self.ep.base_url.rstrip("/")
        return base if base.endswith("/systemone") else f"{base}/systemone"

    def request_body(self, content: str | list[dict[str, Any]],
                     questions: Mapping[str, QuestionSpec | Mapping[str, Any]], *,
                     system: str = "") -> dict[str, Any]:
        spec_map = normalize_questions(questions)
        return {
            "model": self.model,
            "state": _merge_state(content, system),
            "questions": spec_map,
        }

    def ask(self, content: str | list[dict[str, Any]],
            questions: Mapping[str, QuestionSpec | Mapping[str, Any]], *,
            system: str = "", trace: str = "-") -> dict[str, Any]:
        spec_map = normalize_questions(questions)
        body = self.request_body(content, spec_map, system=system)
        url = self.url
        retries = self.ep.max_retries
        in_chars = len(body["state"]) if isinstance(body["state"], str) else len(json.dumps(body["state"], ensure_ascii=False))
        step("大模型调用", f"调用 jev.ask：阶段 jev（typesafe 原生），模型 {self.model}，输入 {in_chars} 字、{len(spec_map)} 题",
             task="jev.ask", stage="jev", entry="jev", url=url, timeout_seconds=self.ep.timeout_seconds,
             max_retries=retries, request=body)
        last: Exception | None = None
        with langfuse.observe("jev.ask", model=self.model, input=body["state"],
                              model_parameters={"provider": "typesafe"}, metadata={"stage": "jev"}) as gen:
            for attempt in range(retries + 1):
                t0 = time.perf_counter()
                status: Any = "-"
                text_body = ""
                try:
                    with self._slots:
                        resp = self._client.post(url, headers=auth_headers(self.ep), json=body)
                    status = resp.status_code
                    if status >= 400:
                        text_body = resp.text
                    if status == 429:
                        raise RateLimited("模型限速")
                    if status >= 500:
                        raise GenerationError(f"模型服务 {status}")
                    if status >= 400:
                        step("大模型调用", f"jev.ask 被模型服务拒绝（{status}），配置或请求有误，不重试", _level="ERROR",
                             task="jev.ask", stage="jev", entry="jev", status=status, attempt=attempt,
                             cost_ms=round((time.perf_counter() - t0) * 1000), response=text_body)
                        raise Rejected(f"模型服务拒绝请求 {status}")
                    data = resp.json()
                    answers = _validate_answers(data, spec_map)
                    usage = data.get("usage") or {}
                    cost = (time.perf_counter() - t0) * 1000
                    in_tok = usage.get("input_tokens", usage.get("prompt_tokens"))
                    out_tok = usage.get("output_tokens", usage.get("completion_tokens"))
                    step("大模型调用", f"jev.ask 返回：{status}，{cost:.0f}ms，第 {attempt + 1} 次，tokens {in_tok or '-'}/{out_tok or '-'}",
                         task="jev.ask", stage="jev", entry="jev", model=data.get("model") or self.model,
                         status=status, cost_ms=round(cost), attempt=attempt, usage=usage, output=answers)
                    gen.update(output=answers, usage={"input": in_tok, "output": out_tok},
                               metadata={"attempts": attempt + 1, "status": status, "cost_ms": round(cost)})
                    return answers
                except Rejected:
                    raise
                except (httpx.TimeoutException, httpx.TransportError, GenerationError, KeyError, ValueError) as e:
                    last = e
                    step("大模型调用", f"jev.ask 第 {attempt + 1} 次失败（{type(e).__name__}）" +
                         ("，退避后重试" if attempt < retries else "，不再重试"), _level="WARNING",
                         task="jev.ask", stage="jev", entry="jev", status=status, attempt=attempt,
                         cost_ms=round((time.perf_counter() - t0) * 1000), error=f"{type(e).__name__}: {e}",
                         response=text_body or None)
                    if attempt < retries:
                        time.sleep(min(30.0, (2 ** attempt) + random.random()))
            if isinstance(last, RateLimited):
                raise last
            raise GenerationError(f"模型调用失败：{type(last).__name__}")


def _choice_answer(opts: list[str], chosen: str) -> dict[str, Any]:
    target = chosen if chosen in opts else opts[0]
    return {
        "type": "choice",
        "choice": target,
        "confidence": 1.0,
        "probabilities": {k: (1.0 if k == target else 0.0) for k in opts},
    }


def _mock_lens_level(state_text: str, qkey: str, opts: list[str]) -> str | None:
    """离线认知透镜启发式判别：让离线单测与本地快速启动具备真实的按内容分档行为。"""
    if "【待评估观察切片】" not in state_text or not qkey.endswith("__level"):
        return None
    if not {"full", "index", "none"}.issubset(opts):
        return None
    mt = qkey[: -len("__level")]
    m_type = re.search(r"素材类型：([^\n]+)", state_text)
    scope = m_type.group(1).strip() if m_type else ""
    has_me = "用户本人是否参与或被提及：是" in state_text
    body_part = state_text.split("标题：", 1)[-1] if "标题：" in state_text else state_text
    has_social = bool(_SOCIAL_KEYWORDS.search(body_part)) or "已识别角色：" in state_text and (
        len(re.findall(r"已识别角色：([^\n]+)", state_text)[0].split("、")) > (1 if has_me else 0)
        and not (
            len(re.findall(r"已识别角色：([^\n]+)", state_text)[0].split("、")) == 2
            and "Claude Code" in state_text
        )
    )

    if scope in ("conversation/transcript.ambient", "media/audio"):
        return "full"
    if scope == "document/note":
        if mt == "social_graph":
            return "full" if has_social else "none"
        return "full" if has_me or "我" in body_part else "index"
    if scope == "conversation/agent.session":
        if mt == "social_graph":
            return "full" if has_social else "none"
        return "index"
    if scope in ("document/doc", "media/image", "media/video", "media/file"):
        if not has_me:
            return "none"
        if mt == "social_graph":
            return "full" if has_social else "none"
        return "index"
    return "full" if has_me else "index"


class MockDecisionModel(DecisionModel):
    """离线确定性快速决策实现：严格校验 questions 协议，支持单测自定义钩子与认知透镜启发式判别。"""

    def __init__(
        self,
        decider: Callable[[str | list[dict[str, Any]], dict[str, dict[str, Any]]], dict[str, Any] | None] | None = None,
    ):
        self.decider = decider

    def ask(self, content: str | list[dict[str, Any]],
            questions: Mapping[str, QuestionSpec | Mapping[str, Any]], *,
            system: str = "", trace: str = "-") -> dict[str, Any]:
        spec_map = normalize_questions(questions)
        merged = _merge_state(content, system)
        if self.decider is not None:
            custom = self.decider(merged, spec_map)
            if custom is not None:
                return _validate_answers(custom, spec_map)

        state_str = merged if isinstance(merged, str) else json.dumps(merged, ensure_ascii=False)
        chosen_levels: dict[str, str] = {}
        for key, q in spec_map.items():
            if q["type"] == "choice":
                lv = _mock_lens_level(state_str, key, list(q["criteria"]))
                if lv is not None:
                    chosen_levels[key[: -len("__level")]] = lv

        out: dict[str, Any] = {}
        for key, q in spec_map.items():
            if q["type"] == "noul":
                mt_prefix = key.split("__f__", 1)[0] if "__f__" in key else ""
                val = 0.05 if chosen_levels.get(mt_prefix) == "none" else 0.85 if mt_prefix in chosen_levels else 1.0
                out[key] = {"type": "noul", "noul": val}
            elif q["type"] == "choice":
                opts = list(q["criteria"])
                lv = _mock_lens_level(state_str, key, opts)
                out[key] = _choice_answer(opts, lv or opts[0])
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
    ep = Endpoint(
        **{k: cfg[k] for k in _ENDPOINT_KEYS if k in cfg},
        **({} if "timeout_seconds" in cfg else {"timeout_seconds": 10.0}),
        api_key=key,
        extra_headers=headers,
    )
    if provider == "typesafe":
        return TypeSafeJevModel(ep, str(cfg["model"]), client=client)
    return OpenAIJevModel(ep, str(cfg["model"]), client=client)
