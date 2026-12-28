"""T2 观察层前置文件解包、块级多模态展开充实与按 `blob_id` 内容寻址缓存（internals/pipeline.md §6.3、§6.7）。

单一职责：将 T2 切段前的「文件解包（FileUnpacker）」「多模态/ASR 时间片展开（MediaAnalyzer）」与
「对话内嵌媒体描述（MediaDescriber）」从 T2 主流程 `segmentation.py` 中解耦，并透传 `contextvars` 实现有界并发。
"""

from __future__ import annotations

import concurrent.futures
import contextvars
from dataclasses import replace
from typing import Any, Callable, Mapping, Sequence, TypeVar

from kristal.domain.models import ItemRecord
from kristal.domain.observation.model import SegmentDraft, Unit
from kristal.domain.ports import (FileUnpackInput, FileUnpacker, MediaAnalyzeInput, MediaAnalyzer, MediaClip,
                                  MediaDescribeInput, MediaDescriber, NoopFileUnpacker, NoopMediaAnalyzer,
                                  NoopMediaDescriber, UnpackedBlock)
from kristal.infrastructure.telemetry.logs import step

from ..capture.blobs import store_blob_bytes

MAX_INLINE_DESCRIBE_BYTES = 25 * 1024 * 1024  # 单次送入多模态描述器的媒体体积上限【初值】
MAX_T2_CONCURRENCY = 8                        # 单次 T2 内解包、多模态分析与多段理解的最大并发工作线程数
_T = TypeVar("_T")
_R = TypeVar("_R")


def parallel_map(fn: Callable[[_T], _R], items: Sequence[_T], max_workers: int = MAX_T2_CONCURRENCY) -> list[_R]:
    """有界并发执行并透传 contextvars（确保子线程日志与 Langfuse 继承同一 trace_id）；单元素直接当前线程执行零开销。"""
    if not items:
        return []
    if len(items) == 1 or max_workers <= 1:
        return [fn(items[0])] if len(items) == 1 else [fn(x) for x in items]
    workers = min(max_workers, len(items))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(contextvars.copy_context().run, fn, x) for x in items]
        return [f.result() for f in futs]


def _read_blob_bounded(ctx, blob, max_bytes: int) -> tuple[bytes | None, bool]:
    """兼容本地/内存存储（read）与 S3 远程流式存储（open_read）的有界字节读取。
    返回 (字节内容或 None, 是否因超出软上限而中止)。"""
    if blob.size > max_bytes:
        return None, True
    data = ctx.blob_storage.read(blob)
    if data is not None:
        return (None, True) if len(data) > max_bytes else (data, False)
    stream = ctx.blob_storage.open_read(blob)
    if stream is None:
        return None, False
    try:
        chunks_buf: list[bytes] = []
        total = 0
        while True:
            part = stream.read(1 << 20)
            if not part:
                break
            total += len(part)
            if total > max_bytes:
                return None, True
            chunks_buf.append(part)
        return b"".join(chunks_buf), False
    finally:
        stream.close()


def _resolve_media_for_describe(ctx, domain: str, user: str, blob_id: str,
                                max_bytes: int) -> tuple[bytes | None, str | None, str]:
    """为对话内嵌媒体描述器准备输入（返回 `bytes, external_url, mime_type`）。"""
    blob = ctx.blobs.get(blob_id)
    if blob is None or blob.status != "ready" or (blob.account_domain, blob.user_id) != (domain, user):
        return None, None, ""
    is_remote_store = ctx.blob_storage.local_path(blob) is None and not hasattr(ctx.blob_storage, "verify")
    raw, over = _read_blob_bounded(ctx, blob, max_bytes)
    if over:
        if is_remote_store:
            return None, ctx.blob_storage.download_url(blob), blob.mime_type
        step("6 多模态描述", f"媒体文件 {blob_id} 体积超过单次理解软上限 {max_bytes} 字节，跳过理解并退化为占位符",
             _level="WARNING", blob_id=blob_id, size=blob.size, max_media_bytes=max_bytes, mime_type=blob.mime_type)
        return None, None, blob.mime_type
    if raw is not None:
        return raw, None, blob.mime_type
    if is_remote_store:
        return None, ctx.blob_storage.download_url(blob), blob.mime_type
    return None, None, blob.mime_type


