"""AK/SK 签名校验，算法见 docs/api.md §1.1。"""

from __future__ import annotations

import hashlib
import hmac
from urllib.parse import quote


def _enc(s: str) -> str:
    return quote(s, safe="-_.~")


def canonical_query(params: list[tuple[str, str]]) -> str:
    """RFC 3986 编码，按参数名、再按值升序，`name=value` 用 & 连接。"""
    return "&".join(f"{_enc(k)}={_enc(v)}" for k, v in sorted(params))


def canonical_string(method: str, path: str, params: list[tuple[str, str]], user_id: str, timestamp: str,
                     nonce: str, body: bytes) -> str:
    return "\n".join([method.upper(), path, canonical_query(params), user_id, timestamp, nonce,
                      hashlib.sha256(body).hexdigest()])


def sign(sk: str, canonical: str) -> str:
    return hmac.new(sk.encode(), canonical.encode(), hashlib.sha256).hexdigest()


def verify(sk: str, canonical: str, signature: str) -> bool:
    return hmac.compare_digest(sign(sk, canonical), signature)
