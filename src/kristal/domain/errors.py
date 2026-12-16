"""领域错误：统一映射成接口文档 §1.7 的错误结构。"""

from __future__ import annotations

from typing import Any


# 数字错误码：前三位是 HTTP 状态码，后两位是序号（docs/api.md §1.7）
CODES = {
    "invalid_request": 40001, "invalid_signature": 40101, "invalid_token": 40102, "token_expired": 40103,
    "timestamp_out_of_range": 40104, "nonce_reused": 40105, "forbidden": 40301, "not_found": 40401,
    "conflict": 40901, "ticket_expired": 41001, "cursor_expired": 41002, "payload_too_large": 41301,
    "schema_invalid": 42201, "out_of_read_scopes": 42202, "segmenting_not_supported": 42203, "rate_limited": 42901,
    "internal": 50001, "not_implemented": 50101, "audit_unavailable": 50301,
}


def numeric_code(error: str, http_status: int) -> int:
    return CODES.get(error, http_status * 100 + 1)


class DomainError(Exception):
    """带 HTTP 状态和错误码的业务错误，由 starter 层转换成响应。"""

    def __init__(self, http_status: int, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.message = message
        self.details = details or {}

    @property
    def numeric(self) -> int:
        return numeric_code(self.code, self.http_status)

    def to_error(self) -> dict[str, Any]:
        """批量接口里单条的错误：{code, msg, error, details}。"""
        err: dict[str, Any] = {"code": self.numeric, "msg": self.message, "error": self.code}
        if self.details:
            err["details"] = self.details
        return err


def invalid_request(message: str, **details: Any) -> DomainError:
    return DomainError(400, "invalid_request", message, details)


def unauthorized(code: str, message: str) -> DomainError:
    return DomainError(401, code, message)


def forbidden(message: str, **details: Any) -> DomainError:
    return DomainError(403, "forbidden", message, details)


def not_found(message: str = "不存在") -> DomainError:
    return DomainError(404, "not_found", message)


def conflict(message: str, **details: Any) -> DomainError:
    return DomainError(409, "conflict", message, details)


def gone(code: str, message: str) -> DomainError:
    return DomainError(410, code, message)


def too_large(message: str, **details: Any) -> DomainError:
    return DomainError(413, "payload_too_large", message, details)


def rate_limited(message: str, retry_after: int, **details: Any) -> DomainError:
    """限流（api §1.7）：retry_after 秒后重试，接入层据此写 Retry-After 响应头。"""
    return DomainError(429, "rate_limited", message, {"retry_after": max(1, int(retry_after)), **details})


def schema_invalid(message: str, path: str | None = None) -> DomainError:
    return DomainError(422, "schema_invalid", message, {"path": path} if path else {})


def out_of_read_scopes(message: str) -> DomainError:
    return DomainError(422, "out_of_read_scopes", message)


def segmenting_not_supported(unsupported: list[str], supported_scopes: list[str]) -> DomainError:
    joined = "、".join(unsupported)
    return DomainError(
        422,
        "segmenting_not_supported",
        f"查询的 kind/subtype（{joined}）未配置观察层清洗切段规则（仅保存在 Item 层），请改用 items:list 查询",
        {"unsupported": unsupported, "supported_scopes": supported_scopes},
    )


def not_implemented(message: str) -> DomainError:
    """这个部署没有启用的能力（api.md §1.7），如没配多模态模型时的身份比对。"""
    return DomainError(501, "not_implemented", message)
