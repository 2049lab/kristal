"""HTTP 客户端（README · Quickstart: as a service）：`from kristal import KristalClient`。

方法名和库形态（Kristal）一致，调的是 HTTP 接口；只依赖 httpx。每个请求用 AK/SK 签名（docs/api.md §1.1），
所以服务端是 strict 模式也能用。返回 HTTP 响应的 data 部分；出错抛 KristalError（错误码、HTTP 状态和服务端一致）。
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Iterable, Mapping
from urllib.parse import urlparse

import httpx

from kristal.domain.errors import DomainError
from kristal.infrastructure import signing


class KristalClient:
    def __init__(self, base_url: str, ak: str, sk: str, *, timeout: float = 30, client: httpx.Client | None = None):
        self.base = base_url.rstrip("/")
        self.ak, self.sk = ak, sk
        self._path_prefix = urlparse(self.base).path.rstrip("/")
        self._http = client or httpx.Client(timeout=timeout)

    # ---------------- 请求 ----------------

    def _call(self, method: str, path: str, user_id: str | None, body: Any = None,
              params: Mapping[str, Any] | None = None) -> Any:
        raw = json.dumps(body, ensure_ascii=False).encode() if body is not None else b""
        qs = [(k, str(v)) for k, v in (params or {}).items() if v is not None]
        ts, nonce = str(int(time.time())), uuid.uuid4().hex
        canon = signing.canonical_string(method, self._path_prefix + path, qs, user_id or "", ts, nonce, raw)
        headers = {"X-App-Key": self.ak, "X-Timestamp": ts, "X-Nonce": nonce,
                   "X-Signature": signing.sign(self.sk, canon)}
        if user_id:
            headers["X-User-Id"] = user_id
        if body is not None:
            headers["Content-Type"] = "application/json"
        r = self._http.request(method, self.base + path, params=qs or None, content=raw or None, headers=headers)
        try:
            env = r.json()
        except ValueError:
            raise DomainError(r.status_code, "internal", r.text[:200]) from None
        if r.status_code >= 400 or env.get("code", 0) != 0:
            data = env.get("data") or {}
            raise DomainError(r.status_code, data.get("error", "internal"), env.get("msg", ""), data.get("details"))
        return env.get("data")

    # ---------------- 和库形态同名的方法 ----------------

    def add(self, messages: Iterable[Mapping[str, Any]] | None = None, *, user_id: str,
            items: Iterable[Mapping[str, Any]] | None = None, external_id: str | None = None,
            thread_id: str | None = None, subtype: str = "transcript.ambient",
            visibility: str | None = None) -> list[dict[str, Any]]:
        from .sdk import Kristal
        batch = [dict(x) for x in items or []]
        if messages is not None:
            batch.append(Kristal._conversation(list(messages), external_id, thread_id, subtype, visibility))
        if not batch:
            raise ValueError("messages 和 items 至少给一个")
        return self._call("POST", "/v1/items:batch", user_id, {"items": batch})["results"]

    def context(self, user_id: str, query: str | None = None, *, conversation=None, recipe: str | None = None,
                memory_types: list[str] | None = None, time_range: Mapping[str, str] | None = None,
                include_segments: bool | None = None, purpose: str | None = None) -> dict[str, Any]:
        body = {k: v for k, v in {"query": query, "recipe": recipe, "memory_types": memory_types,
                                  "time_range": time_range, "include_segments": include_segments,
                                  "conversation": [dict(t) for t in conversation] if conversation else None,
                                  "access": {"purpose": purpose} if purpose else None}.items() if v is not None}
        return self._call("POST", "/v1/context:query", user_id, body)

    def memories(self, user_id: str, *, levels: list[str] | None = None, time_range: Mapping[str, str] | None = None,
                 limit: int | None = None, cursor: str | None = None, include_segments: bool = False) -> dict[str, Any]:
        body = {k: v for k, v in {"levels": levels, "time_range": time_range, "limit": limit, "cursor": cursor,
                                  "include_segments": include_segments or None}.items() if v is not None}
        return self._call("POST", "/v1/memories/life_timeline:list", user_id, body)

    def social_graph(self, user_id: str, *, tie_strengths: list[str] | None = None) -> dict[str, Any]:
        body = {k: v for k, v in {"tie_strengths": tie_strengths}.items() if v is not None}
        return self._call("POST", "/v1/memories/social_graph:graph", user_id, body)

    def social_memories(self, user_id: str, *, tie_strengths: list[str] | None = None,
                        relation_query: str | None = None, limit: int | None = None, cursor: str | None = None,
                        include_segments: bool = False) -> dict[str, Any]:
        body = {k: v for k, v in {"tie_strengths": tie_strengths, "relation_query": relation_query,
                                  "limit": limit, "cursor": cursor,
                                  "include_segments": include_segments or None}.items() if v is not None}
        return self._call("POST", "/v1/memories/social_graph:list", user_id, body)

    def trace(self, user_id: str, memory_id: str) -> dict[str, Any]:
        got = self._call("POST", "/v1/memories/life_timeline:get", user_id,
                         {"memory_ids": [memory_id], "include_segments": True})
        if not got.get("memories") and not got.get("withheld"):
            got = self._call("POST", "/v1/memories/social_graph:get", user_id,
                             {"memory_ids": [memory_id], "include_segments": True})
        ids = sorted({i["item_id"] for m in got.get("memories", []) for s in m.get("sources", [])
                      for i in s.get("items", [])})
        items = self._call("POST", "/v1/items:get", user_id, {"item_ids": ids})["items"] if ids else []
        return {**got, "items": items}

    def persons(self, user_id: str) -> dict[str, Any]:
        return self._call("GET", "/v1/person/list", user_id, params={"limit": 100})

    def person(self, user_id: str, person_id: str = "me") -> dict[str, Any]:
        return self._call("GET", f"/v1/person/{person_id}", user_id)

    def audit(self, user_id: str, *, limit: int = 50, cursor: str | None = None) -> dict[str, Any]:
        return self._call("GET", "/v1/audit", user_id, params={"limit": limit, "cursor": cursor})

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "KristalClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
