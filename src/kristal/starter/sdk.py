"""库形态的入口（README · Quickstart）：`from kristal import Kristal`。

和 HTTP 服务是同一套运行时（starter/runtime.build_runtime）、同一套应用服务，只是不经过网络：
- 方法直接返回数据（HTTP 的 data 部分），出错抛 KristalError（错误码和 HTTP 一致）；
- 默认单机部署：数据在 ~/.kristal（SQLite + 本地文件），后台线程处理，重启后从数据库补回没做完的活；
- 调用方身份是一个默认 app（第一次用时自动注册成第一方 app）；多个 app 共用一个用户时用 app() 换身份。
"""

from __future__ import annotations

import hashlib
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Iterator, Mapping, Sequence

from kristal.api.common import Access, Caller
from kristal.domain.errors import DomainError

from .config import settings_from

KristalError = DomainError
_BLOB_CHUNK = 1 << 20


def _file_sha256(path: Path, max_bytes: int) -> tuple[int, str]:
    from kristal.domain.errors import too_large
    size = path.stat().st_size
    if size > max_bytes:
        raise too_large("文件超过大小限制", limit=max_bytes)
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for part in iter(lambda: f.read(_BLOB_CHUNK), b""):
            h.update(part)
    return size, h.hexdigest()


def _file_chunks(path: Path) -> Iterator[bytes]:
    with open(path, "rb") as f:
        while True:
            part = f.read(_BLOB_CHUNK)
            if not part:
                break
            yield part


def _is_sdk_binary(val: Any) -> bool:
    return isinstance(val, (Path, bytes, bytearray, memoryview)) or hasattr(val, "read")


def _infer_entry_meta(data: Any, media_kind: str, explicit_mime: str | None,
                      explicit_name: str | None) -> tuple[str, str | None]:
    import mimetypes
    from kristal.application.capture.inline_media import sniff_mime
    if isinstance(data, Path):
        p = data.expanduser()
        guessed = explicit_mime or mimetypes.guess_type(p.name)[0]
        if not guessed and p.is_file():
            with open(p, "rb") as fh:
                head = fh.read(32)
            guessed = sniff_mime(head, media_kind)
        return guessed or sniff_mime(b"", media_kind), explicit_name or p.name
    if isinstance(data, (bytes, bytearray, memoryview)):
        raw = bytes(data)
        return sniff_mime(raw[:32], media_kind, explicit_mime), explicit_name
    stream_name = explicit_name or (Path(str(getattr(data, "name"))).name if isinstance(getattr(data, "name", None), str) else None)
    guessed = explicit_mime or (mimetypes.guess_type(stream_name)[0] if stream_name else None)
    return guessed or sniff_mime(b"", media_kind), stream_name


