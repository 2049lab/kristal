"""HTTP 客户端（README · Quickstart: as a service）：`from kristal import KristalClient`。

方法名和库形态（Kristal）一致，调的是 HTTP 接口；只依赖 httpx。每个请求用 AK/SK 签名（docs/api.md §1.1），
所以服务端是 strict 模式也能用。返回 HTTP 响应的 data 部分；出错抛 KristalError（错误码、HTTP 状态和服务端一致）。
"""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Iterator, Mapping, Sequence
from urllib.parse import urlparse

import httpx

from kristal.domain.errors import DomainError
from kristal.infrastructure import signing

_BLOB_CHUNK = 1 << 20


class _HttpBlobStream:
    """把 httpx.Response 的流式字节包装成可读文件对象（供大文件分块读取）。"""

    def __init__(self, response: httpx.Response):
        self._resp = response
        self._iter = response.iter_bytes(_BLOB_CHUNK)
        self._buf = bytearray()

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            out = bytes(self._buf) + b"".join(self._iter)
            self._buf.clear()
            return out
        while len(self._buf) < size:
            try:
                self._buf.extend(next(self._iter))
            except StopIteration:
                break
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out

    def close(self) -> None:
        self._resp.close()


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
            content: str | Sequence[Mapping[str, Any]] | None = None,
            media: Any | None = None,
            items: Iterable[Mapping[str, Any]] | None = None, defaults: Mapping[str, Any] | None = None,
            external_id: str | None = None, thread_id: str | None = None, subtype: str | None = None,
            visibility: str | None = None, title: str | None = None, description: str | None = None,
            transcript: Mapping[str, Any] | Sequence[Mapping[str, Any]] | str | None = None,
            script: Mapping[str, Any] | Sequence[Mapping[str, Any]] | str | None = None,
            participants: Sequence[Mapping[str, Any]] | None = None, duration_ms: int | None = None,
            mime_type: str | None = None, author: str | None = None,
            url: str | None = None, attachments: Sequence[Mapping[str, Any]] | None = None,
            occurred_at: str | None = None, context_info: Mapping[str, Any] | None = None,
            source: Mapping[str, Any] | None = None, metadata: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        from .sdk import Kristal, _prepare_sdk_media_blocks
        batch = [dict(x) for x in items or []]
        if messages is not None:
            batch.append(Kristal._conversation(list(messages), external_id, thread_id, subtype or "transcript.ambient",
                                               visibility, title=title, context_info=context_info, source=source,
                                               metadata=metadata))
        if content is not None:
            batch.append(Kristal._document(content, external_id, thread_id, subtype or "note", visibility,
                                           title=title, author=author, url=url, attachments=attachments,
                                           occurred_at=occurred_at, source=source, metadata=metadata))
        if media is not None:
            batch.append(Kristal._media(
                media, external_id, thread_id, subtype, visibility,
                title=title, description=description, transcript=transcript, script=script,
                participants=participants, duration_ms=duration_ms, mime_type=mime_type,
                occurred_at=occurred_at, source=source, metadata=metadata,
            ))
        if not batch:
            raise ValueError("messages、content、media 和 items 至少给一个")
        batch = _prepare_sdk_media_blocks(
            batch,
            lambda d, *, mime_type, name=None: self.put_blob(d, user_id=user_id, mime_type=mime_type, name=name),
            lambda files: self.put_blobs(files, user_id=user_id),
        )
        body: dict[str, Any] = {"items": batch}
        if defaults is not None:
            body["defaults"] = dict(defaults)
        return self._call("POST", "/v1/items:batch", user_id, body)["results"]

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

    def types(self, *, kind: str | None = None, subtype: str | None = None) -> dict[str, Any]:
        return self._call("GET", "/v1/types", None, params={"kind": kind, "subtype": subtype})

    def origins(self) -> dict[str, Any]:
        return self._call("GET", "/v1/origins", None)

    def memory_types(self) -> dict[str, Any]:
        return self._call("GET", "/v1/memories/types", None)

    def flush_status(self, user_id: str, flush_id: str) -> dict[str, Any]:
        return self._call("GET", f"/v1/memories/flushes/{flush_id}", user_id)

    def flush(self, user_id: str, timeout: float = 600, *, memory_types: list[str] | None = None,
              poll_interval: float = 0.5) -> bool:
        """触发 HTTP `POST /v1/memories:flush` 并轮询等待完成，与本地 SDK `Kristal.flush()` 对称。"""
        import time as _time
        body: dict[str, Any] = {}
        if memory_types is not None:
            body["memory_types"] = list(memory_types)
        started = self._call("POST", "/v1/memories:flush", user_id, body)
        if started.get("status") == "done":
            return True
        fid = started["flush_id"]
        deadline = _time.monotonic() + timeout
        while _time.monotonic() < deadline:
            cur = self.flush_status(user_id, fid)
            st = cur.get("status")
            if st == "done":
                return True
            if st == "failed":
                err = cur.get("error") or "memory flush failed"
                raise DomainError(500, "internal", str(err))
            _time.sleep(min(poll_interval, max(0.05, deadline - _time.monotonic())))
        return False

    def catalog(self, user_id: str, *, owner_app_id: str | None = None, scope: str | None = None,
                limit: int = 50, cursor: str | None = None) -> dict[str, Any]:
        return self._call("GET", "/v1/catalog", user_id,
                          params={"owner_app_id": owner_app_id, "scope": scope, "limit": limit, "cursor": cursor})

    def _resolve_blob_url(self, url: str) -> str:
        if url.startswith(("http://", "https://")):
            parsed = urlparse(url)
            base_parsed = urlparse(self.base)
            # TestClient / 本地服务默认签出的 http://127.0.0.1:8000 或 http://testserver 与 client.base 对齐
            if parsed.netloc in ("testserver", "127.0.0.1:8000") and base_parsed.netloc and parsed.netloc != base_parsed.netloc:
                q = f"?{parsed.query}" if parsed.query else ""
                return f"{base_parsed.scheme}://{base_parsed.netloc}{parsed.path}{q}"
            return url
        return self.base + (url if url.startswith("/") else "/" + url)

    def put_blob(self, data: bytes | bytearray | memoryview | str | Path | BinaryIO, *, user_id: str,
                 mime_type: str, name: str | None = None) -> dict[str, Any]:
        from kristal.application.capture.blobs import MAX_BLOB_BYTES
        from kristal.domain.errors import too_large

        if isinstance(data, (bytes, bytearray, memoryview)):
            raw = bytes(data)
            if len(raw) > MAX_BLOB_BYTES:
                raise too_large("文件超过大小限制", limit=MAX_BLOB_BYTES)
            size, sha = len(raw), hashlib.sha256(raw).hexdigest()
            body_gen = lambda: io.BytesIO(raw)
            resolved_name = name
        elif isinstance(data, (str, Path)):
            path = Path(data).expanduser()
            if not path.is_file():
                raise FileNotFoundError(f"文件不存在：{path}")
            size = path.stat().st_size
            if size > MAX_BLOB_BYTES:
                raise too_large("文件超过大小限制", limit=MAX_BLOB_BYTES)
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for part in iter(lambda: f.read(_BLOB_CHUNK), b""):
                    h.update(part)
            sha = h.hexdigest()
            body_gen = lambda: open(path, "rb")
            resolved_name = name or path.name
        elif hasattr(data, "read"):
            spool = tempfile.SpooledTemporaryFile(max_size=4 << 20)
            size = 0
            h = hashlib.sha256()
            try:
                for part in iter(lambda: data.read(_BLOB_CHUNK), b""):
                    size += len(part)
                    if size > MAX_BLOB_BYTES:
                        raise too_large("文件超过大小限制", limit=MAX_BLOB_BYTES)
                    spool.write(part)
                    h.update(part)
                sha = h.hexdigest()
                resolved_name = name
                created = self._call("POST", "/v1/blobs", user_id,
                                     {k: v for k, v in {"sha256": sha, "size": size, "mime_type": mime_type,
                                                        "name": resolved_name}.items() if v is not None})
                if created.get("status") != "ready":
                    up = created["upload"]
                    spool.seek(0)
                    r = self._http.request(
                        up.get("method", "PUT"),
                        self._resolve_blob_url(up["url"]),
                        content=iter(lambda: spool.read(_BLOB_CHUNK), b""),
                        headers=up.get("headers") or {"Content-Type": mime_type},
                    )
                    if r.status_code >= 400:
                        raise DomainError(r.status_code, "internal", f"上传文件失败：{r.text[:200]}")
                    self._call("POST", f"/v1/blobs/{created['blob_id']}:complete", user_id, {})
                out: dict[str, Any] = {"blob_id": created["blob_id"], "status": "ready", "size": size,
                                       "mime_type": mime_type, "sha256": sha}
                if resolved_name:
                    out["name"] = resolved_name
                return out
            finally:
                spool.close()
        else:
            raise TypeError("data 必须是 bytes、文件路径（str / Path）或二进制可读流")

        created = self._call("POST", "/v1/blobs", user_id,
                             {k: v for k, v in {"sha256": sha, "size": size, "mime_type": mime_type,
                                                "name": resolved_name}.items() if v is not None})
        if created.get("status") != "ready":
            up = created["upload"]
            with body_gen() as fh:
                r = self._http.request(
                    up.get("method", "PUT"),
                    self._resolve_blob_url(up["url"]),
                    content=iter(lambda: fh.read(_BLOB_CHUNK), b""),
                    headers=up.get("headers") or {"Content-Type": mime_type},
                )
            if r.status_code >= 400:
                raise DomainError(r.status_code, "internal", f"上传文件失败：{r.text[:200]}")
            self._call("POST", f"/v1/blobs/{created['blob_id']}:complete", user_id, {})
        out = {"blob_id": created["blob_id"], "status": "ready", "size": size, "mime_type": mime_type, "sha256": sha}
        if resolved_name:
            out["name"] = resolved_name
        return out

    def put_blobs(self, files: Sequence[Mapping[str, Any]], *, user_id: str) -> list[dict[str, Any]]:
        from kristal.application.capture.blobs import MAX_BATCH_BLOBS, MAX_BLOB_BYTES
        from kristal.domain.errors import invalid_request, too_large

        if not files:
            raise invalid_request("files 不能为空")
        if len(files) > MAX_BATCH_BLOBS:
            raise too_large(f"单次最多上传 {MAX_BATCH_BLOBS} 个文件", limit=MAX_BATCH_BLOBS)

        spools: list[Any] = []
        prepared: list[tuple[dict[str, Any], Any]] = []
        try:
            for i, entry in enumerate(files):
                if "data" not in entry or "mime_type" not in entry:
                    raise invalid_request(f"files[{i}] 必须包含 data 和 mime_type")
                data, mime_type, name = entry["data"], entry["mime_type"], entry.get("name")
                if isinstance(data, (bytes, bytearray, memoryview)):
                    raw = bytes(data)
                    if len(raw) > MAX_BLOB_BYTES:
                        raise too_large("文件超过大小限制", limit=MAX_BLOB_BYTES)
                    size, sha = len(raw), hashlib.sha256(raw).hexdigest()
                    resolved_name = name
                    opener = (lambda b=raw: io.BytesIO(b))
                elif isinstance(data, (str, Path)):
                    path = Path(data).expanduser()
                    if not path.is_file():
                        raise FileNotFoundError(f"文件不存在：{path}")
                    size = path.stat().st_size
                    if size > MAX_BLOB_BYTES:
                        raise too_large("文件超过大小限制", limit=MAX_BLOB_BYTES)
                    h = hashlib.sha256()
                    with open(path, "rb") as f:
                        for part in iter(lambda: f.read(_BLOB_CHUNK), b""):
                            h.update(part)
                    sha = h.hexdigest()
                    resolved_name = name or path.name
                    opener = (lambda p=path: open(p, "rb"))
                elif hasattr(data, "read"):
                    spool = tempfile.SpooledTemporaryFile(max_size=4 << 20)
                    spools.append(spool)
                    size = 0
                    h = hashlib.sha256()
                    for part in iter(lambda: data.read(_BLOB_CHUNK), b""):
                        size += len(part)
                        if size > MAX_BLOB_BYTES:
                            raise too_large("文件超过大小限制", limit=MAX_BLOB_BYTES)
                        spool.write(part)
                        h.update(part)
                    sha = h.hexdigest()
                    resolved_name = name

                    @contextmanager
                    def _spool_reader(sp=spool):
                        sp.seek(0)
                        yield sp

                    opener = _spool_reader
                else:
                    raise TypeError("data 必须是 bytes、文件路径（str / Path）或二进制可读流")

                meta = {k: v for k, v in {"sha256": sha, "size": size, "mime_type": mime_type,
                                          "name": resolved_name}.items() if v is not None}
                prepared.append((meta, opener))

            batch_res = self._call("POST", "/v1/blobs:batch", user_id, {"blobs": [m for m, _ in prepared]})["results"]
            outputs: list[dict[str, Any]] = []
            uploaded_ids: set[str] = set()
            for created, (meta, opener) in zip(batch_res, prepared):
                bid = created["blob_id"]
                if created.get("status") != "ready" and bid not in uploaded_ids:
                    up = created["upload"]
                    with opener() as fh:
                        r = self._http.request(
                            up.get("method", "PUT"),
                            self._resolve_blob_url(up["url"]),
                            content=iter(lambda: fh.read(_BLOB_CHUNK), b""),
                            headers=up.get("headers") or {"Content-Type": meta["mime_type"]},
                        )
                    if r.status_code >= 400:
                        raise DomainError(r.status_code, "internal", f"上传文件失败：{r.text[:200]}")
                    self._call("POST", f"/v1/blobs/{bid}:complete", user_id, {})
                    uploaded_ids.add(bid)
                out_item: dict[str, Any] = {
                    "blob_id": bid,
                    "status": "ready",
                    "size": meta["size"],
                    "mime_type": meta["mime_type"],
                    "sha256": meta["sha256"],
                }
                if "name" in meta:
                    out_item["name"] = meta["name"]
                outputs.append(out_item)
            return outputs
        finally:
            for sp in spools:
                sp.close()

    def blob(self, user_id: str, blob_id: str, *, purpose: str | None = None) -> dict[str, Any]:
        return self._call("GET", f"/v1/blobs/{blob_id}", user_id, params={"purpose": purpose})

    @contextmanager
    def open_blob(self, user_id: str, blob_id: str, *, purpose: str | None = None) -> Iterator[Any]:
        meta = self.blob(user_id, blob_id, purpose=purpose)
        url = self._resolve_blob_url(meta["download"]["url"])
        with self._http.stream("GET", url) as resp:
            if resp.status_code >= 400:
                body = resp.read().decode("utf-8", errors="replace")
                raise DomainError(resp.status_code, "not_found", f"下载文件失败：{body[:200]}")
            wrapper = _HttpBlobStream(resp)
            try:
                yield wrapper
            finally:
                wrapper.close()

    def read_blob(self, user_id: str, blob_id: str, *, purpose: str | None = None) -> bytes:
        with self.open_blob(user_id, blob_id, purpose=purpose) as stream:
            return stream.read()

    def segments(self, user_id: str, *, kinds: list[str] | None = None, subtypes: list[str] | None = None,
                 owner_app_ids: list[str] | None = None, thread_ids: list[str] | None = None,
                 observation_ids: list[str] | None = None, person_ids: list[str] | None = None,
                 time_range: Mapping[str, str] | None = None, include_entries: bool = True,
                 order: str = "desc", page: int = 1, page_size: int = 20,
                 purpose: str | None = None) -> dict[str, Any]:
        body = {k: v for k, v in {
            "kinds": kinds, "subtypes": subtypes, "owner_app_ids": owner_app_ids, "thread_ids": thread_ids,
            "observation_ids": observation_ids, "person_ids": person_ids, "time_range": time_range,
            "include_entries": include_entries, "order": order, "page": page, "page_size": page_size,
            "access": {"purpose": purpose} if purpose else None,
        }.items() if v is not None}
        return self._call("POST", "/v1/segments:list", user_id, body)

    def get_segments(self, user_id: str, segment_ids: Sequence[str], *,
                     purpose: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"segment_ids": list(segment_ids)}
        if purpose:
            body["access"] = {"purpose": purpose}
        return self._call("POST", "/v1/segments:get", user_id, body)

    def items(self, user_id: str, *, kinds: list[str] | None = None, subtypes: list[str] | None = None,
              owner_app_ids: list[str] | None = None, origins: list[str] | None = None,
              device_ids: list[str] | None = None, thread_ids: list[str] | None = None,
              external_ids: list[str] | None = None, time_range: Mapping[str, str] | None = None,
              include_payload: bool = True, order: str = "desc", page: int = 1, page_size: int = 20,
              purpose: str | None = None) -> dict[str, Any]:
        body = {k: v for k, v in {
            "kinds": kinds, "subtypes": subtypes, "owner_app_ids": owner_app_ids, "origins": origins,
            "device_ids": device_ids, "thread_ids": thread_ids, "external_ids": external_ids,
            "time_range": time_range, "include_payload": include_payload, "order": order,
            "page": page, "page_size": page_size, "access": {"purpose": purpose} if purpose else None,
        }.items() if v is not None}
        return self._call("POST", "/v1/items:list", user_id, body)

    def get_items(self, user_id: str, item_ids: Sequence[str], *,
                  purpose: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"item_ids": list(item_ids)}
        if purpose:
            body["access"] = {"purpose": purpose}
        return self._call("POST", "/v1/items:get", user_id, body)

    def item(self, user_id: str, item_id: str, *, purpose: str | None = None) -> dict[str, Any]:
        return self._call("GET", f"/v1/items/{item_id}", user_id, params={"purpose": purpose})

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
