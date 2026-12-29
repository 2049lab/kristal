"""存储层字段级一户一密信封加密（docs/internals/storage.md §4）。

- 两层密钥：主密钥（MasterKeyPort，外部 KMS 或本地 256-bit 密钥）只负责包裹/解包每用户的 32 字节随机数据密钥（DEK）；
- 每个 `(account_domain, user_id)` 独立一把 DEK，包裹后存入 `user_keys` 表（多副本 `INSERT IGNORE` 幂等收敛）；
- 进程内按 TTL + LRU 缓存预初始化好的 `AESGCM` 实例；若别的副本轮换或重建了密钥导致解密标签不匹配，自动驱逐重读一次；
- 密文格式为 `$kenc$v1$<base64url(nonce12 + ciphertext + tag16)>`，AAD 绑定 `account_domain \\0 user_id \\0 scope`；
- 向前兼容：不带 `$kenc$v1$` 前缀的历史存量数据按原明文直通返回。
"""

from __future__ import annotations

import base64
from collections import OrderedDict
import os
import threading
import time
from typing import Any, Callable, Protocol

from kristal.domain.ports import FieldCipher, MasterKeyPort

from .mysql.common import now_ms

ENC_PREFIX = "$kenc$v1$"
DEK_BYTES = 32
NONCE_BYTES = 12
DEFAULT_CACHE_MAX = 10000    # 【初值】单实例缓存的活跃用户 DEK 上限（约占几 MB 内存）
DEFAULT_CACHE_TTL = 600.0    # 【初值】进程内 DEK 缓存存活秒数
_LOCAL_WRAP_PREFIX = "local:v1:"


class CipherError(RuntimeError):
    """字段加解密失败（密文损坏、AAD 跨用户/跨表越权不匹配或用户密钥已被擦除）。"""


def _load_aesgcm_cls() -> Any:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise RuntimeError("启用字段级加密需要安装 cryptography：pip install \"kristal[crypto]\"") from exc
    return AESGCM


def is_encrypted_value(value: str | None) -> bool:
    return bool(value and value.startswith(ENC_PREFIX))


def parse_raw_key(raw: str) -> bytes:
    """解析 32 字节本地主密钥：支持 64 位十六进制或标准/URL-safe Base64。"""
    text = (raw or "").strip()
    if not text:
        raise ValueError("主密钥不能为空")
    if len(text) == 64:
        try:
            key = bytes.fromhex(text)
            if len(key) == DEK_BYTES:
                return key
        except ValueError:
            pass
    padded = text + "=" * (-len(text) % 4)
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            key = decoder(padded)
            if len(key) == DEK_BYTES:
                return key
        except Exception:  # noqa: BLE001
            continue
    raise ValueError("KRISTAL_ENCRYPTION_KEY 必须是 32 字节密钥（64 位十六进制或 Base64 编码）")


class LocalMasterKey:
    """基于本地 256-bit 主密钥的 MasterKeyPort 实现（单机部署与测试用；生产集群推荐注入 KMS 实现）。"""

    def __init__(self, key: bytes | str, key_version: str = "local-v1"):
        raw = parse_raw_key(key) if isinstance(key, str) else bytes(key)
        if len(raw) != DEK_BYTES:
            raise ValueError(f"主密钥长度必须为 {DEK_BYTES} 字节，实际为 {len(raw)} 字节")
        cls = _load_aesgcm_cls()
        self._aead = cls(raw)
        self.key_version = key_version

    def wrap_key(self, raw_dek: bytes) -> str:
        nonce = os.urandom(NONCE_BYTES)
        ct = self._aead.encrypt(nonce, bytes(raw_dek), self.key_version.encode("utf-8"))
        return _LOCAL_WRAP_PREFIX + base64.urlsafe_b64encode(nonce + ct).decode("ascii")

    def unwrap_key(self, wrapped_dek: str) -> bytes:
        if not wrapped_dek or not wrapped_dek.startswith(_LOCAL_WRAP_PREFIX):
            raise CipherError("包裹密钥格式不匹配（不是 LocalMasterKey 生成的密文）")
        blob = base64.urlsafe_b64decode(wrapped_dek[len(_LOCAL_WRAP_PREFIX):])
        if len(blob) < NONCE_BYTES + 16:
            raise CipherError("包裹密钥长度不合法")
        try:
            return self._aead.decrypt(blob[:NONCE_BYTES], blob[NONCE_BYTES:], self.key_version.encode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise CipherError("主密钥解包用户数据密钥失败") from exc


class UserKeyRepo(Protocol):
    def get(self, account_domain: str, user_id: str) -> str | None: ...

    def get_or_create(self, account_domain: str, user_id: str, wrapped_dek: str, key_version: str) -> str: ...

    def delete_user(self, account_domain: str, user_id: str) -> bool: ...


class MemoryUserKeyRepo:
    """进程内用户密钥仓储（KRISTAL_STORAGE=memory 与单测使用）。"""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], tuple[str, str, int]] = {}
        self._lock = threading.Lock()

    def get(self, account_domain: str, user_id: str) -> str | None:
        with self._lock:
            rec = self._rows.get((account_domain, user_id))
            return rec[0] if rec is not None else None

    def get_or_create(self, account_domain: str, user_id: str, wrapped_dek: str, key_version: str) -> str:
        with self._lock:
            k = (account_domain, user_id)
            if k not in self._rows:
                self._rows[k] = (wrapped_dek, key_version, now_ms())
            return self._rows[k][0]

    def delete_user(self, account_domain: str, user_id: str) -> bool:
        with self._lock:
            return self._rows.pop((account_domain, user_id), None) is not None


