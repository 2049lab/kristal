"""令牌：docs/api.md §2。"""

from __future__ import annotations

from typing import Protocol

from pydantic import Field

from ..common import Caller, Model, Out


class TokenRequest(Model):
    ttl_seconds: int = Field(3600, ge=60, le=86400)
    scopes: list[str] = Field(default_factory=lambda: ["items:write", "blobs:write"])


class TokenResponse(Out):
    token: str
    expires_at: str
    scopes: list[str]


class TokenService(Protocol):
    def issue(self, caller: Caller, req: TokenRequest) -> dict: ...
