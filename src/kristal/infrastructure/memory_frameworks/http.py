"""服务形态外部记忆框架共用的 HTTP 传输客户端（docs/internals/external-memory.md）。

职责单一：只管远端记忆服务的 HTTP 通信——鉴权请求头组装、进程内并发信号量、读写分离超时、
网络异常与 5xx 指数退避重试、429 映射为 RateLimited（触发流水线延迟重投）、404 可选宽容处理、链路 ID 透传与脱敏日志。
具体记忆框架的 URL 路径与请求体格式由各自的适配器子类负责。
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

import httpx

from kristal.domain.ports import GenerationError, RateLimited
from kristal.infrastructure.telemetry import trace
from kristal.infrastructure.telemetry.logs import step


class ExternalServiceRejected(GenerationError):
    """远端记忆服务返回不可重试的 4xx 错误（配置或请求不合法）。"""


@dataclass(frozen=True)
class HttpServiceEndpoint:
    base_url: str
    api_key: str = ""
    auth_header: str = "bearer"   # bearer / api-key / 自定义请求头名（如 Token、X-API-Key）
    extra_headers: tuple[tuple[str, str], ...] = ()
    write_timeout_seconds: float = 180.0
    search_timeout_seconds: float = 15.0
    max_retries: int = 2
    concurrency: int = 4


def resolve_secret(env_name: str, secret: Callable[[str], str | None], *, required: bool, where: str) -> str:
    """按环境变量名解析密钥；required=True 且为空时立即报错，避免运行期发出空凭证请求。"""
    if not env_name:
        if required:
            raise ValueError(f"{where} 需要配置 api_key_env")
        return ""
    val = secret(env_name)
    if not val and required:
        raise ValueError(f"{where} 引用的密钥环境变量 {env_name} 为空")
    return val or ""


class FrameworkHttpClient:
    """线程安全的外部记忆服务 HTTP 客户端。"""

    def __init__(self, ep: HttpServiceEndpoint, client: httpx.Client | None = None):
        if not ep.base_url.strip():
            raise ValueError("HTTP 模式的外部记忆框架必须配置非空的 base_url")
        self.ep = ep
        self._base = ep.base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(ep.write_timeout_seconds, connect=10.0), trust_env=False)
        self._slots = threading.BoundedSemaphore(max(1, ep.concurrency))

    def _headers(self) -> dict[str, str]:
        h: dict[str, str] = {"Content-Type": "application/json", **dict(self.ep.extra_headers)}
        if self.ep.api_key:
            mode = self.ep.auth_header
            if mode == "bearer":
                h["Authorization"] = f"Bearer {self.ep.api_key}"
            elif mode == "api-key":
                h["api-key"] = self.ep.api_key
            elif mode.lower() == "token":
                h["Authorization"] = f"Token {self.ep.api_key}"
            else:
                h[mode] = self.ep.api_key
        tid = trace.trace_id()
        if tid:
            h.setdefault(trace.HEADER, tid)
        return h

    def request(self, method: str, path: str, *, json_body: Any = None, params: Mapping[str, Any] | None = None,
                timeout: float | None = None, retries: int | None = None, allow_404: bool = False,
                what: str = "外部记忆服务") -> Any:
        url = self._base + (path if path.startswith("/") else "/" + path)
        max_retries = self.ep.max_retries if retries is None else retries
        eff_timeout = self.ep.write_timeout_seconds if timeout is None else timeout
        last: Exception | None = None
        for attempt in range(max_retries + 1):
            t0 = time.perf_counter()
            status: Any = "-"
            text_body = ""
            try:
                with self._slots:
                    resp = self._client.request(method, url, headers=self._headers(), json=json_body,
                                                params=params, timeout=eff_timeout)
                status = resp.status_code
                cost_ms = round((time.perf_counter() - t0) * 1000)
                if status == 404 and allow_404:
                    step(what, f"{method} {path} 返回 404（按空处理），{cost_ms}ms", method=method, url=url,
                         status=status, cost_ms=cost_ms)
                    return None
                if status >= 400:
                    text_body = resp.text[:1000]
                if status in (429, 503):
                    raise RateLimited(f"{what} 限流或繁忙（{status}）")
                if status >= 500:
                    raise GenerationError(f"{what} 服务端错误 {status}")
                if status >= 400:
                    step(what, f"{method} {path} 被服务拒绝（{status}），不重试", _level="ERROR", method=method,
                         url=url, status=status, cost_ms=cost_ms, response=text_body)
                    raise ExternalServiceRejected(f"{what} 拒绝请求 {status}：{text_body[:200]}")
                data = resp.json() if resp.content else {}
                step(what, f"{method} {path} 成功：{status}，{cost_ms}ms", method=method, url=url, status=status,
                     attempt=attempt, cost_ms=cost_ms)
                return data
            except ExternalServiceRejected:
                raise
            except (httpx.TimeoutException, httpx.TransportError, GenerationError, ValueError) as e:
                last = e
                step(what, f"{method} {path} 第 {attempt + 1} 次失败（{type(e).__name__}）"
                     + ("，退避后重试" if attempt < max_retries else "，不再重试"), _level="WARNING",
                     method=method, url=url, status=status, attempt=attempt, error=f"{type(e).__name__}: {e}",
                     response=text_body or None)
                if attempt < max_retries:
                    time.sleep(min(15.0, (2 ** attempt) * 0.5 + random.random() * 0.3))
        if isinstance(last, RateLimited):
            raise last
        raise GenerationError(f"{what} 调用失败：{type(last).__name__}: {last}")

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