def _unit_context_window(units: tuple[Unit, ...], idx: int) -> str:
    """提取媒体所在单元及其前后相邻单元的纯文本上下文（最多约 1200 字），辅助多模态模型定位关注点。"""
    lo, hi = max(0, idx - 2), min(len(units), idx + 2)
    lines: list[str] = []
    header = units[idx].context_header.strip()
    if header:
        lines.append(f"[标题] {header[:120]}")
    for pos in range(lo, hi):
        u = units[pos]
        txt = " ".join(b["text"].strip() for b in u.content if b.get("type") == "text" and (b.get("text") or "").strip())
        if not txt:
            continue
        tag = "当前" if pos == idx else ("上文" if pos < idx else "下文")
        role_hint = f"·{u.role}" if u.role else ""
        lines.append(f"[{tag}{role_hint}] {txt[:400]}")
    return "\n".join(lines)[:1200]


def enrich_drafts_media(ctx, domain: str, user: str, drafts: Sequence[SegmentDraft],
                        describer: MediaDescriber | None, trace: str) -> list[SegmentDraft]:
    """为轮次管线（如 `conversation/*`）草稿中尚未带 `description` 的内嵌媒体有界并发补齐描述。"""
    if not drafts or describer is None or isinstance(describer, NoopMediaDescriber):
        return list(drafts)

    ordered_per_draft = [
        tuple(sorted(dr.units, key=lambda u: (u.at, u.item_id, u.seq, u.ref.locator)))
        for dr in drafts
    ]
    pending_jobs: dict[tuple[str, str, str], tuple[str, str | None, str | None, str, str, str]] = {}
    for ordered in ordered_per_draft:
        for idx, u in enumerate(ordered):
            if not any(b.get("type") in ("image", "audio", "video") and not (b.get("description") or "").strip()
                       for b in u.content):
                continue
            ctx_text = _unit_context_window(ordered, idx)
            for b in u.content:
                btype = b.get("type")
                if btype not in ("image", "audio", "video") or (b.get("description") or "").strip():
                    continue
                ref = b.get("ref") or {}
                bid = ref.get("blob_id") if isinstance(ref, dict) else None
                url = ref.get("url") if isinstance(ref, dict) else None
                if not bid and not url:
                    continue
                cache_key = (str(btype), str(bid or url), ctx_text[:200])
                if cache_key not in pending_jobs:
                    pending_jobs[cache_key] = (
                        str(btype), bid, url, str(b.get("mime_type") or ""), str(b.get("name") or ""), ctx_text
                    )

    if not pending_jobs:
        return list(drafts)

    max_bytes = getattr(describer, "max_media_bytes", MAX_INLINE_DESCRIBE_BYTES)

    def _run_job(item: tuple[tuple[str, str, str], tuple[str, str | None, str | None, str, str, str]]) -> tuple[tuple[str, str, str], str | None]:
        ckey, (btype, bid, url, mime, name, ctx_text) = item
        raw_bytes: bytes | None = None
        ext_url: str | None = url
        if bid:
            raw_bytes, signed_url, blob_mime = _resolve_media_for_describe(ctx, domain, user, bid, max_bytes)
            ext_url = signed_url or ext_url
            mime = mime or blob_mime
        if raw_bytes is None and not ext_url:
            return ckey, None
        try:
            desc = describer.describe(
                MediaDescribeInput(
                    media_type=btype,
                    mime_type=mime or "application/octet-stream",
                    data=raw_bytes,
                    url=ext_url if raw_bytes is None else None,
                    context=ctx_text,
                    name=name,
                ),
                trace=trace,
            )
            return ckey, desc
        except Exception as e:  # noqa: BLE001
            step("6 多模态描述", f"媒体块 {bid or ext_url} 理解失败，退化为占位符：{e}", _level="WARNING",
                 blob_id=bid, media_type=btype, error=f"{type(e).__name__}: {e}")
            return ckey, None

    cache = dict(parallel_map(_run_job, list(pending_jobs.items())))

    out_drafts: list[SegmentDraft] = []
    for dr, ordered in zip(drafts, ordered_per_draft):
        updated_units: list[Unit] = []
        changed = False
        for idx, u in enumerate(ordered):
            if not any(b.get("type") in ("image", "audio", "video") and not (b.get("description") or "").strip()
                       for b in u.content):
                updated_units.append(u)
                continue
            ctx_text = _unit_context_window(ordered, idx)
            new_blocks: list[dict[str, Any]] = []
            unit_changed = False
            for b in u.content:
                btype = b.get("type")
                if btype not in ("image", "audio", "video") or (b.get("description") or "").strip():
                    new_blocks.append(b)
                    continue
                ref = b.get("ref") or {}
                bid = ref.get("blob_id") if isinstance(ref, dict) else None
                url = ref.get("url") if isinstance(ref, dict) else None
                desc = cache.get((str(btype), str(bid or url or ""), ctx_text[:200]))
                if desc:
                    new_blocks.append({**b, "description": desc})
                    unit_changed = True
                else:
                    new_blocks.append(b)
            if unit_changed:
                changed = True
                updated_units.append(replace(u, content=tuple(new_blocks)))
            else:
                updated_units.append(u)
        out_drafts.append(SegmentDraft(tuple(updated_units)) if changed else dr)
    return out_drafts


