"""切面：把成功响应包成 {code, msg, data, xrayTraceId}（docs/api.md §1.7）。错误由 middleware 的异常处理包装。"""

from __future__ import annotations

import json
from collections.abc import Callable

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from mem_server.infrastructure.telemetry import trace

from .middleware import trace_id_of


class EnvelopeRoute(APIRoute):
    """controller 照常返回 data；这里统一包一层。204 统一改成 200 + data 为 null，保证每个响应都有 body。"""

    def get_route_handler(self) -> Callable:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            response = await original(request)
            if response.status_code >= 400:
                return response
            if response.status_code == 204 or not response.body:
                data, status = None, 200 if response.status_code == 204 else response.status_code
            elif response.media_type == "application/json":
                data, status = json.loads(response.body), response.status_code
            else:
                return response
            return JSONResponse({"code": 0, "msg": "ok", "data": data, trace.HEADER: trace_id_of(request)},
                                status_code=status)

        return handler
