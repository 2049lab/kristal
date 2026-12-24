"""通用的 OpenAI 兼容客户端（`/chat/completions`，非流式），docs/internals/llm.md §2。

只认“地址、密钥、请求体”，不认识任何具体模型：模型特有的参数由 router 拼进请求体。
- 认证头 bearer / api-key 可配；服务商要求的额外请求头写在 extra_headers（配置里，不写进代码）；
- 网络错误、超时、5xx 退避重试；429 退避重试后仍限速 → 抛 RateLimited，任务延迟重投，不占着 worker；
  其他 4xx 不重试（配置或请求有误），抛 Rejected；
- 每个客户端一个进程内并发上限（不是限速，只防一个进程同时开太多连接）；
- 日志记完整的请求体（system、user 全文，模型参数）、每次的状态码和耗时、返回全文、token 数；认证头不记，
  媒体 URL 的签名由 telemetry.logs 去掉。同一份内容作为 generation 上报 langfuse（docs/internals/observability.md）。
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx
from kristal.domain.ports import GenerationError, RateLimited
from kristal.infrastructure.telemetry import langfuse
from kristal.infrastructure.telemetry.logs import step

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


class Rejected(GenerationError):
    """4xx（429 除外）或配置缺失：重试没用。"""


def header_pairs(value: Any, where: str) -> tuple[tuple[str, str], ...]:
    """配置里的 extra_headers（对象）→ 不可变的键值对：Endpoint 要能当字典的键（同一连接共用客户端）。"""
    if not value:
        return ()
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise ValueError(f"{where}.extra_headers 必须是字符串到字符串的对象")
    return tuple(sorted(value.items()))


AUTH_HEADERS = ("bearer", "api-key", "x-goog-api-key")


@dataclass(frozen=True)
class Endpoint:
    base_url: str
    api_key: str
    auth_header: str = "bearer"    # bearer / api-key / x-goog-api-key
    extra_headers: tuple[tuple[str, str], ...] = ()   # 服务商要求的额外请求头（配置里写成对象），每次调用都带上
    timeout_seconds: float = 120
    max_retries: int = 3
    concurrency: int = 8           # 每个进程同时在途的调用数


def auth_headers(ep: Endpoint) -> dict[str, str]:
    if ep.auth_header not in AUTH_HEADERS:
        raise ValueError(f"auth_header 只能是 {' / '.join(AUTH_HEADERS)}：{ep.auth_header}")
    h = {"Content-Type": "application/json", **dict(ep.extra_headers)}
    if ep.auth_header == "bearer":
        h["Authorization"] = f"Bearer {ep.api_key}"
    elif ep.auth_header == "x-goog-api-key":
        h["x-goog-api-key"] = ep.api_key
    else:
        h["api-key"] = ep.api_key
    return h


def content_size(messages: list[dict[str, Any]]) -> tuple[int, int]:
    """(文字的字符数, 媒体段数)：消息内容可以是字符串，也可以是内容数组（文字 + 音频 / 图片 / 视频）。
    日志只记这两个数，不记文字内容和媒体的 URL（URL 带签名）。"""
    chars = media = 0
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            chars += len(c)
            continue
        for part in c or []:
            if part.get("type") == "text":
                chars += len(part.get("text") or "")
            else:
                media += 1
    return chars, media


def extract_json(text: str) -> dict[str, Any]:
    """取输出里第一个完整的 JSON 对象（模型偶尔会在前后加说明，或者接着输出第二个对象）。"""
    s = _FENCE.sub("", text.strip()).strip()
    start = s.find("{")
    if start < 0:
        raise ValueError("输出里没有 JSON 对象")
    try:
        out, _ = json.JSONDecoder().raw_decode(s[start:])
    except json.JSONDecodeError as e:
        raise ValueError(f"JSON 解析失败：{e}")
    if not isinstance(out, dict):
        raise ValueError("输出不是 JSON 对象")
    return out


def _read_sse_stream(resp: httpx.Response) -> tuple[str, str | None, str | None, dict[str, Any]]:
    """聚合 OpenAI 兼容 `/chat/completions` 在 `stream: true` 下的 SSE 分片，返回 (content, reasoning, finish_reason, usage)。"""
    parts: list[str] = []
    reasons: list[str] = []
    finish_reason: str | None = None
    usage: dict[str, Any] = {}
    for raw_line in resp.iter_lines():
        line = raw_line.strip()
        if not line or line.startswith(":"):
            continue
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        chunk = json.loads(payload)
        if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
            usage = chunk["usage"]
        for ch in chunk.get("choices") or []:
            delta = ch.get("delta") or ch.get("message") or {}
            c = delta.get("content")
            if isinstance(c, str) and c:
                parts.append(c)
            elif isinstance(c, list):
                for item in c:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        parts.append(item["text"])
            rc = delta.get("reasoning_content")
            if isinstance(rc, str) and rc:
                reasons.append(rc)
            if ch.get("finish_reason"):
                finish_reason = ch["finish_reason"]
    return "".join(parts), ("".join(reasons) or None), finish_reason, usage


class OpenAICompatClient:
    def __init__(self, ep: Endpoint, client: httpx.Client | None = None):
        if not ep.base_url or not ep.api_key:
            raise ValueError("OpenAI 兼容客户端需要 base_url 和 api_key")
        if ep.auth_header not in AUTH_HEADERS:
            raise ValueError(f"auth_header 只能是 {' / '.join(AUTH_HEADERS)}：{ep.auth_header}")
        self.ep = ep
        self._client = client or httpx.Client(timeout=httpx.Timeout(ep.timeout_seconds, connect=10), trust_env=False)
        self._slots = threading.BoundedSemaphore(max(1, ep.concurrency))

    def _headers(self) -> dict[str, str]:
        return auth_headers(self.ep)

    def complete(self, body: dict[str, Any], *, task: str, stage: str, entry: str, trace: str,
                 timeout: float | None = None, max_retries: int | None = None, fix_round: int = 0) -> str:
        """发一次请求（含重试），返回 assistant 的文本。entry 是配置里的模型名（日志用，和请求里的模型名可能不同）。
        timeout、max_retries 是这个阶段的覆盖项（如读取时的规划要快速失败）。trace 保留给调用方传，日志的链路 ID 取上下文。
        fix_round：上一次输出不合格、带着原因重问的第几次（langfuse 里单独命名，一眼看出哪次是重问）。"""
        url = self.ep.base_url.rstrip("/") + "/chat/completions"
        last: Exception | None = None
        retries = self.ep.max_retries if max_retries is None else max_retries
        params = model_parameters(body)
        in_chars, media = content_size(body["messages"])
        step("大模型调用", f"调用 {task}：阶段 {stage}，模型配置 {entry}（{body['model']}），输入 {in_chars} 字、{media} 段媒体",
             task=task, stage=stage, entry=entry, url=url, timeout_seconds=timeout or self.ep.timeout_seconds,
             max_retries=retries, request=body)
        with langfuse.observe(f"{task} · 重问 {fix_round}" if fix_round else task, model=body["model"],
                              input=body["messages"], model_parameters=params,
                              metadata={"stage": stage, "entry": entry, "fix_round": fix_round}) as gen:
            for attempt in range(retries + 1):
                t0 = time.perf_counter()
                status: Any = "-"
                text_body = ""
                try:
                    stream_mode = bool(body.get("stream"))
                    if stream_mode:
                        with self._slots:
                            with self._client.stream("POST", url, headers=self._headers(), json=body,
                                                     **({"timeout": timeout} if timeout else {})) as resp:
                                status = resp.status_code
                                if status >= 400:
                                    text_body = resp.read().decode("utf-8", errors="replace")
                                else:
                                    text, reasoning_content, finish_reason, usage = _read_sse_stream(resp)
                    else:
                        with self._slots:
                            resp = self._client.post(url, headers=self._headers(), json=body,
                                                     **({"timeout": timeout} if timeout else {}))
                        status = resp.status_code
                        if status >= 400:
                            text_body = resp.text
                    if status == 429:
                        raise RateLimited("模型限速")
                    if status >= 500:
                        raise GenerationError(f"模型服务 {status}")
                    if status >= 400:
                        step("大模型调用", f"{task} 被模型服务拒绝（{status}），配置或请求有误，不重试", _level="ERROR",
                             task=task, stage=stage, entry=entry, status=status, attempt=attempt,
                             cost_ms=round((time.perf_counter() - t0) * 1000), response=text_body)
                        raise Rejected(f"模型服务拒绝请求 {status}")
                    if not stream_mode:
                        data = resp.json()
                        choice = data["choices"][0]
                        text = choice["message"]["content"] or ""
                        usage = data.get("usage") or {}
                        finish_reason = choice.get("finish_reason")
                        reasoning_content = choice["message"].get("reasoning_content")
                    cost = (time.perf_counter() - t0) * 1000
                    reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
                    # 思考 token、max_tokens、finish（length 表示被 max_tokens 截断）：调思考强度和上限时看这几项
                    step("大模型调用", f"{task} 返回：{status}，{cost:.0f}ms，第 {attempt + 1} 次，输出 {len(text)} 字，"
                         f"finish={finish_reason or '-'}，tokens {usage.get('prompt_tokens', '-')}/"
                         f"{usage.get('completion_tokens', '-')}（思考 {reasoning if reasoning is not None else '-'}）",
                         task=task, stage=stage, entry=entry, model=body["model"], status=status, cost_ms=round(cost),
                         attempt=attempt, finish_reason=finish_reason, usage=usage,
                         max_tokens=body.get("max_tokens"), output=text,
                         reasoning_content=reasoning_content)
                    gen.update(output=text, usage={"input": usage.get("prompt_tokens"),
                                                   "output": usage.get("completion_tokens"),
                                                   "total": usage.get("total_tokens"), "reasoning": reasoning},
                               metadata={"finish_reason": finish_reason, "attempts": attempt + 1,
                                         "status": status, "cost_ms": round(cost)})
                    return text
                except Rejected:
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


def model_parameters(body: dict[str, Any]) -> dict[str, Any]:
    """请求体里除了 messages、model 的参数（温度、max_tokens、思考设置等）：langfuse 的 model_parameters 只收简单值，嵌套的转成 JSON 文本。"""
    return {k: (v if isinstance(v, (str, int, float, bool)) or v is None else json.dumps(v, ensure_ascii=False))
            for k, v in body.items() if k not in ("messages", "model")}