def _prepare_sdk_media_blocks(items: list[dict[str, Any]], upload_fn: Any,
                              upload_batch_fn: Any = None) -> list[dict[str, Any]]:
    """SDK 客户端侧预处理（Kristal 与 KristalClient 共用）：允许在对话块、文档块或 media 原文的 `data` 中
    直接传本机 `Path`、`bytes` 或 `BinaryIO` 流，在客户端本地按 1 MiB 流式哈希并批量上传换取 `blob_id`，零大文件 Base64 膨胀。"""
    from kristal.application.capture.blobs import MAX_BATCH_BLOBS

    pending_uploads: list[dict[str, Any]] = []

    def queue_upload(target: dict[str, Any], media_kind: str) -> dict[str, Any]:
        data = target.get("data")
        if not _is_sdk_binary(data):
            return target
        out = dict(target)
        out.pop("data", None)
        mime, name = _infer_entry_meta(data, media_kind, out.get("mime_type"), out.get("name"))
        slot_idx = len(pending_uploads)
        pending_uploads.append({"data": data, "mime_type": mime, **({"name": name} if name else {})})
        out["_sdk_upload_slot"] = slot_idx
        out.setdefault("mime_type", mime)
        if name and media_kind != "__media_root__":
            out.setdefault("name", name)
        return out

    def convert_block(b: Any) -> Any:
        if not isinstance(b, Mapping) or b.get("type") not in ("image", "audio", "video", "file"):
            return b
        return queue_upload(dict(b), str(b["type"])) if _is_sdk_binary(b.get("data")) else b

    staged_items: list[dict[str, Any]] = []
    for it in items:
        payload = it.get("payload")
        if not isinstance(payload, Mapping):
            staged_items.append(it)
            continue
        kind = str(it.get("kind") or "")
        if kind == "conversation" and isinstance(payload.get("messages"), list):
            new_msgs = []
            changed = False
            for m in payload["messages"]:
                if isinstance(m, Mapping) and isinstance(m.get("content"), list):
                    nc = [convert_block(x) for x in m["content"]]
                    if nc != m["content"]:
                        changed = True
                        m = {**m, "content": nc}
                new_msgs.append(m)
            staged_items.append({**it, "payload": {**payload, "messages": new_msgs}} if changed else it)
        elif kind == "document":
            new_p = dict(payload)
            changed = False
            for field in ("content", "attachments"):
                if isinstance(new_p.get(field), list):
                    nc = [convert_block(x) for x in new_p[field]]
                    if nc != new_p[field]:
                        changed = True
                        new_p[field] = nc
            staged_items.append({**it, "payload": new_p} if changed else it)
        elif kind == "media":
            mtype = str(payload.get("media_type") or it.get("subtype") or "file")
            new_p = dict(payload)
            changed = False
            if _is_sdk_binary(new_p.get("data")):
                _, inferred_name = _infer_entry_meta(new_p["data"], mtype, new_p.get("mime_type"), new_p.get("title"))
                new_p = queue_upload(new_p, "__media_root__")
                # 修正 __media_root__ 的真实媒体类型用于 MIME 推断
                pending_uploads[new_p["_sdk_upload_slot"]]["mime_type"] = _infer_entry_meta(
                    pending_uploads[new_p["_sdk_upload_slot"]]["data"], mtype, payload.get("mime_type"), inferred_name
                )[0]
                new_p["mime_type"] = pending_uploads[new_p["_sdk_upload_slot"]]["mime_type"]
                if inferred_name and not new_p.get("title"):
                    new_p["title"] = inferred_name
                changed = True
            if isinstance(new_p.get("files"), list):
                nf = []
                for f in new_p["files"]:
                    if isinstance(f, Mapping) and _is_sdk_binary(f.get("data")):
                        nf.append(queue_upload(dict(f), mtype))
                        changed = True
                    else:
                        nf.append(f)
                new_p["files"] = nf
            staged_items.append({**it, "payload": new_p} if changed else it)
        else:
            staged_items.append(it)

    if not pending_uploads:
        return staged_items

    uploaded_results: list[dict[str, Any]] = []
    if upload_batch_fn is not None and len(pending_uploads) > 1:
        for start in range(0, len(pending_uploads), MAX_BATCH_BLOBS):
            chunk = pending_uploads[start:start + MAX_BATCH_BLOBS]
            uploaded_results.extend(upload_batch_fn(chunk))
    else:
        for entry in pending_uploads:
            uploaded_results.append(upload_fn(entry["data"], mime_type=entry["mime_type"], name=entry.get("name")))

    def fill_slot(d: Any) -> Any:
        if not isinstance(d, Mapping):
            return d
        if "_sdk_upload_slot" in d:
            out = dict(d)
            slot = out.pop("_sdk_upload_slot")
            out["ref"] = {"blob_id": uploaded_results[slot]["blob_id"]}
            return out
        return d

    final_items: list[dict[str, Any]] = []
    for it in staged_items:
        p = it.get("payload")
        if not isinstance(p, Mapping):
            final_items.append(it)
            continue
        k = str(it.get("kind") or "")
        if k == "conversation" and isinstance(p.get("messages"), list):
            msgs = [{**m, "content": [fill_slot(b) for b in m["content"]]}
                    if isinstance(m, Mapping) and isinstance(m.get("content"), list) else m
                    for m in p["messages"]]
            final_items.append({**it, "payload": {**p, "messages": msgs}})
        elif k == "document":
            np = dict(p)
            for field in ("content", "attachments"):
                if isinstance(np.get(field), list):
                    np[field] = [fill_slot(b) for b in np[field]]
            final_items.append({**it, "payload": np})
        elif k == "media":
            np = dict(fill_slot(p))
            if isinstance(np.get("files"), list):
                np["files"] = [fill_slot(f) for f in np["files"]]
            final_items.append({**it, "payload": np})
        else:
            final_items.append(it)
    return final_items

# 库形态默认不加载演示 mock 数据；生产流水线的静默期（默认 10 分钟）与记忆级防抖（默认 30 分钟）与服务端完全一致
LIBRARY_DEFAULTS = dict(mock_data_dir=None)


def _req(cls, **values: Any):
    """请求模型的校验失败和 HTTP 一样算 400 invalid_request（KristalError），不把 pydantic 的异常漏给调用方。"""
    from pydantic import ValidationError

    from kristal.domain.errors import invalid_request
    try:
        return cls(**values)
    except ValidationError as e:
        first = e.errors()[0]
        raise invalid_request(f"{'.'.join(str(x) for x in first['loc'])}：{first['msg']}",
                              errors=[{"loc": list(x["loc"]), "msg": x["msg"]} for x in e.errors()]) from None


_AGENT_ROLES = ("assistant", "system", "tool")
_ESSENTIAL = {"item.process", "observation.segment", "memory.consume", "memory.index",
              "life_timeline.assign", "social_graph.extract"}
_MAINTENANCE_TASKS = {"pipeline.sweep", "user.erase_recheck"}


def _essential(task) -> bool:
    """flush 默认等的任务：到写进去的内容能被读到为止（当天的叙事写好、社交图谱记忆写好、外部记忆框架同步完）。"""
    if task.name == "memory.build":
        return str(task.args.get("unit", "")).startswith(("day:", "ns:", "person:"))
    return task.name in _ESSENTIAL


