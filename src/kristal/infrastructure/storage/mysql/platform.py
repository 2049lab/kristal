"""平台仓储和权限设置的 MySQL 实现：mem_apps、mem_app_keys、mem_app_profiles、mem_definitions、mem_changes、
mem_audits、mem_permissions。"""

from __future__ import annotations

from typing import Any, Iterable

from kristal.domain import timeutil
from kristal.domain.models import App, KeyRecord, PermissionRecord
from kristal.infrastructure.clients.mysql import MySQL

from .common import deadlock_retry, dumps, loads, now_ms, placeholders


class MySQLAppRepo:
    def __init__(self, db: MySQL):
        self.db = db
        self.t, self.tk = db.table("apps"), db.table("app_keys")

    @staticmethod
    def _app(r: dict[str, Any]) -> App:
        return App(r["app_id"], r["name"], r["owner"], r["account_domain"], loads(r["read_scopes"], []), r["trust"],
                   r["status"])

    def get(self, app_id: str) -> App | None:
        r = self.db.fetch_one(f"SELECT * FROM {self.t} WHERE app_id=%s", (app_id,))
        return self._app(r) if r else None

    def list(self) -> list[App]:
        return [self._app(r) for r in self.db.fetch_all(f"SELECT * FROM {self.t} ORDER BY app_id")]

    def save(self, a: App) -> None:
        self.db.execute(
            f"INSERT INTO {self.t} (app_id, name, owner, account_domain, read_scopes, trust, status, updated_ms) "
            f"VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE name=VALUES(name), owner=VALUES(owner), "
            f"account_domain=VALUES(account_domain), read_scopes=VALUES(read_scopes), trust=VALUES(trust), "
            f"status=VALUES(status), updated_ms=VALUES(updated_ms)",
            (a.app_id, a.name, a.owner, a.account_domain, dumps(a.read_scopes), str(a.trust), str(a.status), now_ms()))

    @staticmethod
    def _key(r: dict[str, Any]) -> KeyRecord:
        return KeyRecord(r["ak"], r["sk"], r["app_id"], r["status"], r["created_at"])

    def get_key(self, ak: str) -> KeyRecord | None:
        r = self.db.fetch_one(f"SELECT * FROM {self.tk} WHERE ak=%s", (ak,))
        return self._key(r) if r else None

    def keys_of(self, app_id: str) -> list[KeyRecord]:
        return [self._key(r) for r in self.db.fetch_all(f"SELECT * FROM {self.tk} WHERE app_id=%s ORDER BY created_at",
                                                        (app_id,))]

    def save_key(self, k: KeyRecord) -> None:
        self.db.execute(f"INSERT INTO {self.tk} (ak, sk, app_id, status, created_at) VALUES (%s,%s,%s,%s,%s) "
                        f"ON DUPLICATE KEY UPDATE status=VALUES(status)", (k.ak, k.sk, k.app_id, k.status, k.created_at))


class MySQLProfileRepo:
    def __init__(self, db: MySQL):
        self.db = db
        self.t = db.table("app_profiles")

    def get(self, app_id: str) -> dict[str, Any]:
        r = self.db.fetch_one(f"SELECT profile FROM {self.t} WHERE app_id=%s", (app_id,))
        return loads(r["profile"], {}) if r else {}

    def put(self, app_id: str, profile: dict[str, Any]) -> None:
        self.db.execute(f"INSERT INTO {self.t} (app_id, profile, updated_ms) VALUES (%s,%s,%s) ON DUPLICATE KEY "
                        f"UPDATE profile=VALUES(profile), updated_ms=VALUES(updated_ms)", (app_id, dumps(profile), now_ms()))


class MySQLDefinitionRepo:
    """标准类型、自定义类型（def_type=type）和标准 origin（def_type=origin）共用一张表。"""

    def __init__(self, db: MySQL, def_type: str):
        self.db = db
        self.t = db.table("definitions")
        self.def_type = def_type

    def get(self, key: str) -> dict[str, Any] | None:
        r = self.db.fetch_one(f"SELECT value FROM {self.t} WHERE def_type=%s AND def_key=%s", (self.def_type, key))
        return loads(r["value"]) if r else None

    def list(self) -> list[dict[str, Any]]:
        return [loads(r["value"]) for r in self.db.fetch_all(
            f"SELECT value FROM {self.t} WHERE def_type=%s ORDER BY def_key", (self.def_type,))]

    def put(self, key: str, value: dict[str, Any]) -> None:
        self.db.execute(f"INSERT INTO {self.t} (def_type, def_key, value, updated_ms) VALUES (%s,%s,%s,%s) "
                        f"ON DUPLICATE KEY UPDATE value=VALUES(value), updated_ms=VALUES(updated_ms)",
                        (self.def_type, key, dumps(value), now_ms()))


