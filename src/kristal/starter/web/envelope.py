"""切面：把成功响应包成 {code, msg, data, trace_id}（docs/api.md §1.7）。错误由 middleware 的异常处理包装。"""

from __future__ import annotations

import json
from collections.abc import Callable

from fastapi import Request, Response
from fastapi.routing import APIRoute

from kristal.infrastructure.telemetry import trace

from .middleware import trace_id_of


class EnvelopeRoute(APIRoute):
    """controller 照常返回 data；这里统一包一层。204 统一改成 200 + data 为 null，保证每个响应都有 body。"""

    def get_route_handler(self) -> Callable:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            response = await original(request)
            if response.status_code >= 400:
                return response
            tid = json.dumps(trace_id_of(request))
            if response.status_code == 204 or not response.body:
                status, data = 200 if response.status_code == 204 else response.status_code, b"null"
            elif response.media_type == "application/json":
                status, data = response.status_code, bytes(response.body)   # 已经是 JSON：直接拼，不再解析一遍、序列化一遍
            else:
                return response
            body = b'{"code":0,"msg":"ok","data":' + data + f',"{trace.FIELD}":{tid}}}'.encode()
            headers = {k: v for k, v in response.headers.items() if k.lower() not in ("content-length", "content-type")}
            return Response(body, status_code=status, media_type="application/json", headers=headers)

        return handler
