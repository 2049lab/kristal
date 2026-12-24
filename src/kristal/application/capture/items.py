"""写入、溯源、删除：docs/api.md §4–§6。

多副本并发：Item 按幂等键插入，撞键说明别的实例刚写过，改走更新；更新带 version 条件，失败重读重试
（AGENTS §4.1）。写入只做同步能完成的事（校验、保存原文），之后的处理交给生产链路（pipeline.items_written，整批一次投递）。
删除 = 覆盖成空（concepts §6.7）：已归入素材线的打删除墓碑并立即让出幂等键、交给 T2 作废重切；同一 external_id 再写入时直接新建。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from kristal.api.capture.items import (DataDeleteRequest, ItemsBatchRequest, ItemsGetRequest, ItemsListRequest,
                                          ReprocessRequest, SetVisibilityRequest)
from kristal.api.common import Access, Caller, bounds_of
from kristal.api.objects import ItemIn
from kristal.domain import timeutil
from kristal.domain.access.reading import Decision, judge_item, view_item
from kristal.domain.capture.file_formats import classify_supported_file
from kristal.domain.capture.repositories import blob_refs
from kristal.domain.capture.threads import check_thread_consistent, check_thread_id, default_thread_id
from kristal.domain.capture.validation import MEDIA_MAX_BYTES_BY_TYPE, check_sizes, validate_payload, validate_schema
from kristal.domain.errors import DomainError, conflict, forbidden, invalid_request, not_found, too_large
from kristal.domain.models import (STAGES, VISIBILITY_STRICTNESS, ItemRecord, Kind, StageStatus, Visibility,
                                      VisibilitySource, stricter_visibility)
from kristal.domain.scopes import custom_prefix_owner, subtype_matches, valid_name
from kristal.infrastructure.telemetry.logs import step

from ..support import (AppContext, WithheldCollector, audit, decision_of, item_out, partial, read_ctx,
                       reader_app, require_scope, require_user)
from .blobs import store_blob_bytes
from .inline_media import extract_inline_media

MAX_BATCH = 100
MAX_BATCH_BYTES = 20 * 1024 * 1024
MAX_GET_MANY = 50
DELETE_PAGE = 500  # 按条件删除时每页读多少条原文【初值】
WRITE_RETRIES = 3


def _pydantic_path(err: ValidationError) -> str:
    loc = err.errors()[0].get("loc", ())
    return "$" + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in loc)


class _Retry(Exception):
    """乐观并发失败：别的实例刚改过这条，重读后重试。"""


class ItemAppService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    # ================= 写入 =================
    def write_batch(self, caller: Caller, req: ItemsBatchRequest, trace: str = "-") -> dict:
        require_scope(caller, "items:write")
        domain, user = require_user(caller)
        if len(req.items) > MAX_BATCH:
            raise too_large(f"单次最多 {MAX_BATCH} 条", limit=MAX_BATCH)
        if len(json.dumps(req.model_dump(), ensure_ascii=False).encode()) > MAX_BATCH_BYTES:
            raise too_large("单次请求超过 20 MiB")
        # 写入背压（concepts §6.9）：先计数再保存，超过硬上限整批拒绝；超过软上限这批的后续处理走批量车道
        lane = self.ctx.pipeline.admit_write(domain, user, len(req.items)) if self.ctx.pipeline is not None else None
        results, written = [], []
        for n, raw in enumerate(req.items, 1):
            merged = {**(req.defaults or {}), **raw}  # 顶层字段整字段覆盖，不深度合并
            ext = merged.get("external_id") if isinstance(merged.get("external_id"), str) else ""
            try:
                res, rec = self._write_with_retry(caller, domain, user, merged)
                results.append(res)
                if rec is not None:
                    written.append(rec)
                step("保存原文", f"第 {n}/{len(req.items)} 条 {ext}：{res['status']}" +
                     (f"，{res['item_id']} 第 {res['version']} 版" if res.get("item_id") else "") +
                     ("，内容变了、进入生产链路" if rec is not None else "，内容没变、不重新处理"),
                     input=merged, result=res, saved=rec)
            except DomainError as e:
                results.append({"external_id": ext, "status": "rejected", "error": e.to_error()})
                step("保存原文", f"第 {n}/{len(req.items)} 条 {ext}：拒收（{e.code}：{e.message}）", _level="WARNING",
                     input=merged, error=e.to_error())
        self._after_write(written, trace, lane)  # 先全部存完再处理：一批里的多个文件一起进入生产链路
        by = {k: sum(r["status"] == k for r in results) for k in ("accepted", "updated", "duplicate", "rejected")}
        step("汇总", f"共 {len(results)} 条：新增 {by['accepted']}、更新 {by['updated']}、重复 {by['duplicate']}、拒收 {by['rejected']}，"
             f"{len(written)} 条进入生产链路", app_id=caller.app_id, user_id=user, counts=by,
             to_pipeline=[(r.item_id, r.version) for r in written], lane=lane)
        return {"results": results}

    def _write_with_retry(self, caller: Caller, domain: str, user: str, raw: dict[str, Any]):
        for attempt in range(WRITE_RETRIES):
            try:
                return self._write_one(caller, domain, user, raw)
            except _Retry:
                step("保存原文", f"并发冲突（别的实例刚写过这条），重读后第 {attempt + 2} 次重试", external_id=raw.get("external_id"),
                     attempt=attempt + 1)
        raise conflict("这条数据正在被并发修改，请稍后重试")

    def _after_write(self, recs: list[ItemRecord], trace: str, lane=None) -> None:
        """写入后：说话人、提到的人的归属（规则、不调模型，整批一次写库）+ 整批交给生产链路（一次批量投递）。"""
        if recs:
            self.ctx.people.attribute(recs)
        if self.ctx.pipeline is not None:
            if recs:
                self.ctx.pipeline.items_written(recs, trace, lane)
            return
        from ..pipeline.item_flow import process_item
        for rec in recs:
            process_item(self.ctx, rec)

    def _check_envelope(self, caller: Caller, it: ItemIn) -> dict[str, Any] | None:
        if not valid_name(it.subtype):
            raise DomainError(422, "schema_invalid", "subtype 写法不对", {"path": "$.subtype"})
        owner = custom_prefix_owner(it.subtype)
        type_def = self.ctx.types.get(f"{it.kind}/{it.subtype}")
        if owner is not None:
            if not owner:
                raise DomainError(422, "schema_invalid", "subtype 写法不对", {"path": "$.subtype"})
            if owner != caller.app_id:
                raise forbidden("只能写本 app 的自定义类型 x.<app_id>.*", path="$.subtype")
        elif type_def is None:
            raise DomainError(422, "schema_invalid", "标准 subtype 不在平台清单里", {"path": "$.subtype"})
        origin = it.source.origin if it.source else None
        if origin is not None:
            if not valid_name(origin):
                raise DomainError(422, "schema_invalid", "source.origin 写法不对", {"path": "$.source.origin"})
            o_owner = custom_prefix_owner(origin)
            if o_owner is not None:
                if not o_owner:
                    raise DomainError(422, "schema_invalid", "source.origin 写法不对", {"path": "$.source.origin"})
                if o_owner != caller.app_id:
                    raise forbidden("只能写本 app 的自定义来源 x.<app_id>.*", path="$.source.origin")
        return type_def

    def _peek_blob_head(self, blob) -> bytes:
        lp = self.ctx.blob_storage.local_path(blob)
        if lp is not None and lp.is_file():
            with open(lp, "rb") as fh:
                return fh.read(16)
        if blob.size <= 4096:
            data = self.ctx.blob_storage.read(blob)
            return (data or b"")[:16]
        stream = self.ctx.blob_storage.open_read(blob)
        if stream is not None:
            try:
                return stream.read(16)
            finally:
                stream.close()
        return b""

    def _validate_media_blob(self, media_type: str, blob, payload: dict[str, Any] | None = None) -> None:
        if blob.size <= 0:
            raise DomainError(422, "schema_invalid", f"媒体文件 {blob.blob_id} 不能为空（0 字节）", {"path": "$.payload"})
        cap = MEDIA_MAX_BYTES_BY_TYPE.get(media_type)
        if cap is not None and blob.size > cap:
            raise too_large(f"{media_type} 文件超过单文件上限 {cap // (1024 * 1024)} MiB", limit=cap)
        head = self._peek_blob_head(blob)
        if media_type == "file":
            hint_name = blob.name
            if not hint_name and isinstance(payload, dict):
                hint_name = payload.get("title") if isinstance(payload.get("title"), str) else None
                for f in (payload.get("files") or []):
                    if isinstance(f, dict) and (f.get("ref") or {}).get("blob_id") == blob.blob_id and f.get("name"):
                        hint_name = f["name"]
                        break
            hint_mime = blob.mime_type
            if (not hint_mime or hint_mime == "application/octet-stream") and isinstance(payload, dict):
                if isinstance(payload.get("mime_type"), str):
                    hint_mime = payload["mime_type"]
            classify_supported_file(hint_name, hint_mime, head, path="$.payload")
            return
        mime = (blob.mime_type or "").lower().split(";")[0].strip()
        if media_type == "image":
            ok_mime = mime.startswith("image/") or mime in ("", "application/octet-stream")
        elif media_type == "audio":
            ok_mime = mime.startswith("audio/") or mime in ("", "application/octet-stream", "application/ogg",
                                                            "video/mp4", "video/webm")
        else:  # video
            ok_mime = mime.startswith("video/") or mime in ("", "application/octet-stream")
        if not ok_mime:
            raise DomainError(422, "schema_invalid",
                              f"媒体类型 {media_type} 与文件 MIME {blob.mime_type!r} 不匹配", {"path": "$.payload"})

        if not head:
            return
        is_img_head = head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")) or (
            head.startswith(b"RIFF") and head[8:12] == b"WEBP"
        )
        is_pdf_head = head.startswith(b"%PDF-")
        is_pure_aud_head = (head.startswith(b"RIFF") and head[8:12] == b"WAVE") or head.startswith(
            (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"fLaC")
        )
        is_mp4_head = len(head) >= 12 and head[4:8] == b"ftyp"
        if media_type == "image" and (is_pdf_head or is_pure_aud_head or is_mp4_head):
            raise DomainError(422, "schema_invalid", f"文件 {blob.blob_id} 文件头不是有效图片格式", {"path": "$.payload"})
        if media_type == "audio" and (is_img_head or is_pdf_head):
            raise DomainError(422, "schema_invalid", f"文件 {blob.blob_id} 文件头不是有效音频格式", {"path": "$.payload"})
        if media_type == "video" and (is_img_head or is_pdf_head or is_pure_aud_head):
            raise DomainError(422, "schema_invalid", f"文件 {blob.blob_id} 文件头不是有效视频格式", {"path": "$.payload"})

    def _check_payload(self, caller: Caller, domain: str, user: str, it: ItemIn, type_def: dict[str, Any] | None) -> None:
        validate_payload(it.kind, it.payload, it.occurred_at, subtype=it.subtype)
        if type_def and type_def.get("schema"):
            validate_schema(it.payload, type_def["schema"])
        media_type = str(it.payload.get("media_type") or "") if it.kind == Kind.MEDIA else ""
        for bid in blob_refs(it.payload):
            b = self.ctx.blobs.get(bid)
            if b is None or b.status != "ready":
                raise DomainError(422, "schema_invalid", f"引用的文件 {bid} 不存在或未上传完成", {"path": "$.payload"})
            if (b.account_domain, b.user_id, b.owner_app_id) != (domain, user, caller.app_id):
                raise forbidden(f"不能引用别的 app 或别的用户的文件 {bid}")
            if media_type:
                self._validate_media_blob(media_type, b, it.payload)

    def _visibility(self, caller: Caller, it: ItemIn) -> tuple[Visibility, VisibilitySource]:
        if it.visibility:
            if it.visibility == Visibility.SESSION and it.kind != Kind.CONVERSATION:
                return Visibility.ONCE, VisibilitySource.ADJUSTED
            return Visibility(it.visibility), VisibilitySource.DECLARED
        tc = (self.ctx.profiles.get(caller.app_id).get("types") or {}).get(f"{it.kind}/{it.subtype}") or {}
        if tc.get("default_visibility"):
            return Visibility(tc["default_visibility"]), VisibilitySource.DECLARED
        return Visibility.APP, VisibilitySource.DEFAULT

    @staticmethod
    def _tighten_messages(payload: dict[str, Any], item_vis: str) -> None:
        for m in payload.get("messages", []):
            if "visibility" in m:
                m["visibility"] = stricter_visibility(m["visibility"], item_vis)

    def _write_one(self, caller: Caller, domain: str, user: str, raw: dict[str, Any]):
        try:
            it = ItemIn.model_validate(raw)
        except ValidationError as e:
            first = e.errors()[0]
            loc = [p for p in first.get("loc", ()) if isinstance(p, str)]
            msg = f"{loc[-1]} 必填" if first.get("type") == "missing" and loc else first.get("msg", "不符合协议")
            raise DomainError(422, "schema_invalid", msg, {"path": _pydantic_path(e)})
        type_def = self._check_envelope(caller, it)
        extracted_payload = extract_inline_media(
            it.kind,
            it.payload,
            lambda b, mime, name: store_blob_bytes(self.ctx, domain, user, caller.app_id, b, mime, name).blob_id,
        )
        if extracted_payload is not it.payload:
            it = it.model_copy(update={"payload": extracted_payload})
            raw = {**raw, "payload": extracted_payload}
        check_sizes(raw)
        self._check_payload(caller, domain, user, it, type_def)
        vis, vis_src = self._visibility(caller, it)
        payload = json.loads(json.dumps(it.payload))
        self._tighten_messages(payload, vis)
        dumped = it.model_dump(exclude_none=True, by_alias=True)
        existing = self.ctx.items.find(domain, user, caller.app_id, it.kind, it.external_id)
        check_thread_id(it.thread_id)
        thread = it.thread_id or (existing.thread_id if existing else
                                  default_thread_id(it.kind, it.subtype, it.external_id, payload))
        sibling = self.ctx.items.thread_sibling(domain, user, caller.app_id, thread,
                                                existing.item_id if existing else None)
        check_thread_consistent(thread, it.kind, it.subtype, sibling and (sibling.kind, sibling.subtype),
                                existing.thread_id if existing else None)
        ts = timeutil.iso(self._now())
        if existing is None:
            rec = ItemRecord(
                item_id=self.ctx.ids.next("itm"), account_domain=domain, user_id=user, owner_app_id=caller.app_id,
                kind=it.kind, subtype=it.subtype, external_id=it.external_id, schema_version=it.schema_version,
                kind_version=it.kind_version, payload=payload, visibility=vis, visibility_source=vis_src,
                created_at=ts, updated_at=ts, occurred_at=it.occurred_at, type_version=it.type_version,
                source=dumped.get("source"), context=dumped.get("context"), metadata=it.metadata, thread_id=thread)
            if not self.ctx.items.insert(rec):
                raise _Retry()  # 别的实例刚插入了同一个幂等键：重读后按更新处理
            self.ctx.add_change(domain, user, {caller.app_id}, {"type": "item.created", "item_id": rec.item_id,
                                                                "version": 1}, "items")
            return self._result(rec, "accepted"), rec
        return self._update(caller, existing, it, payload, dumped, vis, vis_src, ts)

    def _now(self) -> datetime:
        """写入、删除的时间用生产链路的时钟：T2 拿它判断素材线静默了多久，两边必须是同一个时钟（单测是假时钟）。"""
        return self.ctx.pipeline.clock.now() if self.ctx.pipeline is not None else timeutil.now()

    def _update(self, caller, rec: ItemRecord, it: ItemIn, payload, dumped, vis, vis_src, ts):
        expected = rec.version
        vis_changed = it.visibility is not None and (vis, vis_src) != (rec.visibility, rec.visibility_source)
        tightened = vis_changed and VISIBILITY_STRICTNESS[vis] < VISIBILITY_STRICTNESS[rec.visibility]
        content_changed = False
        counts = None
        if rec.kind is Kind.EVENT:
            pass  # 内容不修改
        elif rec.kind is Kind.CONVERSATION:
            counts = {"added": 0, "updated": 0, "unchanged": 0}
            msgs = {m["id"]: m for m in rec.payload.get("messages", [])}
            order = [m["id"] for m in rec.payload.get("messages", [])]
            for m in payload.get("messages", []):
                if m["id"] not in msgs:
                    order.append(m["id"])
                    msgs[m["id"]] = m
                    counts["added"] += 1
                elif msgs[m["id"]] != m:
                    msgs[m["id"]] = m
                    counts["updated"] += 1
                else:
                    counts["unchanged"] += 1
            new_payload = {k: v for k, v in rec.payload.items() if k != "messages"}
            new_payload.update({k: v for k, v in payload.items() if k != "messages"})
            new_payload["messages"] = [msgs[i] for i in order]
            top = {k: dumped[k] for k in ("source", "context", "metadata") if k in dumped}
            content_changed = new_payload != rec.payload or any(getattr(rec, k) != v for k, v in top.items())
            if content_changed:
                rec.payload = new_payload
                for k, v in top.items():
                    setattr(rec, k, v)
        else:
            new = ItemRecord(**{**rec.__dict__, "payload": payload, "subtype": it.subtype,
                                "schema_version": it.schema_version, "kind_version": it.kind_version,
                                "occurred_at": it.occurred_at, "type_version": it.type_version,
                                "source": dumped.get("source"), "context": dumped.get("context"),
                                "metadata": it.metadata})
            content_changed = new.caller_fields() != rec.caller_fields()
            if content_changed:
                for k in ("payload", "subtype", "schema_version", "kind_version", "occurred_at", "type_version",
                          "source", "context", "metadata"):
                    setattr(rec, k, getattr(new, k))
        if vis_changed:
            rec.visibility, rec.visibility_source = vis, vis_src
            self._tighten_messages(rec.payload, vis)
        if not content_changed and not vis_changed:
            return self._result(rec, "duplicate", counts if counts and counts["added"] + counts["updated"] else None), \
                None
        if content_changed:
            rec.version += 1
            rec.updated_at = ts
            rec.processing = {s: StageStatus.PENDING for s in STAGES}
        if not self.ctx.items.update(rec, expected):
            raise _Retry()
        if vis_changed:
            audit(self.ctx, caller, "items.set_visibility", "allow", [rec.item_id], owners=[rec.owner_app_id])
            if not content_changed:
                self._visibility_changed(rec, tightened)
        self.ctx.add_change(rec.account_domain, rec.user_id, {caller.app_id},
                            {"type": "item.updated", "item_id": rec.item_id, "version": rec.version}, "items")
        return self._result(rec, "updated", counts), (rec if content_changed else None)

    def _visibility_changed(self, rec: ItemRecord, tightened: bool) -> None:
        """密级变化沿血缘传到下游（concepts §6.7）：变严立即并入配料表，然后异步重新生成；变宽只异步重新生成。"""
        if self.ctx.pipeline is not None:
            self.ctx.pipeline.visibility_changed(rec, tightened)

    @staticmethod
    def _result(rec: ItemRecord, status: str, counts: dict | None = None) -> dict:
        out = {"external_id": rec.external_id, "status": status, "item_id": rec.item_id, "version": rec.version,
               "visibility": rec.visibility, "visibility_source": rec.visibility_source}
        if counts is not None and rec.kind is Kind.CONVERSATION and status == "updated":
            out["messages"] = counts
        return out

    # ================= 写入方操作 =================
    def _owned(self, caller: Caller, item_id: str) -> ItemRecord:
        """数据对调用方“不存在”时 404；能读但不是写入方 403。"""
        domain, user = require_user(caller)
        rec = self.ctx.items.get(domain, user, item_id)
        if rec is None:
            raise not_found()
        if rec.owner_app_id != caller.app_id:
            reader = reader_app(self.ctx, caller)
            d = view_item(rec, self.ctx.permissions.of_user(domain, user), read_ctx(reader, None)).decision
            if d is Decision.NOT_FOUND:
                raise not_found()
            raise forbidden("只有写入方能操作")
        return rec

    def set_visibility(self, caller: Caller, item_id: str, req: SetVisibilityRequest) -> dict:
        require_scope(caller, "items:write")
        for _ in range(WRITE_RETRIES):
            rec = self._owned(caller, item_id)
            if req.visibility == Visibility.SESSION and rec.kind is not Kind.CONVERSATION:
                raise invalid_request("session 只对 conversation 有效")
            tightened = VISIBILITY_STRICTNESS[req.visibility] < VISIBILITY_STRICTNESS[rec.visibility]
            changed = rec.visibility != req.visibility
            rec.visibility, rec.visibility_source = req.visibility, VisibilitySource.DECLARED
            for m in rec.payload.get("messages", []):
                if req.apply_to_messages:
                    m["visibility"] = req.visibility
                elif "visibility" in m:
                    m["visibility"] = stricter_visibility(m["visibility"], req.visibility)
            if self.ctx.items.update(rec, rec.version):
                break
        else:
            raise conflict("这条数据正在被并发修改，请稍后重试")
        step("改密级", f"原文 {rec.item_id} 密级改为 {req.visibility}" + ("（变严）" if tightened else "（变宽）" if changed else "（没变）"),
             item_id=rec.item_id, visibility=req.visibility, changed=changed, tightened=tightened,
             apply_to_messages=req.apply_to_messages, messages=rec.payload.get("messages"))
        audit(self.ctx, caller, "items.set_visibility", "allow", [rec.item_id], owners=[rec.owner_app_id])
        self.ctx.add_change(rec.account_domain, rec.user_id, {caller.app_id},
                            {"type": "item.updated", "item_id": rec.item_id, "version": rec.version}, "items")
        if changed:
            self._visibility_changed(rec, tightened)
        return {"item_id": rec.item_id, "visibility": rec.visibility, "visibility_source": rec.visibility_source}

    def reprocess(self, caller: Caller, item_id: str, req: ReprocessRequest, trace: str = "-") -> None:
        require_scope(caller, "items:write")
        rec = self._owned(caller, item_id)
        first = min(STAGES.index(s) for s in req.stages)  # 重做前面的阶段会自动重做后面的
        stages = STAGES[first:]
        step("重新处理", f"原文 {rec.item_id} 从阶段 {stages[0]} 起重做（后面的阶段一并重做）", item_id=rec.item_id,
             version=rec.version, requested=req.stages, stages=stages)
        if self.ctx.pipeline is not None:
            self.ctx.pipeline.reprocess(rec, stages, trace)
        else:
            from ..pipeline.item_flow import process_item
            process_item(self.ctx, rec, stages)

    def lookup(self, caller: Caller, kind: str, external_id: str) -> dict:
        require_scope(caller, "items:write", "items:read")
        domain, user = require_user(caller)
        rec = self.ctx.items.find(domain, user, caller.app_id, kind, external_id)
        if rec is None:
            raise not_found()
        return {"item_id": rec.item_id, "kind": rec.kind, "subtype": rec.subtype, "external_id": rec.external_id,
                "version": rec.version}

    # ================= 溯源 =================
    def _view(self, caller: Caller, rec: ItemRecord, collector: WithheldCollector, access: Access | None,
              settings=None):
        reader = reader_app(self.ctx, caller)
        if settings is None:
            settings = self.ctx.permissions.of_user(rec.account_domain, rec.user_id)
        v = view_item(rec, settings, read_ctx(reader, access), ticket_for=collector.ticket_for)
        if v.decision is Decision.WITHHELD:
            collector.add(rec, v.withheld_visibility or rec.visibility)
        return v

    def get(self, caller: Caller, item_id: str, access: Access) -> dict:
        require_scope(caller, "items:read")
        domain, user = require_user(caller)
        rec = self.ctx.items.get(domain, user, item_id)
        if rec is None:
            raise not_found()
        col = WithheldCollector(self.ctx, caller, "item", access)
        v = self._view(caller, rec, col, access)
        step("读取判定", f"{caller.app_id} 读原文 {rec.item_id}：{v.decision.value}", item_id=rec.item_id, reader=caller.app_id,
             access=access, decision=v.decision, setting=v.setting, withheld_visibility=v.withheld_visibility)
        if v.decision is Decision.NOT_FOUND:
            audit(self.ctx, caller, "items.get", "deny", [], access, owners=[rec.owner_app_id])
            raise not_found()
        withheld = col.build()
        item = item_out(self.ctx, rec, v.payload) if v.payload is not None else None
        perms = [v.setting.permission_id] if v.setting else []
        audit(self.ctx, caller, "items.get", decision_of(withheld), [rec.item_id] if item else [], access, perms,
              withheld, [rec.owner_app_id])
        return partial(withheld, item=item)

    def get_many(self, caller: Caller, req: ItemsGetRequest) -> dict:
        require_scope(caller, "items:read")
        domain, user = require_user(caller)
        if len(req.item_ids) > MAX_GET_MANY:
            raise too_large(f"一次最多 {MAX_GET_MANY} 条", limit=MAX_GET_MANY)
        col = WithheldCollector(self.ctx, caller, "items", req.access)
        ids = list(dict.fromkeys(req.item_ids))
        found = self.ctx.items.get_many(domain, user, ids)  # 一次批量读，不逐条访问存储
        settings = self.ctx.permissions.of_user(domain, user)
        items, missing, perms, owners = [], [], [], set()
        views = []
        for iid in ids:
            rec = found.get(iid)
            v = self._view(caller, rec, col, req.access, settings) if rec else None
            if v is None or v.decision is Decision.NOT_FOUND:
                missing.append(iid)
                continue
            views.append((rec, v))
        step("读取判定", f"{caller.app_id} 读 {len(ids)} 条原文：{len(views)} 条可见，{len(missing)} 条当作不存在",
             reader=caller.app_id, access=req.access, missing=missing,
             decisions=[{"item_id": r.item_id, "decision": v.decision, "setting": v.setting} for r, v in views])
        # 归属一次批量查（不逐条）：被挡住的消息上的归属按读到的 payload 过滤
        attrs = self.ctx.people.attributions_out([replace(rec, payload=v.payload) for rec, v in views
                                                  if v.payload is not None])
        for rec, v in views:
            owners.add(rec.owner_app_id)
            if v.payload is not None:
                items.append(item_out(self.ctx, rec, v.payload, attrs.get(rec.item_id)))
            if v.setting:
                perms.append(v.setting.permission_id)
        withheld = col.build()
        audit(self.ctx, caller, "items.get", decision_of(withheld), [i["item_id"] for i in items], req.access, perms,
              withheld, owners)
        return partial(withheld, items=items, not_found=missing)

    def list(self, caller: Caller, req: ItemsListRequest) -> dict:
        require_scope(caller, "items:read")
        domain, user = require_user(caller)
        lo, hi = bounds_of(req.time_range)
        desc = req.order == "desc"
        reader = reader_app(self.ctx, caller)
        settings = self.ctx.permissions.of_user(domain, user)
        rc = read_ctx(reader, req.access)

        rows = self.ctx.items.list_light(
            domain, user,
            owner_app_ids=req.owner_app_ids or (),
            kinds=req.kinds or (),
            thread_ids=req.thread_ids or (),
            external_ids=req.external_ids or (),
        )
        origins = set(req.origins) if req.origins else None
        devices = set(req.device_ids) if req.device_ids else None

        allowed: list[ItemRecord] = []
        whole_held: list[tuple[ItemRecord, str]] = []
        perms: list[str] = []
        for r in rows:
            if req.subtypes and not any(subtype_matches(s, r.subtype) for s in req.subtypes):
                continue
            if origins is not None and (r.source or {}).get("origin") not in origins:
                continue
            if devices is not None and (r.source or {}).get("device_id") not in devices:
                continue
            at = timeutil.ts_key(r.occurred_at)
            if (lo is not None and at < lo) or (hi is not None and at >= hi):
                continue
            decision, setting = judge_item(r, settings, rc)
            if decision is Decision.NOT_FOUND:
                continue
            if decision is Decision.WITHHELD:
                whole_held.append((r, str(r.visibility)))
                continue
            allowed.append(r)

        key_fn = lambda r: (timeutil.ts_key(r.occurred_at), r.item_id)
        allowed.sort(key=key_fn, reverse=desc)
        whole_held.sort(key=lambda pair: key_fn(pair[0]), reverse=desc)

        total = len(allowed)
        offset = (req.page - 1) * req.page_size
        page_light = allowed[offset : offset + req.page_size]
        has_more = offset + req.page_size < total

        prev_bound = key_fn(allowed[offset - 1]) if offset > 0 and allowed else None
        last_bound = key_fn(page_light[-1]) if has_more and page_light else None
        col = WithheldCollector(self.ctx, caller, "items", req.access)
        owners: set[str] = set()

        for r, vis in whole_held:
            k = key_fn(r)
            if page_light or offset > 0:
                if prev_bound is not None and not (k < prev_bound if desc else k > prev_bound):
                    continue
                if last_bound is not None and not (k >= last_bound if desc else k <= last_bound):
                    continue
            col.add(r, vis)
            owners.add(r.owner_app_id)

        items_out: list[dict[str, Any]] = []
        if page_light:
            if req.include_payload:
                full_map = self.ctx.items.get_many(domain, user, [r.item_id for r in page_light])
                views: list[tuple[ItemRecord, Any]] = []
                for r in page_light:
                    full = full_map.get(r.item_id)
                    if full is None:
                        continue
                    v = self._view(caller, full, col, req.access, settings)
                    if v.decision is Decision.NOT_FOUND:
                        continue
                    views.append((full, v))
                attrs = self.ctx.people.attributions_out([replace(rec, payload=v.payload) for rec, v in views
                                                          if v.payload is not None])
                for rec, v in views:
                    owners.add(rec.owner_app_id)
                    if v.payload is not None:
                        items_out.append(item_out(self.ctx, rec, v.payload, attrs.get(rec.item_id)))
                    if v.setting:
                        perms.append(v.setting.permission_id)
            else:
                for r in page_light:
                    owners.add(r.owner_app_id)
                    _, setting = judge_item(r, settings, rc)
                    if setting:
                        perms.append(setting.permission_id)
                    summary = r.to_dict(self.ctx.app_name(r.owner_app_id))
                    summary.pop("payload", None)
                    items_out.append(summary)

        withheld = col.build()
        audit(self.ctx, caller, "items.list", decision_of(withheld), [i["item_id"] for i in items_out], req.access,
              perms, withheld, owners)
        step("查询原文", f"第 {req.page} 页（每页 {req.page_size}）：返回 {len(items_out)}/{total} 条",
             page=req.page, page_size=req.page_size, total=total, has_more=has_more,
             include_payload=req.include_payload, item_ids=[i["item_id"] for i in items_out])
        return partial(withheld, items=items_out, page=req.page, page_size=req.page_size, total=total,
                       has_more=has_more)

    # ================= 删除 =================
    def delete(self, caller: Caller, item_id: str, trace: str = "-") -> None:
        require_scope(caller, "items:write")
        rec = self._owned(caller, item_id)
        tombstones: list[tuple[ItemRecord, ItemRecord]] = []
        try:
            if not self._delete_latest(rec, tombstones):
                raise conflict("这条数据正在被并发修改，请稍后重试")
        finally:
            self._after_delete(tombstones, trace)
        audit(self.ctx, caller, "items.delete", "allow", [rec.item_id], owners=[rec.owner_app_id])

    def _after_delete(self, tombstones: list[tuple[ItemRecord, ItemRecord]], trace: str) -> None:
        if tombstones and self.ctx.pipeline is not None:
            self.ctx.pipeline.items_deleted(tombstones, trace)

    def _delete_latest(self, rec: ItemRecord, tombstones: list[tuple[ItemRecord, ItemRecord]]) -> bool:
        """删到最新版本为止：条件写失败（别的实例刚改过、T1 刚把它挂上素材线）就重读重试。
        别的请求先删掉了也算删除完成；重试几次仍冲突返回 False。"""
        for _ in range(WRITE_RETRIES):
            if self._delete_once(rec, tombstones):
                return True
            fresh = self.ctx.items.get(rec.account_domain, rec.user_id, rec.item_id)
            if fresh is None:
                return True
            rec = fresh
        return False

    def _delete_once(self, rec: ItemRecord, tombstones: list[tuple[ItemRecord, ItemRecord]]) -> bool:
        """删除一条（concepts §6.7）：还没归入素材线的直接物理删除；已归入的打墓碑（覆盖成空），由 T2 作废它参与的段、
        重切其余内容后物理删除。两种都是带版本的条件写，失败返回 False。归属和不再被引用的文件立即删除。"""
        ctx = self.ctx
        all_bids = list(dict.fromkeys([
            *blob_refs(rec.payload),
            *ctx.items.blobs_of_item(rec.account_domain, rec.user_id, rec.item_id),
        ]))
        tomb = None
        if rec.observation_id is None:
            if not ctx.items.delete_unattached(rec):
                return False
        else:
            if not ctx.items.supports_tombstones():
                raise conflict("已进入观察层的原文要等表结构升级（items.deleted_ms）后才能删除",
                               segment_count=ctx.segment_count(rec))
            now = self._now()
            tomb = rec.tombstone(int(now.timestamp() * 1000), timeutil.iso(now))
            if not ctx.items.update(tomb, rec.version):
                return False
        self._release(rec, tomb, all_bids)
        ctx.add_change(rec.account_domain, rec.user_id, {rec.owner_app_id},
                       {"type": "item.deleted", "item_id": rec.item_id}, "items")
        if tomb is not None:
            tombstones.append((tomb, rec))
        return True

    def _release(self, rec: ItemRecord, tomb: ItemRecord | None, all_bids: list[str]) -> None:
        """删掉这条原文的说话人归属，以及不再被任何存活 Item 引用的文件（含观察层派生子文件）。"""
        ctx = self.ctx
        ctx.people.forget_items(rec.account_domain, rec.user_id, [rec.item_id])
        removed = []
        for bid in all_bids:
            if not ctx.items.referencing_blob(rec.account_domain, rec.user_id, bid):
                b = ctx.blobs.get(bid)
                if b is not None:
                    ctx.blob_storage.remove(b)
                    ctx.blobs.delete(bid)
                    removed.append(bid)
        step("删除", f"删除原文 {rec.item_id}" + (f"（已归入素材线 {rec.observation_id}：打墓碑第 {tomb.version} 版，等 T2 作废重切）"
                                                if tomb else "（还没归入素材线：直接删除）")
             + "、它的说话人归属" + (f"，以及不再被引用的文件 {removed}" if removed else ""),
             item=rec, tombstone_version=tomb.version if tomb else None, removed_blobs=removed)

    @staticmethod
    def _match(rec: ItemRecord, f) -> bool:
        if f is None:
            return True
        if f.kinds and rec.kind not in f.kinds:
            return False
        if f.subtypes and not any(subtype_matches(s, rec.subtype) for s in f.subtypes):
            return False
        if f.origins and (rec.source or {}).get("origin") not in f.origins:
            return False
        if f.external_ids and rec.external_id not in f.external_ids:
            return False
        if f.occurred_at:
            at, (lo, hi) = timeutil.ts_key(rec.occurred_at), f.occurred_at.bounds()
            if (lo and at < lo) or (hi and at >= hi):
                return False
        if f.metadata and any((rec.metadata or {}).get(k) != v for k, v in f.metadata.items()):
            return False
        return True

    def delete_by_filter(self, caller: Caller, req: DataDeleteRequest, trace: str = "-") -> dict:
        if not caller.is_aksk:
            raise forbidden("只接受 AK/SK 调用")
        domain, user = require_user(caller)
        deleted = skipped = 0
        f = req.filter
        kinds = list(f.kinds or []) if f else []
        ext = list(f.external_ids or []) if f else []
        after = ""
        tombstones: list[tuple[ItemRecord, ItemRecord]] = []
        try:
            while True:  # 按 item_id 游标分页读：kind、external_id 下推到查询，其余条件逐页判断，不一次读全量
                page_ = self.ctx.items.page_of_owner(domain, user, caller.app_id, after, DELETE_PAGE, kinds, ext)
                for r in page_:
                    if not self._match(r, f):
                        continue
                    if r.observation_id and not self.ctx.items.supports_tombstones():
                        skipped += 1  # 表结构还没升级：已进入观察层的先不删（同单条删除的 409）
                        continue
                    if self._delete_latest(r, tombstones):
                        deleted += 1
                    else:
                        skipped += 1
                        step("按条件删除", f"原文 {r.item_id} 正在被并发修改，重试后仍冲突，跳过", _level="WARNING",
                             item_id=r.item_id)
                if len(page_) < DELETE_PAGE:
                    break
                after = page_[-1].item_id
        finally:
            self._after_delete(tombstones, trace)
        did = self.ctx.ids.next("del")
        self.ctx.deletions.save({"deletion_id": did, "status": "done", "deleted": deleted, "skipped": skipped,
                                 "_app_id": caller.app_id, "_domain": domain})
        step("按条件删除", f"删除任务 {did}：删除 {deleted} 条，{skipped} 条并发冲突跳过", deletion_id=did, filter=f,
             deleted=deleted, skipped=skipped)
        audit(self.ctx, caller, "data.delete", "allow", [did], owners=[caller.app_id])
        return {"deletion_id": did}

    def deletion_status(self, caller: Caller | None, deletion_id: str) -> dict:
        d = self.ctx.deletions.get(deletion_id)
        if d is None or d.get("_kind") is not None or (caller is not None and (d.get("_app_id") != caller.app_id)):
            raise not_found("删除任务不存在")
        if caller is not None and not caller.is_aksk:
            raise forbidden("只接受 AK/SK 调用")
        return {k: v for k, v in d.items() if not k.startswith("_")}

