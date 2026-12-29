"""切面：链路 ID、接口的完整入参出参日志、错误统一成 docs/api.md §1.7 的结构。

链路 ID 见 api §1.2：请求头 `X-Trace-Id` 合规就沿用，否则生成；响应头、响应体都返回。
日志见 docs/internals/observability.md §2.3：**所有接口**（含管理接口、mock OSS、healthz、文档页、试用台）都在这一个切面里记完整的请求和响应，
controller 不用自己写；密钥、签名由 telemetry.logs 脱敏，非 JSON 的内容（文件、HTML 页面）只记大小和 sha256。
这次请求里的模型调用在 langfuse 里归到以接口命名的一组下（telemetry.langfuse.Group）。
"""

from __future__ import annotations

import json
import time
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Match

from kristal.domain.errors import DomainError, numeric_code
from kristal.infrastructure.telemetry import langfuse, logs, trace


def trace_id_of(request: Request) -> str:
    return getattr(request.state, "trace_id", "") or trace.trace_id()


def _error(request: Request, status: int, code: str, message: str, details: dict | None = None) -> JSONResponse:
    data: dict = {"error": code}
    if details:
        data["details"] = details
    tid = trace_id_of(request)
    body = {"code": numeric_code(code, status), "msg": message, "data": data, trace.FIELD: tid}
    return JSONResponse(body, status_code=status, headers={trace.HEADER: tid})


def _body(raw: bytes, content_type: str) -> Any:
    """请求、响应体：JSON 原样解析，文本原样，其余（文件内容、HTML 页面）只记大小和 sha256。"""
    if not raw:
        return None
    ct = content_type.lower()
    if "json" in ct:
        try:
            return json.loads(raw)
        except ValueError:
            pass
    if (ct.startswith("text/") and "html" not in ct) or "json" in ct or "x-www-form-urlencoded" in ct:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
    return {"content_type": content_type, **logs.binary(raw)}


def _flow(app: FastAPI, request: Request, base: str) -> tuple[str, str]:
    """(流程名, 不带根路径的路径)：流程名是“接口名（方法 路由模板）”，接口名取路由的 summary。"""
    path = request.url.path
    rel = path[len(base):] if base and path.startswith(base) else path
    for route in app.router.routes:
        match, _ = route.matches(request.scope)
        if match is Match.FULL:
            tpl = getattr(route, "path", rel)
            tpl = tpl[len(base):] if base and tpl.startswith(base) else tpl
            summary = getattr(route, "summary", None) or getattr(route, "name", "") or "接口"
            return f"{summary}（{request.method} {tpl}）", rel
    return f"接口（{request.method} {rel}）", rel


def install(app: FastAPI, base_path: str = "") -> None:
    @app.middleware("http")
    async def request_context(request: Request, call_next):
        tid = trace.adopt(request.headers.get(trace.HEADER))
        request.state.trace_id = tid
        flow, _ = _flow(app, request, base_path)
        start = time.perf_counter()
        group = langfuse.Group(flow, {"method": request.method, "path": request.url.path})
        with trace.bind(trace_id=tid, flow=flow, user="", task=None, group=group):
            raw = await request.body()
            verbose = logs.enabled("INFO")   # 关掉 INFO 时不解析、不整理请求和响应体
            hint_uid = request.headers.get("X-User-Id") or request.query_params.get("user_id") or ""
            hint_dom = request.query_params.get("account_domain") or ""
            hint_tag = f"{hint_dom}:{hint_uid}" if hint_dom and hint_uid else hint_uid
            with trace.bind(user=hint_tag if logs.is_user_allowlisted(hint_tag) else ""):
                logs.step("收到请求", f"{request.method} {request.url.path}", method=request.method,
                          path=request.url.path, query=list(request.query_params.multi_items()),
                          headers=dict(request.headers), client=request.client.host if request.client else None,
                          body=_body(raw, request.headers.get("content-type", "")) if verbose else None)
            try:
                response = await call_next(request)
            except Exception:  # 兜底：不把内部错误细节返回给调用方
                logs.step("未处理的异常", f"{request.method} {request.url.path} 返回 500", _level="ERROR", _exc=True)
                response = _error(request, 500, "internal", "服务内部错误")
            app_id, user = getattr(request.state, "app_id", "-"), getattr(request.state, "user_id", "-")
            if hasattr(response, "body_iterator"):
                content = b"".join([chunk async for chunk in response.body_iterator])
            else:   # 上面兜底生成的错误响应：内容已经在 body 里
                content = response.body
            response = Response(content=content, status_code=response.status_code, headers=response.headers,
                                background=response.background)
            cost = (time.perf_counter() - start) * 1000
            logs.step("返回响应", f"{request.method} {request.url.path} -> {response.status_code}，{cost:.1f}ms",
                      status=response.status_code, cost_ms=round(cost, 1), app_id=app_id, user_id=user,
                      headers=dict(response.headers),
                      body=_body(content, response.headers.get("content-type", "")) if verbose else None)
            group.end()
        response.headers[trace.HEADER] = tid
        return response

    @app.exception_handler(DomainError)
    async def domain_error(request: Request, exc: DomainError):
        if exc.http_status >= 500:
            logs.step("业务错误", f"返回 {exc.http_status} {exc.code}：{exc.message}", _level="ERROR",
                      code=exc.code, message=exc.message, details=exc.details)
        headers = {"Retry-After": str(exc.details.get("retry_after", 1))} if exc.http_status == 429 else None
        resp = _error(request, exc.http_status, exc.code, exc.message, exc.details)
        if headers:
            resp.headers.update(headers)
        return resp

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        loc = first.get("loc", ())
        path = "$" + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in loc[1:])
        msg = first.get("msg", "请求格式错误").removeprefix("Value error, ")  # 模型里 field_validator 抛的中文说明
        logs.step("请求校验", f"请求不符合协议，返回 400：{msg}", path=path, errors=exc.errors())
        return _error(request, 400, "invalid_request", msg, {"path": path})

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        code = {404: "not_found", 405: "invalid_request"}.get(exc.status_code, "invalid_request")
        return _error(request, exc.status_code, code, str(exc.detail))