def _resolve_media_for_analyze(ctx, domain: str, user: str, ref: dict[str, Any],
                               max_bytes: int) -> tuple[bytes | None, str | None, str | None, int | None, str, str]:
    """为前置文件解包与块级多模态分析解析 `Blob` 源（返回 `data_bytes, local_path, external_url, size_bytes, mime, name`）。"""
    bid = ref.get("blob_id")
    if not isinstance(bid, str) or not bid:
        ext = ref.get("url")
        return None, None, (ext if isinstance(ext, str) and ext.strip() else None), None, "", ""
    blob = ctx.blobs.get(bid)
    if blob is None or blob.status != "ready" or (blob.account_domain, blob.user_id) != (domain, user):
        return None, None, None, None, "", ""
    bname = blob.name or ""
    lp = ctx.blob_storage.local_path(blob)
    if lp is not None and lp.is_file():
        return None, str(lp), None, blob.size, blob.mime_type, bname
    is_remote_store = lp is None and not hasattr(ctx.blob_storage, "verify")
    if is_remote_store:
        # S3 远程存储场景下 read() 返回 None，统一经 _read_blob_bounded 走 open_read() 流式读取（兼容文件解包器与中小音视频分析）
        raw, _ = _read_blob_bounded(ctx, blob, max_bytes)
        signed = ctx.blob_storage.download_url(blob)
        if raw is not None:
            return raw, None, signed, blob.size, blob.mime_type, bname
        return None, None, signed, blob.size, blob.mime_type, bname
    raw, over = _read_blob_bounded(ctx, blob, max_bytes)
    if over:
        step("1 独立媒体理解", f"媒体文件 {bid} 体积 {blob.size} 字节超过内存软上限 {max_bytes} 字节且无本地磁盘路径",
             _level="WARNING", blob_id=bid, size=blob.size, max_media_bytes=max_bytes)
    return raw, None, None, blob.size, blob.mime_type, bname


def _ref_cache_token(ref: Mapping[str, Any]) -> str:
    return str(ref.get("blob_id") or ref.get("url") or "")


