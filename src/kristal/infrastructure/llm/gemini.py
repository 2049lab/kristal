"""Google Gemini Developer API（GenAI `v1beta` `:generateContent`）原生协议客户端（docs/internals/llm.md §2）。

对齐 Google 官方 REST 规范（https://generativelanguage.googleapis.com/v1beta）：
- 默认使用官方端点与 `x-goog-api-key` 请求头，亦支持自定义网关 `base_url`、`bearer` / `api-key` 认证头及 `extra_headers`；
- 将 `ModelRouter` 组装的消息（含多轮纠错重问与图文音视频内容块）映射为 `systemInstruction` + 严格交替的 `contents`；
- 支持官方 `generationConfig`、`thinkingConfig`、`safetySettings`、`tools`、`cachedContent`，同时兼容跨协议思考参数简写；
- 重试、进程内并发上限、429 限速让出、4xx/安全阻断快速失败、结构化日志与 Langfuse 观测同 `OpenAICompatClient` 一致。
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from pathlib import PurePosixPath
import random
import threading
import time
from typing import Any

import httpx
from kristal.domain.ports import GenerationError, RateLimited
from kristal.infrastructure.telemetry import langfuse
from kristal.infrastructure.telemetry.logs import step

from .openai_compat import AUTH_HEADERS, Endpoint, Rejected, auth_headers, content_size, model_parameters

GEMINI_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_DEFAULT_AUTH_HEADER = "x-goog-api-key"

_IMAGE_EXT_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".heic": "image/heic",
    ".heif": "image/heif",
}
_VIDEO_EXT_MIME = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpeg",
    ".avi": "video/x-msvideo",
    ".flv": "video/x-flv",
    ".3gp": "video/3gpp",
    ".wmv": "video/wmv",
}
_AUDIO_FMT_MIME = {
    "wav": "audio/wav",
    "mp3": "audio/mp3",
    "mpeg": "audio/mpeg",
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "aac": "audio/aac",
    "ogg": "audio/ogg",
    "flac": "audio/flac",
    "webm": "audio/webm",
    "aiff": "audio/aiff",
}
_GEN_KEY_ALIASES = {
    "temperature": "temperature",
    "topP": "topP",
    "top_p": "topP",
    "topK": "topK",
    "top_k": "topK",
    "candidateCount": "candidateCount",
    "candidate_count": "candidateCount",
    "maxOutputTokens": "maxOutputTokens",
    "max_output_tokens": "maxOutputTokens",
    "stopSequences": "stopSequences",
    "stop_sequences": "stopSequences",
    "responseMimeType": "responseMimeType",
    "response_mime_type": "responseMimeType",
    "responseSchema": "responseSchema",
    "response_schema": "responseSchema",
    "responseJsonSchema": "responseJsonSchema",
    "response_json_schema": "responseJsonSchema",
    "presencePenalty": "presencePenalty",
    "presence_penalty": "presencePenalty",
    "frequencyPenalty": "frequencyPenalty",
    "frequency_penalty": "frequencyPenalty",
    "seed": "seed",
    "responseModalities": "responseModalities",
    "response_modalities": "responseModalities",
    "mediaResolution": "mediaResolution",
    "media_resolution": "mediaResolution",
    "speechConfig": "speechConfig",
    "speech_config": "speechConfig",
}
_THINKING_KEY_ALIASES = {
    "thinkingBudget": "thinkingBudget",
    "thinking_budget": "thinkingBudget",
    "thinkingLevel": "thinkingLevel",
    "thinking_level": "thinkingLevel",
    "includeThoughts": "includeThoughts",
    "include_thoughts": "includeThoughts",
}
_BLOCKED_FINISH_REASONS = frozenset({"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION"})


def gemini_generate_url(base_url: str, model: str) -> str:
    root = (base_url or "").strip().rstrip("/")
    clean_model = (model or "").strip().removeprefix("models/").strip("/")
    if not root or not clean_model:
        raise ValueError("Gemini 客户端需要非空的 base_url 和 model")
    if root.endswith("/models"):
        return f"{root}/{clean_model}:generateContent"
    return f"{root}/models/{clean_model}:generateContent"


def _infer_mime(url: str, explicit: Any, ext_map: dict[str, str], default_mime: str) -> str:
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().split(";", 1)[0].strip()
    path = url.split("?", 1)[0].split("#", 1)[0]
    ext = PurePosixPath(path).suffix.lower()
    return ext_map.get(ext, default_mime)


def _uri_or_inline_part(url: str, explicit_mime: Any, ext_map: dict[str, str], default_mime: str) -> dict[str, Any] | None:
    if url.startswith("data:") and ";base64," in url:
        mime, b64 = url[5:].split(";base64,", 1)
        return {"inlineData": {"mimeType": mime or default_mime, "data": b64}}
    if url:
        mime = _infer_mime(url, explicit_mime, ext_map, default_mime)
        return {"fileData": {"mimeType": mime, "fileUri": url}}
    return None


def _convert_content_parts(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"text": content}]
    if not isinstance(content, list):
        return [{"text": str(content or "")}]
    parts: list[dict[str, Any]] = []
    for item in content:
        if not isinstance(item, Mapping):
            continue
        if "inlineData" in item or "fileData" in item:
            parts.append(dict(item))
            continue
        kind = item.get("type")
        if kind == "text":
            parts.append({"text": str(item.get("text") or "")})
        elif kind == "image_url":
            raw = item.get("image_url")
            url = str((raw.get("url") if isinstance(raw, Mapping) else raw) or "")
            explicit = raw.get("mime_type") if isinstance(raw, Mapping) else item.get("mime_type")
            part = _uri_or_inline_part(url, explicit, _IMAGE_EXT_MIME, "image/jpeg")
            if part is not None:
                parts.append(part)
        elif kind == "video_url":
            raw = item.get("video_url")
            url = str((raw.get("url") if isinstance(raw, Mapping) else raw) or "")
            explicit = raw.get("mime_type") if isinstance(raw, Mapping) else item.get("mime_type")
            part = _uri_or_inline_part(url, explicit, _VIDEO_EXT_MIME, "video/mp4")
            if part is not None:
                parts.append(part)
        elif kind == "input_audio":
            aud = item.get("input_audio") if isinstance(item.get("input_audio"), Mapping) else {}
            fmt = str(aud.get("format") or "wav").lower().lstrip(".")
            mime = str(aud.get("mime_type") or item.get("mime_type") or _AUDIO_FMT_MIME.get(fmt, f"audio/{fmt}"))
            raw_data = aud.get("data")
            if isinstance(raw_data, (bytes, bytearray)):
                b64 = base64.b64encode(bytes(raw_data)).decode("ascii")
                parts.append({"inlineData": {"mimeType": mime, "data": b64}})
            elif isinstance(raw_data, str) and raw_data:
                if raw_data.startswith("data:") and ";base64," in raw_data:
                    dmime, b64 = raw_data[5:].split(";base64,", 1)
                    parts.append({"inlineData": {"mimeType": dmime or mime, "data": b64}})
                elif raw_data.startswith(("http://", "https://", "gs://")):
                    parts.append({"fileData": {"mimeType": mime, "fileUri": raw_data}})
                else:
                    parts.append({"inlineData": {"mimeType": mime, "data": raw_data}})
    return parts or [{"text": ""}]


def _normalize_thinking_config(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if v is None:
            continue
        target = _THINKING_KEY_ALIASES.get(str(k), str(k))
        if target == "thinkingLevel" and isinstance(v, str):
            out[target] = v.strip().upper()
        else:
            out[target] = v
    return out


def _normalize_generation_config(body: Mapping[str, Any]) -> dict[str, Any]:
    gen_cfg: dict[str, Any] = {}
    if body.get("temperature") is not None:
        gen_cfg["temperature"] = body["temperature"]
    if body.get("max_tokens") is not None:
        gen_cfg["maxOutputTokens"] = body["max_tokens"]

    for k, target in _GEN_KEY_ALIASES.items():
        if k != "temperature" and body.get(k) is not None:
            gen_cfg[target] = body[k]

    thinking_cfg: dict[str, Any] = {}
    for raw_gc in (body.get("generation_config"), body.get("generationConfig")):
        if isinstance(raw_gc, Mapping):
            for k, v in raw_gc.items():
                if v is None:
                    continue
                if k in ("thinkingConfig", "thinking_config"):
                    thinking_cfg.update(_normalize_thinking_config(v))
                else:
                    gen_cfg[_GEN_KEY_ALIASES.get(str(k), str(k))] = v

    for top_tc in (body.get("thinking_config"), body.get("thinkingConfig")):
        thinking_cfg.update(_normalize_thinking_config(top_tc))

    for flat_key in ("include_thoughts", "includeThoughts"):
        if body.get(flat_key) is not None and "includeThoughts" not in thinking_cfg:
            thinking_cfg["includeThoughts"] = bool(body[flat_key])

    has_explicit_depth = "thinkingBudget" in thinking_cfg or "thinkingLevel" in thinking_cfg
    if not has_explicit_depth:
        flat_budget = body.get("thinkingBudget") if body.get("thinkingBudget") is not None else body.get("thinking_budget")
        flat_level = body.get("thinkingLevel") if body.get("thinkingLevel") is not None else body.get("thinking_level")
        effort = body.get("reasoning_effort")
        thinking_obj = body.get("thinking")
        if flat_budget is not None:
            thinking_cfg["thinkingBudget"] = flat_budget
        elif flat_level is not None:
            thinking_cfg["thinkingLevel"] = str(flat_level).strip().upper()
        elif effort is not None and str(effort).strip():
            norm_effort = str(effort).strip().lower()
            if norm_effort in ("none", "disabled", "off"):
                thinking_cfg["thinkingBudget"] = 0
            else:
                thinking_cfg["thinkingLevel"] = norm_effort.upper()
        elif isinstance(thinking_obj, Mapping):
            if thinking_obj.get("type") == "disabled":
                thinking_cfg["thinkingBudget"] = 0
            elif thinking_obj.get("budget_tokens") is not None:
                thinking_cfg["thinkingBudget"] = int(thinking_obj["budget_tokens"])

    if thinking_cfg:
        gen_cfg["thinkingConfig"] = thinking_cfg
    return gen_cfg


def _extra_system_parts(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, str) and raw:
        return [{"text": raw}]
    if isinstance(raw, Mapping) and isinstance(raw.get("parts"), list):
        return [dict(p) for p in raw["parts"] if isinstance(p, Mapping)]
    return []


def to_gemini_payload(body: Mapping[str, Any]) -> dict[str, Any]:
    """将 `ModelRouter` 的通用请求体转换为 Google GenAI `GenerateContentRequest` JSON（不泄露非官方字段）。"""
    sys_parts: list[dict[str, Any]] = []
    for raw_sys in (body.get("system_instruction"), body.get("systemInstruction")):
        sys_parts.extend(_extra_system_parts(raw_sys))

    contents: list[dict[str, Any]] = []
    for msg in body.get("messages") or []:
        if not isinstance(msg, Mapping):
            continue
        role = msg.get("role")
        parts = _convert_content_parts(msg.get("content"))
        if role in ("system", "developer"):
            sys_parts.extend(parts)
            continue
        genai_role = "model" if role in ("assistant", "model") else "user"
        if contents and contents[-1]["role"] == genai_role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": genai_role, "parts": parts})

    payload: dict[str, Any] = {"contents": contents}
    if sys_parts:
        payload["systemInstruction"] = {"parts": sys_parts}
    gen_cfg = _normalize_generation_config(body)
    if gen_cfg:
        payload["generationConfig"] = gen_cfg

    for aliases, target in (
        (("safety_settings", "safetySettings"), "safetySettings"),
        (("tools",), "tools"),
        (("tool_config", "toolConfig"), "toolConfig"),
        (("cached_content", "cachedContent"), "cachedContent"),
        (("labels",), "labels"),
    ):
        for key in aliases:
            if body.get(key) is not None:
                payload[target] = body[key]
    return payload


def parse_gemini_response(data: Mapping[str, Any]) -> tuple[str, str | None, str | None, dict[str, Any], int | None]:
    """解析 `GenerateContentResponse`，返回 `(text, reasoning_content, finish_reason, usage, thought_tokens)`。"""
    prompt_fb = data.get("promptFeedback")
    block_reason = prompt_fb.get("blockReason") if isinstance(prompt_fb, Mapping) else None
    if block_reason:
        raise Rejected(f"Gemini 请求被安全策略阻断：{block_reason}")

    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise GenerationError("Gemini 未返回任何 candidate")

    cand = candidates[0] if isinstance(candidates[0], Mapping) else {}
    content = cand.get("content") if isinstance(cand.get("content"), Mapping) else {}
    raw_parts = content.get("parts") if isinstance(content.get("parts"), list) else []
    text = "".join(str(p.get("text") or "") for p in raw_parts if isinstance(p, Mapping) and not p.get("thought"))
    reasoning_content = (
        "".join(str(p.get("text") or "") for p in raw_parts if isinstance(p, Mapping) and p.get("thought")) or None
    )

    finish_raw = cand.get("finishReason")
    if not text and isinstance(finish_raw, str) and finish_raw.upper() in _BLOCKED_FINISH_REASONS:
        raise Rejected(f"Gemini 输出被安全策略阻断：{finish_raw}")
    if isinstance(finish_raw, str) and finish_raw:
        finish = {"STOP": "stop", "MAX_TOKENS": "length"}.get(finish_raw.upper(), finish_raw.lower())
    else:
        finish = None

    raw_usage = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), Mapping) else {}
    prompt_toks = raw_usage.get("promptTokenCount")
    cand_toks = raw_usage.get("candidatesTokenCount")
    thought_toks = raw_usage.get("thoughtsTokenCount")
    cached_toks = raw_usage.get("cachedContentTokenCount")
    total_toks = raw_usage.get("totalTokenCount")
    comp_toks = (cand_toks or 0) + (thought_toks or 0) if (cand_toks is not None or thought_toks is not None) else None
    usage: dict[str, Any] = {
        "prompt_tokens": prompt_toks,
        "completion_tokens": comp_toks,
        "total_tokens": total_toks,
    }
    if thought_toks is not None:
        usage["completion_tokens_details"] = {"reasoning_tokens": thought_toks}
    if cached_toks is not None:
        usage["prompt_tokens_details"] = {"cached_tokens": cached_toks}
    return text, reasoning_content, finish, usage, thought_toks


class GeminiClient:
    """实现与 `OpenAICompatClient.complete` 相同契约的 Google GenAI 原生客户端。"""

    def __init__(self, ep: Endpoint, client: httpx.Client | None = None):
        if not ep.base_url or not ep.api_key:
            raise ValueError("Gemini 客户端需要 base_url 和 api_key")
        if ep.auth_header not in AUTH_HEADERS:
            raise ValueError(f"auth_header 只能是 {' / '.join(AUTH_HEADERS)}：{ep.auth_header}")
        self.ep = ep
        self._client = client or httpx.Client(timeout=httpx.Timeout(ep.timeout_seconds, connect=10), trust_env=False)
        self._slots = threading.BoundedSemaphore(max(1, ep.concurrency))

    def _headers(self) -> dict[str, str]:
        return auth_headers(self.ep)

    def complete(self, body: dict[str, Any], *, task: str, stage: str, entry: str, trace: str,
                 timeout: float | None = None, max_retries: int | None = None, fix_round: int = 0) -> str:
        model_name = body["model"]
        url = gemini_generate_url(self.ep.base_url, model_name)
        genai_body = to_gemini_payload(body)
        retries = self.ep.max_retries if max_retries is None else max_retries
        params = model_parameters(body)
        in_chars, media = content_size(body["messages"])
        last: Exception | None = None

        step("大模型调用", f"调用 {task}：阶段 {stage}，模型配置 {entry}（{model_name}，gemini），输入 {in_chars} 字、{media} 段媒体",
             task=task, stage=stage, entry=entry, url=url, timeout_seconds=timeout or self.ep.timeout_seconds,
             max_retries=retries, request=body)
        with langfuse.observe(f"{task} · 重问 {fix_round}" if fix_round else task, model=model_name,
                              input=body["messages"], model_parameters=params,
                              metadata={"stage": stage, "entry": entry, "fix_round": fix_round,
                                        "provider": "gemini"}) as gen:
            for attempt in range(retries + 1):
                t0 = time.perf_counter()
                status: Any = "-"
                text_body = ""
                try:
                    with self._slots:
                        resp = self._client.post(url, headers=self._headers(), json=genai_body,
                                                 **({"timeout": timeout} if timeout else {}))
                    status = resp.status_code
                    if resp.status_code >= 400:
                        text_body = resp.text
                    if resp.status_code == 429:
                        raise RateLimited("模型限速")
                    if resp.status_code >= 500:
                        raise GenerationError(f"模型服务 {resp.status_code}")
                    if resp.status_code >= 400:
                        step("大模型调用", f"{task} 被模型服务拒绝（{resp.status_code}），配置或请求有误，不重试", _level="ERROR",
                             task=task, stage=stage, entry=entry, status=resp.status_code, attempt=attempt,
                             cost_ms=round((time.perf_counter() - t0) * 1000), response=text_body)
                        raise Rejected(f"模型服务拒绝请求 {resp.status_code}")

                    text, reasoning_content, finish, usage, reasoning = parse_gemini_response(resp.json())
                    cost = (time.perf_counter() - t0) * 1000
                    p_tok = usage.get("prompt_tokens")
                    c_tok = usage.get("completion_tokens")
                    step("大模型调用", f"{task} 返回：{status}，{cost:.0f}ms，第 {attempt + 1} 次，输出 {len(text)} 字，"
                         f"finish={finish or '-'}，tokens {p_tok if p_tok is not None else '-'}/"
                         f"{c_tok if c_tok is not None else '-'}（思考 {reasoning if reasoning is not None else '-'}）",
                         task=task, stage=stage, entry=entry, model=model_name, status=status, cost_ms=round(cost),
                         attempt=attempt, finish_reason=finish, usage=usage,
                         max_tokens=body.get("max_tokens"), output=text,
                         reasoning_content=reasoning_content)
                    gen.update(output=text, usage={"input": p_tok,
                                                   "output": c_tok,
                                                   "total": usage.get("total_tokens"), "reasoning": reasoning},
                               metadata={"finish_reason": finish, "attempts": attempt + 1,
                                         "status": status, "cost_ms": round(cost)})
                    return text
                except Rejected as e:
                    if status == 200:
                        step("大模型调用", f"{task} 被策略阻断（{e}），不重试", _level="ERROR",
                             task=task, stage=stage, entry=entry, status=status, attempt=attempt,
                             cost_ms=round((time.perf_counter() - t0) * 1000), error=str(e))
                    raise
                except (httpx.TimeoutException, httpx.TransportError, GenerationError, KeyError, ValueError) as e:
                    last = e
                    step("大模型调用", f"{task} 第 {attempt + 1} 次失败（{type(e).__name__}）" +
                         ("，退避后重试" if attempt < retries else "，不再重试"), _level="WARNING", task=task, stage=stage,
                         entry=entry, status=status, attempt=attempt, cost_ms=round((time.perf_counter() - t0) * 1000),
                         error=f"{type(e).__name__}: {e}", response=text_body or None)
                    if attempt < retries:
                        time.sleep(min(30.0, (2 ** attempt) + random.random()))
            if isinstance(last, RateLimited):
                raise last
            raise GenerationError(f"模型调用失败：{type(last).__name__}")