class MySQLUserKeyRepo:
    """MySQL / SQLite 用户数据密钥仓储（表 `user_keys`）。"""

    def __init__(self, db: Any):
        self.db = db
        self.t = db.table("user_keys")
        self._has_table: bool | None = None

    @property
    def has_table(self) -> bool:
        if self._has_table is None:
            self._has_table = bool(self.db.fetch_all("SHOW TABLES LIKE %s", (self.t.strip("`"),)))
        return self._has_table

    def get(self, account_domain: str, user_id: str) -> str | None:
        r = self.db.fetch_one(
            f"SELECT wrapped_dek FROM {self.t} WHERE account_domain=%s AND user_id=%s",
            (account_domain, user_id),
        )
        return str(r["wrapped_dek"]) if r and r.get("wrapped_dek") else None

    def get_or_create(self, account_domain: str, user_id: str, wrapped_dek: str, key_version: str) -> str:
        self.db.execute(
            f"INSERT IGNORE INTO {self.t} (account_domain, user_id, wrapped_dek, key_version, created_ms) "
            f"VALUES (%s, %s, %s, %s, %s)",
            (account_domain, user_id, wrapped_dek, key_version, now_ms()),
        )
        self._has_table = True
        r = self.db.fetch_one(
            f"SELECT wrapped_dek FROM {self.t} WHERE account_domain=%s AND user_id=%s",
            (account_domain, user_id),
        )
        if not r or not r.get("wrapped_dek"):
            raise CipherError(f"无法读取或创建用户密钥：{account_domain}:{user_id}")
        return str(r["wrapped_dek"])

    def delete_user(self, account_domain: str, user_id: str) -> bool:
        if not self.has_table:
            return False
        return self.db.execute(
            f"DELETE FROM {self.t} WHERE account_domain=%s AND user_id=%s",
            (account_domain, user_id),
        ) > 0


class _DekCache:
    """线程安全有界 TTL + LRU 缓存，存放 `(wrapped_dek, AESGCM, expires_at)`。"""

    def __init__(self, maxsize: int = DEFAULT_CACHE_MAX, ttl_seconds: float = DEFAULT_CACHE_TTL):
        self.maxsize = max(1, int(maxsize))
        self.ttl = max(0.1, float(ttl_seconds))
        self._data: OrderedDict[tuple[str, str], tuple[str, Any, float]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple[str, str]) -> tuple[str, Any] | None:
        now = time.monotonic()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            wrapped, aead, exp = entry
            if exp <= now:
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)
            return wrapped, aead

    def put(self, key: tuple[str, str], wrapped: str, aead: Any) -> None:
        exp = time.monotonic() + self.ttl
        with self._lock:
            self._data[key] = (wrapped, aead, exp)
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)

    def pop(self, key: tuple[str, str]) -> None:
        with self._lock:
            self._data.pop(key, None)


def _aad(account_domain: str, user_id: str, scope: str) -> bytes:
    return f"{account_domain}\0{user_id}\0{scope}".encode("utf-8")