def unpack_items_files(ctx, domain: str, user: str, obs, profile, items: dict[str, ItemRecord],
                       unpacker: FileUnpacker | None, trace: str) -> dict[str, dict[int, list[UnpackedBlock]]]:
    """前置阶段：对含原始文件的原文（如 `media/file`）有界并发调用 `FileUnpacker` 解包为有序 `UnpackedBlock[]`，
    并按不可变 `blob_id` 缓存在 `obs.state.media_cache['_unpacked']`。"""
    out: dict[str, dict[int, list[UnpackedBlock]]] = {}
    if not items:
        return out

    unpack_store = obs.state.media_cache.setdefault("_unpacked", {})
    jobs: list[tuple[str, str, str, dict[str, Any]]] = []
    pending_bindings: list[tuple[str, int, str]] = []

    for iid, it in items.items():
        reqs = profile.units.pending_files(it)
        if not reqs:
            continue
        for req in reqs:
            f_idx = int(req.get("file_index", 0))
            tok = _ref_cache_token(req.get("ref") or {})
            if not tok:
                continue
            if tok in unpack_store and isinstance(unpack_store[tok], list):
                cached_blocks = [UnpackedBlock.from_dict(x) for x in unpack_store[tok] if isinstance(x, dict)]
                derived_bids = [b["ref"]["blob_id"] for ub in cached_blocks for b in ub.blocks
                                if isinstance(b.get("ref"), dict) and b["ref"].get("blob_id")]
                if all(ctx.blobs.get(bid) is not None for bid in derived_bids):
                    if derived_bids:
                        ctx.items.link_blobs(domain, user, iid, derived_bids)
                    out.setdefault(iid, {})[f_idx] = cached_blocks
                    continue
            if unpacker is None or isinstance(unpacker, NoopFileUnpacker):
                continue
            pending_bindings.append((iid, f_idx, tok))
            if not any(j[1] == tok for j in jobs):
                jobs.append((iid, tok, it.owner_app_id, req))

    if not jobs:
        return out

    def _run_unpack(job: tuple[str, str, str, dict[str, Any]]) -> tuple[str, list[UnpackedBlock]]:
        iid, tok, owner_app_id, req = job
        ref = dict(req.get("ref") or {})
        raw_bytes, local_path, _, size_bytes, blob_mime, blob_name = _resolve_media_for_analyze(
            ctx, domain, user, ref, 100 * 1024 * 1024
        )
        mime = str(req.get("mime_type") or blob_mime or "application/octet-stream")
        resolved_name = str(req.get("name") or blob_name or "")
        if raw_bytes is None and not local_path:
            return tok, []

        def _put_derived(data: bytes, d_mime: str, d_name: str | None = None) -> str:
            b_rec = store_blob_bytes(ctx, domain, user, owner_app_id, data, d_mime, d_name)
            ctx.items.link_blobs(domain, user, iid, [b_rec.blob_id])
            return b_rec.blob_id

        try:
            blocks = unpacker.unpack(
                FileUnpackInput(
                    ref=ref,
                    mime_type=mime,
                    name=resolved_name,
                    data=raw_bytes,
                    local_path=local_path,
                    size_bytes=size_bytes,
                    put_derived_blob=_put_derived,
                ),
                trace=trace,
            )
            return tok, blocks
        except Exception as exc:  # noqa: BLE001
            step("1 文件前置解包", f"文件原文 {iid} ({tok}) 解包异常：{exc}", _level="WARNING",
                 item_id=iid, error=f"{type(exc).__name__}: {exc}")
            return tok, []

    by_tok = dict(parallel_map(_run_unpack, jobs))
    for tok, blocks in by_tok.items():
        if blocks:
            unpack_store[tok] = [b.to_dict() for b in blocks]
    for iid, f_idx, tok in pending_bindings:
        blocks = by_tok.get(tok) or []
        if blocks:
            out.setdefault(iid, {})[f_idx] = blocks
    return out


