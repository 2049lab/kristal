"""controller 公共部分：依赖注入、逗号分隔参数、读取上下文、OpenAPI 的错误响应说明。"""

from __future__ import annotations

from fastapi import Depends, Query

from mem_server.api.common import Access, Caller, ErrorResponse
from mem_server.application.container import Services

from ..auth import caller, services

ERRORS = {code: {"model": ErrorResponse} for code in (400, 401, 403, 404, 409, 410, 413, 422, 429)}

CallerDep = Depends(caller)
ServicesDep = Depends(services)


def csv(value: str | None) -> list[str] | None:
    if value is None:
        return None
    parts = [p.strip() for p in value.split(",") if p.strip()]
    return parts or None


def access_query(session_id: str | None = Query(None, description="读取方当前会话的 external_id"),
                 purpose: str | None = Query(None, description="本次读取的用途，写入审计")) -> Access:
    return Access(session_id=session_id, purpose=purpose)


__all__ = ["Access", "Caller", "CallerDep", "ERRORS", "Services", "ServicesDep", "access_query", "csv"]