class EnvelopeFieldCipher(FieldCipher):
    """一户一密信封加解密实现（AES-256-GCM + AAD 绑定 + `$kenc$v1$` 历史明文兼容）。"""

    enabled = True

    def __init__(
        self,
        master_key: MasterKeyPort,
        user_keys: UserKeyRepo,
        *,
        cache_max: int = DEFAULT_CACHE_MAX,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL,
        observer: Callable[[str, float, bool], None] | None = None,
    ):
        self._aesgcm_cls = _load_aesgcm_cls()
        self.master_key = master_key
        self.user_keys = user_keys
        self._cache = _DekCache(maxsize=cache_max, ttl_seconds=cache_ttl_seconds)
        self._observer = observer

    def _observe(self, op: str, t0: float, ok: bool) -> None:
        if self._observer is not None:
            try:
                self._observer(op, time.perf_counter() - t0, ok)
            except Exception:  # noqa: BLE001
                pass

    def _unwrap_to_aead(self, wrapped: str) -> Any:
        t0 = time.perf_counter()
        ok = False
        try:
            raw = self.master_key.unwrap_key(wrapped)
            if len(raw) != DEK_BYTES:
                raise CipherError(f"解包后的 DEK 长度异常：{len(raw)} 字节（期望 {DEK_BYTES} 字节）")
            aead = self._aesgcm_cls(raw)
            ok = True
            return aead
        finally:
            self._observe("unwrap", t0, ok)

    def _aead_for_encrypt(self, account_domain: str, user_id: str) -> Any:
        key = (account_domain, user_id)
        hit = self._cache.get(key)
        if hit is not None:
            return hit[1]
        wrapped = self.user_keys.get(account_domain, user_id)
        if wrapped is None:
            fresh_dek = os.urandom(DEK_BYTES)
            candidate_wrapped = self.master_key.wrap_key(fresh_dek)
            ver = getattr(self.master_key, "key_version", "v1") or "v1"
            wrapped = self.user_keys.get_or_create(account_domain, user_id, candidate_wrapped, ver)
            if wrapped == candidate_wrapped:
                aead = self._aesgcm_cls(fresh_dek)
                self._cache.put(key, wrapped, aead)
                return aead
        aead = self._unwrap_to_aead(wrapped)
        self._cache.put(key, wrapped, aead)
        return aead

    def _aead_for_decrypt(self, account_domain: str, user_id: str, *, bypass_cache: bool = False) -> tuple[str, Any]:
        key = (account_domain, user_id)
        if not bypass_cache:
            hit = self._cache.get(key)
            if hit is not None:
                return hit
        wrapped = self.user_keys.get(account_domain, user_id)
        if wrapped is None:
            raise CipherError(f"用户密钥不存在或已被注销擦除：{account_domain}:{user_id}")
        aead = self._unwrap_to_aead(wrapped)
        self._cache.put(key, wrapped, aead)
        return wrapped, aead

    def encrypt(self, account_domain: str, user_id: str, scope: str, plaintext: str | None) -> str | None:
        if plaintext is None or plaintext == "":
            return plaintext
        t0 = time.perf_counter()
        ok = False
        try:
            aead = self._aead_for_encrypt(account_domain, user_id)
            nonce = os.urandom(NONCE_BYTES)
            ct = aead.encrypt(nonce, plaintext.encode("utf-8"), _aad(account_domain, user_id, scope))
            out = ENC_PREFIX + base64.urlsafe_b64encode(nonce + ct).decode("ascii")
            ok = True
            return out
        finally:
            self._observe("encrypt", t0, ok)

    def decrypt(self, account_domain: str, user_id: str, scope: str, ciphertext: str | None) -> str | None:
        if ciphertext is None or not ciphertext.startswith(ENC_PREFIX):
            return ciphertext
        t0 = time.perf_counter()
        ok = False
        try:
            try:
                blob = base64.urlsafe_b64decode(ciphertext[len(ENC_PREFIX):])
            except Exception as exc:  # noqa: BLE001
                raise CipherError(f"密文 Base64 损坏（scope={scope}）") from exc
            if len(blob) < NONCE_BYTES + 16:
                raise CipherError(f"密文长度过短（scope={scope}）")
            nonce, body = blob[:NONCE_BYTES], blob[NONCE_BYTES:]
            aad = _aad(account_domain, user_id, scope)
            cached_wrapped, aead = self._aead_for_decrypt(account_domain, user_id, bypass_cache=False)
            try:
                plain = aead.decrypt(nonce, body, aad).decode("utf-8")
                ok = True
                return plain
            except Exception as first_err:  # noqa: BLE001
                # 多副本容错：若其他实例删除并重建了该用户密钥，驱逐旧缓存重读一次
                self._cache.pop((account_domain, user_id))
                fresh_wrapped = self.user_keys.get(account_domain, user_id)
                if not fresh_wrapped or fresh_wrapped == cached_wrapped:
                    raise CipherError(
                        f"字段解密或 AAD 完整性校验失败（domain={account_domain} user={user_id} scope={scope}）"
                    ) from first_err
                fresh_aead = self._unwrap_to_aead(fresh_wrapped)
                self._cache.put((account_domain, user_id), fresh_wrapped, fresh_aead)
                try:
                    plain = fresh_aead.decrypt(nonce, body, aad).decode("utf-8")
                    ok = True
                    return plain
                except Exception as retry_err:  # noqa: BLE001
                    raise CipherError(
                        f"字段解密重试仍失败（domain={account_domain} user={user_id} scope={scope}）"
                    ) from retry_err
        finally:
            self._observe("decrypt", t0, ok)

    def erase_user(self, account_domain: str, user_id: str) -> None:
        self._cache.pop((account_domain, user_id))
        self.user_keys.delete_user(account_domain, user_id)