def analyze_items_media(ctx, domain: str, user: str, obs, profile, items: dict[str, ItemRecord],
                        analyzer: MediaAnalyzer | None, trace: str,
                        unpacked_map: dict[str, dict[int, list[UnpackedBlock]]] | None = None) -> dict[str, dict[int, list[MediaClip]]]:
    """后置块级多模态充实：对尚未带描述的图/音/视块有界并发调用 MediaAnalyzer，
    并按不可变 `(media_type, blob_id)` 缓存在 `obs.state.media_cache['_analyzed']`。"""
    out: dict[str, dict[int, list[MediaClip]]] = {}
    if not items:
        return out

    analyze_store = obs.state.media_cache.setdefault("_analyzed", {})
    max_bytes = getattr(analyzer, "max_media_bytes", MAX_INLINE_DESCRIBE_BYTES) if analyzer else MAX_INLINE_DESCRIBE_BYTES
    jobs: list[tuple[str, str, str, dict[str, Any]]] = []
    pending_bindings: list[tuple[str, int, str]] = []

    for iid, it in items.items():
        reqs = profile.units.pending_media(it, (unpacked_map or {}).get(iid))
        if not reqs:
            continue
        for req in reqs:
            f_idx = int(req.get("file_index", 0))
            mtype = str(req.get("media_type") or "")
            tok = f"{mtype}:{_ref_cache_token(req.get('ref') or {})}"
            if tok.endswith(":"):
                continue
            if tok in analyze_store and isinstance(analyze_store[tok], list):
                out.setdefault(iid, {})[f_idx] = [MediaClip.from_dict(c) for c in analyze_store[tok] if isinstance(c, dict)]
                continue
            if analyzer is None or isinstance(analyzer, NoopMediaAnalyzer) or not analyzer.enabled_for(mtype):
                continue
            pending_bindings.append((iid, f_idx, tok))
            if not any(j[1] == tok for j in jobs):
                jobs.append((iid, tok, it.owner_app_id, req))

    if not jobs:
        return out

    def _run_analyze(job: tuple[str, str, str, dict[str, Any]]) -> tuple[str, list[MediaClip]]:
        iid, tok, owner_app_id, req = job
        ref = dict(req.get("ref") or {})
        raw_bytes, local_path, ext_url, size_bytes, blob_mime, blob_name = _resolve_media_for_analyze(
            ctx, domain, user, ref, max_bytes
        )
        mime = str(req.get("mime_type") or blob_mime or "application/octet-stream")
        resolved_name = str(req.get("name") or blob_name or "")
        if raw_bytes is None and not local_path and not ext_url:
            return tok, []

        def _put_derived(data: bytes, d_mime: str, d_name: str | None = None) -> str:
            b_rec = store_blob_bytes(ctx, domain, user, owner_app_id, data, d_mime, d_name)
            ctx.items.link_blobs(domain, user, iid, [b_rec.blob_id])
            return b_rec.blob_id

        try:
            clips = analyzer.analyze(
                MediaAnalyzeInput(
                    media_type=str(req["media_type"]),
                    mime_type=mime,
                    ref=ref,
                    data=raw_bytes,
                    local_path=local_path,
                    url=ext_url,
                    size_bytes=size_bytes,
                    duration_ms=req.get("duration_ms"),
                    width=req.get("width"),
                    height=req.get("height"),
                    name=resolved_name,
                    context=str(req.get("context") or ""),
                    put_derived_blob=_put_derived,
                ),
                trace=trace,
            )
            return tok, clips
        except Exception as exc:  # noqa: BLE001
            step("1 独立媒体理解", f"媒体块 {iid} ({tok}) 分析异常：{exc}", _level="WARNING",
                 item_id=iid, media_type=req.get("media_type"), error=f"{type(exc).__name__}: {exc}")
            return tok, []

    by_tok = dict(parallel_map(_run_analyze, jobs))
    for tok, clips in by_tok.items():
        if clips:
            analyze_store[tok] = [c.to_dict() for c in clips]
    for iid, f_idx, tok in pending_bindings:
        clips = by_tok.get(tok) or []
        if clips:
            out.setdefault(iid, {})[f_idx] = clips
    return out