class MySQLChangeRepo:
    """按接收方扇出：每个 app 一行，seq 是自增主键（在每个 app 的流内递增，可能不连续）。"""

    floor = 1

    def __init__(self, db: MySQL):
        self.db = db
        self.t = db.table("changes")

    @deadlock_retry
    def add(self, domain: str, user: str, app_ids: Iterable[str], change: dict[str, Any], scope: str) -> None:
        apps = sorted(set(app_ids))
        if not apps:
            return
        at, body = timeutil.iso(timeutil.now()), dumps(change)
        rows = [(domain, a, user, scope, change["type"], body, at) for a in apps]
        with self.db.transaction() as tx:
            for r in rows:  # 接收方一般只有几个，一个事务里提交
                tx.execute(f"INSERT INTO {self.t} (account_domain, app_id, user_id, scope, type, body, at) "
                           f"VALUES (%s,%s,%s,%s,%s,%s,%s)", r)

    def read(self, domain: str, app_id: str, start_seq: int, user_id: str | None, scopes: set[str],
             types: list[str] | None, limit: int) -> list[dict[str, Any]]:
        sql = (f"SELECT seq, at, user_id, body FROM {self.t} WHERE account_domain=%s AND app_id=%s "
               f"{'AND user_id=%s ' if user_id else ''}AND seq >= %s AND scope IN ({placeholders(len(scopes))})")
        params: list[Any] = [domain, app_id] + ([user_id] if user_id else []) + [start_seq, *sorted(scopes)]
        if types:
            sql += f" AND type IN ({placeholders(len(types))})"
            params += list(types)
        rows = self.db.fetch_all(sql + " ORDER BY seq LIMIT %s", tuple(params + [limit]))
        return [{"seq": int(r["seq"]), "at": r["at"], "user_id": r["user_id"], **loads(r["body"], {})} for r in rows]

    def bounds(self) -> tuple[int, int]:
        r = self.db.fetch_one(f"SELECT MIN(seq) AS a, MAX(seq) AS b FROM {self.t}")
        return (int(r["a"] or 0), int(r["b"] or 0)) if r else (0, 0)


class MySQLAuditRepo:
    def __init__(self, db: MySQL):
        self.db = db
        self.t = db.table("audits")

    def add(self, record: dict[str, Any]) -> None:
        body = {k: v for k, v in record.items() if not k.startswith("_")}
        self.db.execute(f"INSERT INTO {self.t} (account_domain, user_id, body, owners, at) VALUES (%s,%s,%s,%s,%s)",
                        (record["account_domain"], record["user_id"], dumps(body),
                         dumps(sorted(record.get("_owners") or [])), record["at"]))

    def list(self, domain: str, user: str, before_seq: int | None, limit: int) -> list[dict[str, Any]]:
        sql = f"SELECT seq, body, owners FROM {self.t} WHERE account_domain=%s AND user_id=%s"
        params: list[Any] = [domain, user]
        if before_seq is not None:
            sql, params = sql + " AND seq < %s", params + [before_seq]
        rows = self.db.fetch_all(sql + " ORDER BY seq DESC LIMIT %s", tuple(params + [limit]))
        return [{**loads(r["body"], {}), "_seq": int(r["seq"]), "_owners": loads(r["owners"], [])} for r in rows]


class MySQLPermissionRepo:
    def __init__(self, db: MySQL):
        self.db = db
        self.t = db.table("permissions")

    @staticmethod
    def _perm(r: dict[str, Any]) -> PermissionRecord:
        return PermissionRecord(r["permission_id"], r["account_domain"], r["user_id"], r["owner_app_id"],
                                r["grantee_app_id"], r["level"], r["set_by"], r["updated_at"], r["scope"],
                                loads(r["item_ids"]), r["session_id"])

    def of_user(self, domain: str, user: str) -> list[PermissionRecord]:
        return [self._perm(r) for r in self.db.fetch_all(
            f"SELECT * FROM {self.t} WHERE account_domain=%s AND user_id=%s ORDER BY permission_id", (domain, user))]

    def get(self, permission_id: str) -> PermissionRecord | None:
        r = self.db.fetch_one(f"SELECT * FROM {self.t} WHERE permission_id=%s", (permission_id,))
        return self._perm(r) if r else None

    def save(self, p: PermissionRecord) -> None:
        self.db.execute(
            f"INSERT INTO {self.t} (permission_id, account_domain, user_id, owner_app_id, grantee_app_id, level, set_by, "
            f"scope, item_ids, session_id, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE "
            f"grantee_app_id=VALUES(grantee_app_id), level=VALUES(level), set_by=VALUES(set_by), scope=VALUES(scope), "
            f"item_ids=VALUES(item_ids), session_id=VALUES(session_id), updated_at=VALUES(updated_at)",
            (p.permission_id, p.account_domain, p.user_id, p.owner_app_id, p.grantee_app_id, p.level, p.set_by, p.scope,
             dumps(p.item_ids) if p.item_ids is not None else None, p.session_id, p.updated_at))

    def delete(self, permission_id: str) -> None:
        self.db.execute(f"DELETE FROM {self.t} WHERE permission_id=%s", (permission_id,))

    def delete_user(self, domain: str, user: str) -> None:
        self.db.execute(f"DELETE FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))
