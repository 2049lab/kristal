"""平台数据的仓储接口。变更按接收方 app 扇出存储，每个 app 一条流（data-model Change 的 seq 在本 app 的流内递增）。"""

from __future__ import annotations

from typing import Any, Iterable, Protocol

from ..models import App, KeyRecord


class AppRepo(Protocol):
    def get(self, app_id: str) -> App | None: ...
    def list(self) -> list[App]: ...
    def save(self, app: App) -> None: ...
    def get_key(self, ak: str) -> KeyRecord | None: ...
    def keys_of(self, app_id: str) -> list[KeyRecord]: ...
    def save_key(self, key: KeyRecord) -> None: ...


class ProfileRepo(Protocol):
    def get(self, app_id: str) -> dict[str, Any]: ...
    def put(self, app_id: str, profile: dict[str, Any]) -> None: ...


class DefinitionRepo(Protocol):
    """标准类型、自定义类型、标准 origin：键 → 定义（JSON）。"""

    def get(self, key: str) -> dict[str, Any] | None: ...
    def list(self) -> list[dict[str, Any]]: ...
    def put(self, key: str, value: dict[str, Any]) -> None: ...


class ChangeRepo(Protocol):
    floor: int  # 序号的起点（MySQL 自增从 1 开始）：变更表为空时下发的起始游标，比它小的游标视为无效
    def add(self, account_domain: str, user_id: str, app_ids: Iterable[str], change: dict[str, Any],
            scope: str) -> None:
        """scope 是变更所属的 scope 类别：items / memories / permissions / persons，用于令牌过滤。"""

    def read(self, account_domain: str, app_id: str, start_seq: int, user_id: str | None, scopes: set[str],
             types: list[str] | None, limit: int) -> list[dict[str, Any]]: ...

    def bounds(self) -> tuple[int, int]:
        """(最早一条的 seq, 最新一条的 seq)；没有变更时两者为 0。"""


class AuditRepo(Protocol):
    def add(self, record: dict[str, Any]) -> None: ...

    def list(self, account_domain: str, user_id: str, before_seq: int | None, limit: int) -> list[dict[str, Any]]:
        """新的在前；每条带内部字段 _seq（翻页游标）、_owners（涉及数据的写入方）。"""
