"""观测：变更和审计，docs/api.md §10。"""

from __future__ import annotations

from typing import Protocol

from ..common import Caller, Out, Page
from ..objects import AuditRecordOut, ChangeOut


class ChangesResponse(Out):
    changes: list[ChangeOut]
    next_cursor: str


class AuditResponse(Page):
    records: list[AuditRecordOut]


class ObserveService(Protocol):
    def changes(self, caller: Caller, types: list[str] | None, limit: int, cursor: str | None) -> dict: ...
    def audit(self, caller: Caller, from_: str | None, to: str | None, actions: list[str] | None,
              actor_app_id: str | None, resource_id: str | None, limit: int, cursor: str | None) -> dict: ...