def _now_local() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Kristal:
    """一个 Kristal 实例。用完调 close()，或者用 with。"""

    def __init__(self, config: str | Path | Mapping[str, Any] | None = None, *, app: str = "default",
                 account_domain: str = "default", master_key: Any = None, field_cipher: Any = None,
                 **settings: Any):
        from .infra import build_infra
        from .log_setup import setup_library_logging
        from .runtime import build_runtime
        values = {**(dict(config) if isinstance(config, Mapping) else {}), **settings}
        _model_sections = ("models", "stages", "multimodal", "asr", "jev", "embedding", "rerank")
        if isinstance(config, Mapping) and any(k in config for k in _model_sections):
            values["models_config"] = {k: config[k] for k in _model_sections if k in config}
            for k in _model_sections:
                values.pop(k, None)
        self.settings = settings_from(None if isinstance(config, Mapping) else config, **values)
        # 库形态的默认项只替代内置默认值：参数、环境变量、配置文件里给了的照用（优先级和服务端一样）
        given = self.settings.model_fields_set
        update = {k: v for k, v in LIBRARY_DEFAULTS.items() if k not in given}
        if "log_dir" not in given:   # 没指定：日志和数据放在一起
            update["log_dir"] = self.settings.data_path / "logs"
        self.settings = self.settings.model_copy(update=update)
        setup_library_logging(self.settings.log_dir, self.settings.log_level,
                              line_max_chars=self.settings.log_line_max_chars,
                              privacy_mode=self.settings.privacy_mode,
                              allowlist_users=self.settings.debug_allowlist_users)
        self._users_lock = threading.Lock()
        self._known_users: set[str] = set()
        self.infra = build_infra(self.settings)
        self.runtime = build_runtime(self.settings, self.infra, self.settings.public_base_url.rstrip("/"),
                                     master_key=master_key, field_cipher=field_cipher)
        self.services = self.runtime.services
        self.runtime.start(self.settings, self.infra)
        self.account_domain = account_domain
        self.app_id = self._ensure_app(app)
        self._closed = False

    # ---------------- 身份 ----------------

    def _ensure_app(self, app_id: str) -> str:
        from kristal.api.objects import AppIn
        if self.services.ctx.app(app_id) is None:
            # 库里注册的 app 都是第一方、有读全部类型的资格：别的 app 写的数据能不能读，仍按它的密级和授权判断
            self.services.admin.register_app(AppIn(app_id=app_id, name=app_id, owner="library",
                                                   account_domain=self.account_domain, trust="first_party",
                                                   read_scopes=["*/*"]))
        return app_id

    def app(self, app_id: str) -> "_AppView":
        """同一个实例里换一个 app 的身份（同一个账号域）：多个 app 的数据汇到同一个用户，各自的密级和授权照常生效。"""
        return _AppView(self, self._ensure_app(app_id))

    def _caller(self, user_id: str, app_id: str | None = None) -> Caller:
        if user_id and not user_id.startswith("_"):
            with self._users_lock:
                self._known_users.add(user_id)
        return Caller(app_id or self.app_id, self.account_domain, user_id, None, "aksk")

    # ---------------- 写入 ----------------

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
            source: Mapping[str, Any] | None = None, metadata: Mapping[str, Any] | None = None,
            _app: str | None = None) -> list[dict[str, Any]]:
        """写入一段对话（messages）、一篇笔记/文档（content）、单/多文件媒体（media）或协议原文列表（items），返回每条写入结果。

        - messages：对话消息列表，默认 subtype="transcript.ambient"，助手会话传 subtype="agent.session"；
        - content：笔记或文档正文（Markdown 字符串或 ContentBlock 列表，默认 subtype="note"，结构化文档传 subtype="doc"）；
        - media：单个媒体（Path / bytes / 二进制流 / blob_id）或同类型多文件列表（最多 20 个），支持附带 description / transcript / script；
        - 本地 Path / bytes / 二进制流均按 1 MiB 流式分块与 SHA256 秒传去重落入 Blob，零 Base64 内存膨胀。"""
        from kristal.api.capture.items import ItemsBatchRequest
        batch = [dict(x) for x in items or []]
        if messages is not None:
            batch.append(self._conversation(list(messages), external_id, thread_id, subtype or "transcript.ambient",
                                            visibility, title=title, context_info=context_info, source=source,
                                            metadata=metadata))
        if content is not None:
            batch.append(self._document(content, external_id, thread_id, subtype or "note", visibility,
                                        title=title, author=author, url=url, attachments=attachments,
                                        occurred_at=occurred_at, source=source, metadata=metadata))
        if media is not None:
            batch.append(self._media(
                media, external_id, thread_id, subtype, visibility,
                title=title, description=description, transcript=transcript, script=script,
                participants=participants, duration_ms=duration_ms, mime_type=mime_type,
                occurred_at=occurred_at, source=source, metadata=metadata,
            ))
        if not batch:
            raise ValueError("messages、content、media 和 items 至少给一个")
        batch = _prepare_sdk_media_blocks(
            batch,
            lambda d, *, mime_type, name=None: self.put_blob(d, user_id=user_id, mime_type=mime_type, name=name, _app=_app),
            lambda files: self.put_blobs(files, user_id=user_id, _app=_app),
        )
        req_kw: dict[str, Any] = {"items": batch}
        if defaults is not None:
            req_kw["defaults"] = dict(defaults)
        out = self.services.items.write_batch(self._caller(user_id, _app), _req(ItemsBatchRequest, **req_kw))
        return out["results"]

    @staticmethod
    def _norm_timed_doc(val: Mapping[str, Any] | Sequence[Mapping[str, Any]] | str | None) -> dict[str, Any] | None:
        if val is None:
            return None
        if isinstance(val, str):
            return {"text": val}
        if isinstance(val, Mapping):
            return dict(val)
        return {"segments": [dict(s) for s in val]}

    @staticmethod
    def _coerce_media_entry(entry: Any) -> dict[str, Any]:
        if _is_sdk_binary(entry):
            return {"data": entry}
        if isinstance(entry, str):
            s = entry.strip()
            if s.startswith("blob_"):
                return {"ref": {"blob_id": s}}
            if s.startswith(("http://", "https://")):
                return {"ref": {"url": s}}
            if s.startswith("data:"):
                return {"data": s}
            p = Path(s).expanduser()
            if p.exists() or s.startswith(("/", "./", "../", "~/")):
                return {"data": p}
            return {"data": s}
        if isinstance(entry, Mapping):
            d = dict(entry)
            if "blob_id" in d and "ref" not in d:
                d["ref"] = {"blob_id": d.pop("blob_id")}
            elif "url" in d and "ref" not in d and "data" not in d:
                d["ref"] = {"url": d.pop("url")}
            if isinstance(d.get("data"), str):
                ds = d["data"].strip()
                p = Path(ds).expanduser()
                if not ds.startswith("data:") and (p.exists() or ds.startswith(("/", "./", "../", "~/"))):
                    d["data"] = p
            if "transcript" in d and d["transcript"] is not None:
                d["transcript"] = Kristal._norm_timed_doc(d["transcript"])
            if "script" in d and d["script"] is not None:
                d["script"] = Kristal._norm_timed_doc(d["script"])
            return d
        raise TypeError("media 项必须是 Path、bytes、二进制可读流、blob_id 字符串或字典")

    @staticmethod
    def _infer_media_subtype(first_entry: Mapping[str, Any], explicit_subtype: str | None,
                             explicit_mime: str | None) -> str:
        if explicit_subtype:
            return explicit_subtype
        mime = str(explicit_mime or first_entry.get("mime_type") or "").lower()
        if not mime and isinstance(first_entry.get("data"), Path):
            import mimetypes
            mime = (mimetypes.guess_type(first_entry["data"].name)[0] or "").lower()
        if mime.startswith("image/"):
            return "image"
        if mime.startswith("audio/"):
            return "audio"
        if mime.startswith("video/"):
            return "video"
        return "file"

    @staticmethod
    def _media(media: Any, external_id: str | None, thread_id: str | None,
               subtype: str | None, visibility: str | None, *, title: str | None = None,
               description: str | None = None,
               transcript: Mapping[str, Any] | Sequence[Mapping[str, Any]] | str | None = None,
               script: Mapping[str, Any] | Sequence[Mapping[str, Any]] | str | None = None,
               participants: Sequence[Mapping[str, Any]] | None = None,
               duration_ms: int | None = None, mime_type: str | None = None,
               occurred_at: str | None = None, source: Mapping[str, Any] | None = None,
               metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
        is_multi = isinstance(media, (list, tuple))
        if is_multi:
            if not media:
                raise ValueError("media 列表不能为空")
            entries = [Kristal._coerce_media_entry(x) for x in media]
            resolved_sub = Kristal._infer_media_subtype(entries[0], subtype, mime_type)
            payload: dict[str, Any] = {"media_type": resolved_sub, "files": entries}
        else:
            single = Kristal._coerce_media_entry(media)
            resolved_sub = Kristal._infer_media_subtype(single, subtype, mime_type)
            payload = {"media_type": resolved_sub, **single}

        if mime_type is not None:
            payload["mime_type"] = mime_type
        if title is not None:
            payload["title"] = title
        if description is not None:
            payload["description"] = description
        if duration_ms is not None:
            payload["duration_ms"] = duration_ms
        if participants is not None:
            payload["participants"] = [dict(p) for p in participants]
        if transcript is not None:
            payload["transcript"] = Kristal._norm_timed_doc(transcript)
        if script is not None:
            payload["script"] = Kristal._norm_timed_doc(script)

        item: dict[str, Any] = {
            "schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": resolved_sub,
            "external_id": external_id or f"med-{uuid.uuid4().hex[:12]}",
            "occurred_at": occurred_at or _now_local(),
            "payload": payload,
        }
        if thread_id:
            item["thread_id"] = thread_id
        if visibility:
            item["visibility"] = visibility
        if source is not None:
            item["source"] = dict(source)
        if metadata is not None:
            item["metadata"] = dict(metadata)
        return item

    @staticmethod
    def _document(content: str | Sequence[Mapping[str, Any]], external_id: str | None, thread_id: str | None,
                  subtype: str, visibility: str | None, *, title: str | None = None,
                  author: str | None = None, url: str | None = None,
                  attachments: Sequence[Mapping[str, Any]] | None = None,
                  occurred_at: str | None = None, source: Mapping[str, Any] | None = None,
                  metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if isinstance(content, str):
            blocks: list[dict[str, Any]] = [{"type": "text", "format": "markdown", "text": content}]
        else:
            blocks = [{"type": "text", "format": "markdown", "text": str(b)} if isinstance(b, str) else dict(b)
                      for b in content]
        if not blocks:
            raise ValueError("content 不能为空")
        payload: dict[str, Any] = {"content": blocks}
        if title is not None:
            payload["title"] = title
        if author is not None:
            payload["author"] = author
        if url is not None:
            payload["url"] = url
        if attachments is not None:
            payload["attachments"] = [dict(a) for a in attachments]
        item: dict[str, Any] = {
            "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": subtype,
            "external_id": external_id or f"doc-{uuid.uuid4().hex[:12]}",
            "occurred_at": occurred_at or _now_local(),
            "payload": payload,
        }
        if thread_id:
            item["thread_id"] = thread_id
        if visibility:
            item["visibility"] = visibility
        if source is not None:
            item["source"] = dict(source)
        if metadata is not None:
            item["metadata"] = dict(metadata)
        return item

    @staticmethod
    def _conversation(messages: list[Mapping[str, Any]], external_id: str | None, thread_id: str | None,
                      subtype: str, visibility: str | None, *, title: str | None = None,
                      context_info: Mapping[str, Any] | None = None, source: Mapping[str, Any] | None = None,
                      metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if not messages:
            raise ValueError("messages 不能为空")
        now = _now_local()
        keep = ("system", "tool") if subtype.startswith("transcript.") else _AGENT_ROLES   # 转写保留 system/tool 供观察层过滤，无助手角色
        msgs = []
        for i, m in enumerate(messages):
            role = m.get("role")
            role = role if role == "user" or role in keep else "participant"
            raw_content = m.get("content")
            if raw_content is None:
                content: list[dict[str, Any]] = []
            elif isinstance(raw_content, list):
                content = [dict(b) for b in raw_content]
            else:
                content = [{"type": "text", "text": str(raw_content)}]
            msg: dict[str, Any] = {"id": str(m.get("id") or f"m{i}"), "role": role, "at": m.get("at") or now,
                                   "content": content}
            for opt_key in ("message_type", "thinking", "tool_calls", "tool_call_id", "is_error", "model", "usage",
                            "visibility"):
                if m.get(opt_key) is not None:
                    msg[opt_key] = m[opt_key]
            if isinstance(m.get("sender"), Mapping):
                msg["sender"] = dict(m["sender"])
            elif role in ("user", "participant"):
                sender: dict[str, Any] = {"id": "user" if role == "user" else str(m.get("name") or m.get("role") or "other")}
                if m.get("name"):
                    sender["name"] = str(m["name"])
                if m.get("person_id") is not None or "person_id" in m:
                    sender["person_id"] = m["person_id"]
                msg["sender"] = sender
            msgs.append(msg)
        payload: dict[str, Any] = {"messages": msgs}
        if title is not None:
            payload["title"] = title
        if context_info is not None:
            payload["context_info"] = dict(context_info)
        item: dict[str, Any] = {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": subtype,
                                "external_id": external_id or f"conv-{uuid.uuid4().hex[:12]}",
                                "occurred_at": msgs[0]["at"], "payload": payload}
        if thread_id:
            item["thread_id"] = thread_id
        if visibility:
            item["visibility"] = visibility
        if source is not None:
            item["source"] = dict(source)
        if metadata is not None:
            item["metadata"] = dict(metadata)
        return item

    def _target_users(self, user_id: str | None) -> list[str]:
        if user_id:
            return [user_id]
        with self._users_lock:
            users = set(self._known_users)
        q = self.runtime.queue
        if q is not None and hasattr(q, "active_users"):
            users |= q.active_users(self.account_domain)
        return sorted(users)

    def flush(self, timeout: float = 600, *, full: bool = False, horizon: float = 120,
              user_id: str | None = None, memory_types: list[str] | None = None) -> bool:
        """主动追平后台记忆生产（与 HTTP 的 POST /v1/memories:flush 同源）：
        强制闭合未收尾的素材线、追平各记忆类型的消费与前置提取游标、重建全部脏单元并刷新向量索引。
        平时后台维持 30 分钟级防抖合并节奏；调 flush 时无视静默与防抖窗口立即追平。
        full=True 时额外催熟并等待人物画像、画像解读、事件整理等长尾后台任务全部完成，适合测试和一次性导入。
        返回是不是在超时前做完了。"""
        from kristal.api.memory.flush import MemoryFlushRequest

        if self.runtime.pipeline is None:
            return True
        q = self.runtime.queue
        end = time.time() + timeout
        mf = self.services.memory_flush
        if mf is not None:
            req = _req(MemoryFlushRequest, memory_types=memory_types)
            while True:
                if time.time() >= end:
                    return False
                targets = self._target_users(user_id)
                running: list[tuple[str, str]] = []
                for uid in targets:
                    out = mf.flush(self._caller(uid), req)
                    if out["status"] == "failed":
                        return False
                    if out["status"] == "running":
                        running.append((uid, out["flush_id"]))
                if not running:
                    if set(self._target_users(user_id)) <= set(targets):
                        break
                    continue
                while running:
                    if time.time() >= end:
                        return False
                    still: list[tuple[str, str]] = []
                    for uid, fid in running:
                        st = mf.get_flush(self._caller(uid), fid)
                        if st["status"] == "failed":
                            return False
                        if st["status"] == "running":
                            still.append((uid, fid))
                    if still:
                        time.sleep(0.05)
                    running = still

        if q is None or not hasattr(q, "quiet"):
            return True

        if not full:
            check_horizon = 0.0 if mf is not None else horizon
            while time.time() < end:
                if q.quiet(check_horizon, _essential):
                    return True
                time.sleep(0.05)
            return False

        def _full_wanted(task) -> bool:
            if task.name in _MAINTENANCE_TASKS:
                return False
            if user_id and task.args.get("user_id") and task.args.get("user_id") != user_id:
                return False
            return True

        full_horizon = max(horizon, 365 * 86400.0)
        quiet_since: float | None = None
        while time.time() < end:
            if hasattr(q, "promote_due"):
                q.promote_due(_full_wanted)
            if q.quiet(full_horizon, _full_wanted):
                quiet_since = quiet_since or time.time()
                if time.time() - quiet_since >= 0.2:
                    return True
            else:
                quiet_since = None
            time.sleep(0.05)
        return False

    # ---------------- 读取 ----------------

    def context(self, user_id: str, query: str | None = None, *, conversation: Iterable[Mapping[str, str]] | None = None,
                recipe: str | None = None, memory_types: list[str] | None = None,
                time_range: Mapping[str, str] | None = None, include_segments: bool | None = None,
                purpose: str | None = None, _app: str | None = None) -> dict[str, Any]:
        """统一消费：按问题（可选）跨记忆类型组装上下文包（docs/api.md §7）。"""
        from kristal.api.memory.context import ContextQueryRequest
        req = _req(ContextQueryRequest, query=query, recipe=recipe, memory_types=memory_types, time_range=time_range,
                   include_segments=include_segments,
                   conversation=[dict(t) for t in conversation] if conversation else None,
                   access=Access(purpose=purpose) if purpose else None)
        return self.services.context.query(self._caller(user_id, _app), req)

    def memories(self, user_id: str, *, levels: list[str] | None = None, time_range: Mapping[str, str] | None = None,
                 limit: int | None = None, cursor: str | None = None, include_segments: bool = False,
                 _app: str | None = None) -> dict[str, Any]:
        """人生叙事按时间列出（日 / 月 / 年，docs/api.md §9）。"""
        from kristal.api.memory.types.life_timeline import LifeTimelineListRequest
        req = _req(LifeTimelineListRequest, levels=levels, time_range=time_range, limit=limit, cursor=cursor,
                   include_segments=include_segments or None)
        return self.services.life_timeline.list(self._caller(user_id, _app), req)

    def social_graph(self, user_id: str, *, tie_strengths: list[str] | None = None,
                     _app: str | None = None) -> dict[str, Any]:
        """社交图谱记忆的属性图视图 {nodes, edges}（docs/api.md §9.5）。"""
        from kristal.api.memory.types.social_graph import SocialGraphViewRequest
        req = _req(SocialGraphViewRequest, tie_strengths=tie_strengths)
        return self.services.social_graph.graph(self._caller(user_id, _app), req)

    def social_memories(self, user_id: str, *, tie_strengths: list[str] | None = None,
                        relation_query: str | None = None, limit: int | None = None, cursor: str | None = None,
                        include_segments: bool = False, _app: str | None = None) -> dict[str, Any]:
        """社交图谱角色记忆列表（docs/api.md §9.5）。"""
        from kristal.api.memory.types.social_graph import SocialGraphListRequest
        req = _req(SocialGraphListRequest, tie_strengths=tie_strengths, relation_query=relation_query, limit=limit,
                   cursor=cursor, include_segments=include_segments or None)
        return self.services.social_graph.list(self._caller(user_id, _app), req)

    def trace(self, user_id: str, memory_id: str, _app: str | None = None) -> dict[str, Any]:
        """溯源：任意记忆类型的 memory_id → 它的段 → 段的原文。"""
        from kristal.api.capture.items import ItemsGetRequest
        from kristal.api.memory.types.life_timeline import LifeTimelineGetRequest
        from kristal.api.memory.types.social_graph import SocialGraphGetRequest
        from kristal.application.support import partial
        caller = self._caller(user_id, _app)
        got = self.services.life_timeline.get(caller, _req(LifeTimelineGetRequest, memory_ids=[memory_id],
                                                           include_segments=True))
        if not got.get("memories") and not got.get("withheld"):
            got = self.services.social_graph.get(caller, _req(SocialGraphGetRequest, memory_ids=[memory_id],
                                                              include_segments=True))
        if not got.get("memories") and not got.get("withheld") and self.services.authorization.memories is not None:
            reader = self.services.authorization.memories
            scope = reader.scope(caller, None)
            readable, held = reader.by_ids(scope, [memory_id])
            if readable or held:
                mems, segs = reader.render(scope, readable, True)
                withheld = reader.withheld(scope, held, "context")
                got = partial(withheld, memories=mems, segments=segs or [])
        ids = sorted({i["item_id"] for m in got.get("memories", []) for s in m.get("sources", [])
                      for i in s.get("items", [])})
        items = self.services.items.get_many(caller, ItemsGetRequest(item_ids=ids))["items"] if ids else []
        return {**got, "items": items}

    # ---------------- 发现与目录 ----------------

    def types(self, *, kind: str | None = None, subtype: str | None = None,
              _app: str | None = None) -> dict[str, Any]:
        """支持的数据类型清单（平台标准类型 + 当前 app 自定义类型）。"""
        caller = Caller(_app or self.app_id, self.account_domain, None, None, "aksk")
        return self.services.config.types(caller, kind, subtype)

    def origins(self) -> dict[str, Any]:
        """标准数据源（source.origin）清单。"""
        return self.services.config.origins()

    def memory_types(self) -> dict[str, Any]:
        """当前实例已启用的记忆切面及其订阅的数据范围（sources）。"""
        return self.services.config.memory_types()

    def catalog(self, user_id: str, *, owner_app_id: str | None = None, scope: str | None = None,
                limit: int = 50, cursor: str | None = None, _app: str | None = None) -> dict[str, Any]:
        """该用户名下实际有哪些 (owner_app_id, kind, subtype) 类别的数据、条数与时间范围。"""
        from kristal.application.support import clamp_limit
        return self.services.authorization.catalog(self._caller(user_id, _app), owner_app_id, scope,
                                                   clamp_limit(limit), cursor)

    # ---------------- 多模态文件（流式防大文件占内存） ----------------

    def put_blob(self, data: bytes | bytearray | memoryview | str | Path | BinaryIO, *, user_id: str,
                 mime_type: str, name: str | None = None, _app: str | None = None) -> dict[str, Any]:
        """上传或落盘多模态文件（支持本地路径、文件流或字节，按 1 MiB 分块流式处理与 SHA256 秒传去重）。"""
        from kristal.application.capture.blobs import MAX_BLOB_BYTES
        caller = self._caller(user_id, _app)
        if isinstance(data, (bytes, bytearray, memoryview)):
            raw = bytes(data)
            sha = hashlib.sha256(raw).hexdigest()
            chunks: Iterable[bytes] = (raw[i : i + _BLOB_CHUNK] for i in range(0, len(raw), _BLOB_CHUNK))
            return self.services.blobs.put_direct(caller, chunks, mime_type=mime_type, name=name,
                                                  known_size=len(raw), known_sha256=sha)
        if isinstance(data, (str, Path)):
            path = Path(data).expanduser()
            if not path.is_file():
                raise FileNotFoundError(f"文件不存在：{path}")
            size, sha = _file_sha256(path, MAX_BLOB_BYTES)
            return self.services.blobs.put_direct(caller, _file_chunks(path), mime_type=mime_type,
                                                  name=name or path.name, known_size=size, known_sha256=sha)
        if hasattr(data, "read"):
            stream_chunks = iter(lambda: data.read(_BLOB_CHUNK), b"")
            return self.services.blobs.put_direct(caller, stream_chunks, mime_type=mime_type, name=name)
        raise TypeError("data 必须是 bytes、文件路径（str / Path）或二进制可读流")

    def put_blobs(self, files: Sequence[Mapping[str, Any]], *, user_id: str,
                  _app: str | None = None) -> list[dict[str, Any]]:
        """批量流式上传多个多模态文件（单次最多 20 个）。每项包含 data、mime_type 及可选 name。"""
        from kristal.application.capture.blobs import MAX_BATCH_BLOBS
        from kristal.domain.errors import invalid_request, too_large
        if not files:
            raise invalid_request("files 不能为空")
        if len(files) > MAX_BATCH_BLOBS:
            raise too_large(f"单次最多上传 {MAX_BATCH_BLOBS} 个文件", limit=MAX_BATCH_BLOBS)
        for i, entry in enumerate(files):
            if "data" not in entry or "mime_type" not in entry:
                raise invalid_request(f"files[{i}] 必须包含 data 和 mime_type")
        return [
            self.put_blob(entry["data"], user_id=user_id, mime_type=entry["mime_type"], name=entry.get("name"),
                          _app=_app)
            for entry in files
        ]

    def blob(self, user_id: str, blob_id: str, *, purpose: str | None = None,
             _app: str | None = None) -> dict[str, Any]:
        """读取文件元信息（本地存储时附带磁盘只读路径 path，0 字节读入内存）。"""
        access = Access(purpose=purpose) if purpose else None
        return self.services.blobs.local_meta(self._caller(user_id, _app), blob_id, access)

    @contextmanager
    def open_blob(self, user_id: str, blob_id: str, *, purpose: str | None = None,
                  _app: str | None = None) -> Iterator[BinaryIO]:
        """以二进制流方式打开文件内容（适合大音频/视频流式读取）。"""
        access = Access(purpose=purpose) if purpose else None
        stream = self.services.blobs.open_stream(self._caller(user_id, _app), blob_id, access)
        try:
            yield stream
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()

    def read_blob(self, user_id: str, blob_id: str, *, purpose: str | None = None,
                  _app: str | None = None) -> bytes:
        """读取文件完整字节内容（适合图片、小附件；大文件请用 blob()['path'] 或 open_blob()）。"""
        with self.open_blob(user_id, blob_id, purpose=purpose, _app=_app) as stream:
            return stream.read()

    # ---------------- 观察段（Segment 纵切面） ----------------

    def segments(self, user_id: str, *, kinds: list[str] | None = None, subtypes: list[str] | None = None,
                 owner_app_ids: list[str] | None = None, thread_ids: list[str] | None = None,
                 observation_ids: list[str] | None = None, person_ids: list[str] | None = None,
                 time_range: Mapping[str, str] | None = None, include_entries: bool = True,
                 order: str = "desc", page: int = 1, page_size: int = 20, purpose: str | None = None,
                 _app: str | None = None) -> dict[str, Any]:
        """按类型、人物、素材线与时间范围分页查询观察段（docs/api.md §5）。"""
        from kristal.api.observation.segments import SegmentsListRequest
        req = _req(SegmentsListRequest, kinds=kinds, subtypes=subtypes, owner_app_ids=owner_app_ids,
                   thread_ids=thread_ids, observation_ids=observation_ids, person_ids=person_ids,
                   time_range=time_range, include_entries=include_entries, order=order, page=page,
                   page_size=page_size, access=Access(purpose=purpose) if purpose else None)
        return self.services.segments.list(self._caller(user_id, _app), req)

    def get_segments(self, user_id: str, segment_ids: Sequence[str], *, purpose: str | None = None,
                     _app: str | None = None) -> dict[str, Any]:
        """按 segment_id 批量读取完整观察段详情。"""
        from kristal.api.observation.segments import SegmentsGetRequest
        req = _req(SegmentsGetRequest, segment_ids=list(segment_ids),
                   access=Access(purpose=purpose) if purpose else None)
        return self.services.segments.get_many(self._caller(user_id, _app), req)

    # ---------------- 原文（Item 纵切面） ----------------

    def items(self, user_id: str, *, kinds: list[str] | None = None, subtypes: list[str] | None = None,
              owner_app_ids: list[str] | None = None, origins: list[str] | None = None,
              device_ids: list[str] | None = None, thread_ids: list[str] | None = None,
              external_ids: list[str] | None = None, time_range: Mapping[str, str] | None = None,
              include_payload: bool = True, order: str = "desc", page: int = 1, page_size: int = 20,
              purpose: str | None = None, _app: str | None = None) -> dict[str, Any]:
        """按类型、来源、会话线与时间范围分页查询原始 Item（docs/api.md §5）。"""
        from kristal.api.capture.items import ItemsListRequest
        req = _req(ItemsListRequest, kinds=kinds, subtypes=subtypes, owner_app_ids=owner_app_ids, origins=origins,
                   device_ids=device_ids, thread_ids=thread_ids, external_ids=external_ids, time_range=time_range,
                   include_payload=include_payload, order=order, page=page, page_size=page_size,
                   access=Access(purpose=purpose) if purpose else None)
        return self.services.items.list(self._caller(user_id, _app), req)

    def get_items(self, user_id: str, item_ids: Sequence[str], *, purpose: str | None = None,
                  _app: str | None = None) -> dict[str, Any]:
        """按 item_id 批量读取原始 Item。"""
        from kristal.api.capture.items import ItemsGetRequest
        req = _req(ItemsGetRequest, item_ids=list(item_ids), access=Access(purpose=purpose) if purpose else None)
        return self.services.items.get_many(self._caller(user_id, _app), req)

    def item(self, user_id: str, item_id: str, *, purpose: str | None = None,
             _app: str | None = None) -> dict[str, Any]:
        """按 item_id 读取单条原始 Item。"""
        return self.services.items.get(self._caller(user_id, _app), item_id,
                                       Access(purpose=purpose) if purpose else Access())

    def persons(self, user_id: str, _app: str | None = None) -> dict[str, Any]:
        """这个用户的社交图谱里的人物。"""
        return self.services.persons.list(self._caller(user_id, _app), None, None, None, 100, None)

    def person(self, user_id: str, person_id: str = "me", _app: str | None = None) -> dict[str, Any]:
        """一个人物（含画像）；me 是用户本人。"""
        return self.services.persons.get(self._caller(user_id, _app), person_id)

    def audit(self, user_id: str, *, limit: int = 50, cursor: str | None = None, _app: str | None = None
              ) -> dict[str, Any]:
        """谁在什么时候读写了这个用户的哪些数据。"""
        return self.services.observe.audit(self._caller(user_id, _app), None, None, None, None, None, limit, cursor)

    def delete_user(self, user_id: str) -> dict[str, Any]:
        """注销：删除这个用户的全部原文、观察、记忆、人物。"""
        from kristal.api.platform.admin import UserDeleteRequest
        with self._users_lock:
            self._known_users.discard(user_id)
        return self.services.admin.delete_user(UserDeleteRequest(account_domain=self.account_domain, user_id=user_id))

    # ---------------- 生命周期 ----------------

    def close(self) -> None:
        if getattr(self, "_closed", True):
            return
        self._closed = True
        self.runtime.stop()
        self.infra.close()

    def __enter__(self) -> "Kristal":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __del__(self) -> None:  # 忘了 close：至少把租约放掉
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass


class _AppView:
    """Kristal.app(...) 返回的视图：同一个实例，换一个 app 的身份调用。"""

    def __init__(self, k: Kristal, app_id: str):
        self._k, self.app_id = k, app_id

    def add(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return self._k.add(*a, _app=self.app_id, **kw)

    def flush(self, *a: Any, **kw: Any) -> bool:
        return self._k.flush(*a, **kw)

    def context(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.context(*a, _app=self.app_id, **kw)

    def memories(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.memories(*a, _app=self.app_id, **kw)

    def social_graph(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.social_graph(*a, _app=self.app_id, **kw)

    def social_memories(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.social_memories(*a, _app=self.app_id, **kw)

    def trace(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.trace(*a, _app=self.app_id, **kw)

    def types(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.types(*a, _app=self.app_id, **kw)

    def catalog(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.catalog(*a, _app=self.app_id, **kw)

    def put_blob(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.put_blob(*a, _app=self.app_id, **kw)

    def put_blobs(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return self._k.put_blobs(*a, _app=self.app_id, **kw)

    def blob(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.blob(*a, _app=self.app_id, **kw)

    def open_blob(self, *a: Any, **kw: Any):
        return self._k.open_blob(*a, _app=self.app_id, **kw)

    def read_blob(self, *a: Any, **kw: Any) -> bytes:
        return self._k.read_blob(*a, _app=self.app_id, **kw)

    def segments(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.segments(*a, _app=self.app_id, **kw)

    def get_segments(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.get_segments(*a, _app=self.app_id, **kw)

    def items(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.items(*a, _app=self.app_id, **kw)

    def get_items(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.get_items(*a, _app=self.app_id, **kw)

    def item(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.item(*a, _app=self.app_id, **kw)

    def persons(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.persons(*a, _app=self.app_id, **kw)

    def person(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.person(*a, _app=self.app_id, **kw)

    def audit(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.audit(*a, _app=self.app_id, **kw)
