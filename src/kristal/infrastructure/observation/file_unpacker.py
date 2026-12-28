"""基于 `xberg`（Rust 核心，MIT 协议）的通用文件前置解包器（docs/internals/pipeline.md §6.6）。

单一职责：将任意通过前置格式白名单校验的原始文件（PDF、Word、Excel、PPT、HTML、EPUB、邮件、CSV/JSON/YAML、
主流代码源文件、以及通过 `media/file` 传入的图片/音频/视频）统一拆解为有序 `list[UnpackedBlock]`（`ContentBlock` + 页码 `locator`），
不调用任何大模型，供后置统一的 `UnifiedBlockExtractor` 管线处理。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import re
import struct
from pathlib import Path
from typing import Any

from loguru import logger

from kristal.domain.capture.file_formats import classify_supported_file
from kristal.domain.ports import DerivedBlobSaver, FileUnpackInput, FileUnpacker, UnpackedBlock
from kristal.infrastructure.telemetry.logs import step

MIN_EMBEDDED_IMAGE_BYTES = 512
MIN_EMBEDDED_IMAGE_PX = 64
MAX_IMAGE_ASPECT_RATIO = 12.0
MAX_FILE_EXTRACT_TIMEOUT_SECS = 60
_IMG_PLACEHOLDER_RE = re.compile(r"!\[[^\]]*\]\(image_(\d+)(?:\.[a-zA-Z0-9]+)?\)")
_FMT_TO_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
    "tiff": "image/tiff",
    "tif": "image/tiff",
}


def sniff_image_dimensions(raw: bytes) -> tuple[int, int] | None:
    """零第三方依赖嗅探常见位图格式（PNG / GIF / WEBP / BMP / JPEG）的像素宽高 `(width, height)`。"""
    n = len(raw)
    if n < 24:
        return None
    if raw.startswith(b"\x89PNG\r\n\x1a\n") and raw[12:16] == b"IHDR":
        w, h = struct.unpack(">II", raw[16:24])
        return (w, h) if w > 0 and h > 0 else None
    if raw.startswith((b"GIF87a", b"GIF89a")):
        w, h = struct.unpack("<HH", raw[6:10])
        return (w, h) if w > 0 and h > 0 else None
    if raw.startswith(b"BM") and n >= 26:
        w, h = struct.unpack("<ii", raw[18:26])
        return (w, abs(h)) if w > 0 and h != 0 else None
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP" and n >= 30:
        chunk = raw[12:16]
        if chunk == b"VP8X" and n >= 30:
            w = 1 + int.from_bytes(raw[24:27], "little")
            h = 1 + int.from_bytes(raw[27:30], "little")
            return (w, h)
        if chunk == b"VP8 " and n >= 30:
            w, h = struct.unpack("<HH", raw[26:30])
            return (w & 0x3FFF, h & 0x3FFF)
        if chunk == b"VP8L" and n >= 25:
            bits = struct.unpack("<I", raw[21:25])[0]
            return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    if raw.startswith(b"\xff\xd8"):
        pos = 2
        while pos + 9 < n:
            if raw[pos] != 0xFF:
                pos += 1
                continue
            while pos < n and raw[pos] == 0xFF:
                pos += 1
            if pos >= n:
                break
            marker = raw[pos]
            pos += 1
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                continue
            if pos + 2 > n:
                break
            seg_len = struct.unpack(">H", raw[pos:pos + 2])[0]
            if seg_len < 2 or pos + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if pos + 7 <= n:
                    h, w = struct.unpack(">HH", raw[pos + 3:pos + 7])
                    return (w, h) if w > 0 and h > 0 else None
            pos += seg_len
    return None


def _run_coro_sync(coro: Any) -> Any:
    """安全同步执行协程：若当前线程已有运行中的事件循环（如 ASGI 协程线程），自动切到独立工作线程执行。"""
    try:
        asyncio.get_running_loop()
        has_loop = True
    except RuntimeError:
        has_loop = False
    if not has_loop:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _peek_head(inp: FileUnpackInput) -> bytes:
    if inp.data is not None:
        return inp.data[:32]
    if inp.local_path and Path(inp.local_path).is_file():
        with open(inp.local_path, "rb") as fh:
            return fh.read(32)
    return b""


def _read_all_bytes(inp: FileUnpackInput) -> bytes | None:
    if inp.data is not None:
        return inp.data
    if inp.local_path and Path(inp.local_path).is_file():
        return Path(inp.local_path).read_bytes()
    return None


def _is_meaningful_image(raw: bytes, width: int | None, height: int | None, is_mask: bool) -> tuple[bool, int | None, int | None]:
    """过滤装饰性小图标（<64px）、透明遮罩层、空碎图（<512B）与极端细长分割线（长宽比 >12:1）。"""
    if is_mask or len(raw) < MIN_EMBEDDED_IMAGE_BYTES:
        return False, width, height
    w, h = width, height
    if not w or not h:
        dims = sniff_image_dimensions(raw)
        if dims is not None:
            w, h = dims
    if w is not None and h is not None:
        if w < MIN_EMBEDDED_IMAGE_PX or h < MIN_EMBEDDED_IMAGE_PX:
            return False, w, h
        ratio = max(w / max(1, h), h / max(1, w))
        if ratio > MAX_IMAGE_ASPECT_RATIO:
            return False, w, h
    return True, w, h


class XbergFileUnpacker(FileUnpacker):
    """通用文件解包实现类：
    1. 图片 / 音频 / 视频文件：直接解包为对应的标准 `image` / `audio` / `video` `ContentBlock`；
    2. 代码源文件：UTF-8 解码后包装为带语法标记的围栏 Markdown 代码块；
    3. PDF / Office（DOCX/DOC/PPTX/PPT/XLSX/XLS/ODS/ODT）/ HTML / EPUB / CSV / JSON / YAML / 邮件：
       经 `xberg` 提取结构化 Markdown 文本、表格及原位内嵌图片（自动去噪、按 SHA-256 存派生 `Blob` 并保留页码 `pages` 定位）。
    """

    def unpack(self, inp: FileUnpackInput, *, trace: str = "-") -> list[UnpackedBlock]:
        head = _peek_head(inp)
        try:
            category, sub_hint = classify_supported_file(inp.name, inp.mime_type, head)
        except Exception as exc:  # noqa: BLE001
            logger.warning("文件前置分类未通过 name={} mime={} err={}", inp.name, inp.mime_type, exc)
            return []

        if category in ("image", "audio", "video"):
            blk: dict[str, Any] = {"type": category, "ref": dict(inp.ref)}
            mime = inp.mime_type if inp.mime_type and inp.mime_type != "application/octet-stream" else sub_hint
            if mime:
                blk["mime_type"] = mime
            if inp.name:
                blk["name"] = inp.name
            if category == "image" and head:
                if inp.data is not None:
                    raw_small = inp.data[:65536]
                elif inp.local_path and Path(inp.local_path).is_file():
                    with open(inp.local_path, "rb") as fh:
                        raw_small = fh.read(65536)
                else:
                    raw_small = head
                dims = sniff_image_dimensions(raw_small)
                if dims:
                    blk["width"], blk["height"] = dims
            return [UnpackedBlock(blk, {})]

        if category == "code":
            raw = _read_all_bytes(inp)
            if not raw:
                return []
            code_txt = raw.decode("utf-8", errors="replace").replace("\x00", "").strip()
            if not code_txt:
                return []
            fence = "````" if "```" in code_txt else "```"
            header_comment = f"文件：`{inp.name}`\n\n" if inp.name else ""
            md = f"{header_comment}{fence}{sub_hint}\n{code_txt}\n{fence}"
            return [UnpackedBlock({"type": "text", "format": "markdown", "text": md}, {})]

        return self._unpack_with_xberg(inp, sub_hint, trace=trace)

    def _unpack_with_xberg(self, inp: FileUnpackInput, mime_hint: str, *, trace: str) -> list[UnpackedBlock]:
        import xberg

        cfg = xberg.ExtractionConfig(
            mime_detection_policy="prefer_content",
            use_cache=False,
            disable_ocr=True,
            output_format="markdown",
            escape_markdown=False,
            images=xberg.ImageExtractionConfig(
                extract_images=True,
                inject_placeholders=True,
                run_ocr_on_images=False,
                append_ocr_text=False,
            ),
            pages=xberg.PageConfig(extract_pages=True),
            security_limits=xberg.SecurityLimits(
                max_compression_ratio=80,
                max_files_in_archive=5000,
                max_content_size=50 * 1024 * 1024,
                max_xml_depth=256,
                max_table_cells=100_000,
            ),
            extraction_timeout_secs=MAX_FILE_EXTRACT_TIMEOUT_SECS,
        )
        eff_mime = (
            inp.mime_type if (inp.mime_type and inp.mime_type != "application/octet-stream")
            else (mime_hint if mime_hint != "application/octet-stream" else None)
        )
        if inp.local_path and Path(inp.local_path).is_file():
            ext_inp = xberg.ExtractInput(
                kind="uri", uri=str(Path(inp.local_path).resolve()),
                filename=inp.name or Path(inp.local_path).name, mime_type=eff_mime,
            )
        elif inp.data is not None:
            ext_inp = xberg.ExtractInput(
                kind="bytes", bytes=inp.data, filename=inp.name or None, mime_type=eff_mime,
            )
        else:
            return []

        try:
            res = _run_coro_sync(xberg.extract(ext_inp, cfg))
        except Exception as exc:  # noqa: BLE001
            logger.warning("xberg 解析文件失败 name={} mime={} err={}", inp.name, eff_mime, exc)
            return []

        if not res.results:
            return []
        doc = res.results[0]
        image_blocks = self._prepare_extracted_images(doc.images or [], inp.name, inp.put_derived_blob)

        out: list[UnpackedBlock] = []
        used_img_indices: set[int] = set()
        pages = list(doc.pages or [])
        has_multi_pages = len(pages) > 1 or (
            len(pages) == 1 and (eff_mime == "application/pdf" or (inp.name or "").lower().endswith((".pdf", ".pptx", ".ppt")))
        )

        if pages:
            raw_imgs = list(doc.images or [])
            for pg in pages:
                pnum = int(getattr(pg, "page_number", 1) or 1)
                loc = {"pages": [pnum, pnum]} if has_multi_pages else {}
                sheet = getattr(pg, "sheet_name", None)
                notes = getattr(pg, "speaker_notes", None)
                page_md = str(getattr(pg, "content", "") or "")
                if sheet and sheet.strip() and not page_md.lstrip().startswith("#"):
                    page_md = f"## 工作表：{sheet.strip()}\n\n{page_md}"
                if notes and notes.strip():
                    page_md = f"{page_md.rstrip()}\n\n> 演讲备注：{notes.strip()}"
                page_raw_imgs = [im for im in raw_imgs if getattr(im, "page_number", None) == pnum]
                out.extend(self._interleave_markdown_and_images(
                    page_md, image_blocks, loc, used_img_indices, page_raw_imgs=page_raw_imgs
                ))
                for img_idx in (getattr(pg, "image_indices", None) or []):
                    if img_idx in image_blocks and img_idx not in used_img_indices:
                        used_img_indices.add(img_idx)
                        out.append(UnpackedBlock(dict(image_blocks[img_idx]), dict(loc)))
        else:
            full_md = str(doc.content or "")
            out.extend(self._interleave_markdown_and_images(full_md, image_blocks, {}, used_img_indices))
            for img_idx, iblk in sorted(image_blocks.items()):
                if img_idx not in used_img_indices:
                    used_img_indices.add(img_idx)
                    out.append(UnpackedBlock(dict(iblk), {}))

        step("文件前置解包", f"文件 {inp.name or '<unnamed>'} 解包完成：共 {len(out)} 个内容块（提取有效插图 {len(image_blocks)} 张）",
             name=inp.name, mime_type=doc.mime_type, pages=len(pages), blocks=len(out),
             extracted_images=len(image_blocks), trace_id=trace)
        return out

    @staticmethod
    def _prepare_extracted_images(raw_images: list[Any], parent_name: str,
                                  put_derived: DerivedBlobSaver | None) -> dict[int, dict[str, Any]]:
        """过滤有效内嵌图、剔除跨页重复水印/页眉 Logo，并通过 `put_derived` 按 SHA-256 去重落入 Blob。"""
        if not raw_images or put_derived is None:
            return {}

        # 统计同一图片哈希在文档中重复出现的次数：跨多页重复 >= 3 次的通常是页眉/页脚 Logo 或背景底纹，仅保留首次
        sha_counts: dict[str, int] = {}
        staged: list[tuple[int, bytes, str, int | None, int | None, str]] = []
        for im in raw_images:
            raw_data = getattr(im, "data", None)
            if not isinstance(raw_data, (bytes, bytearray)) or not raw_data:
                continue
            b_data = bytes(raw_data)
            ok, w, h = _is_meaningful_image(
                b_data, getattr(im, "width", None), getattr(im, "height", None), bool(getattr(im, "is_mask", False))
            )
            if not ok:
                continue
            idx = int(getattr(im, "image_index", len(staged)))
            fmt = str(getattr(im, "format", "png") or "png").lower().lstrip(".")
            sha = hashlib.sha256(b_data).hexdigest()
            sha_counts[sha] = sha_counts.get(sha, 0) + 1
            staged.append((idx, b_data, fmt, w, h, sha))

        seen_repeated_sha: set[str] = set()
        out: dict[int, dict[str, Any]] = {}
        stem = Path(parent_name).stem if parent_name else "doc"
        for idx, b_data, fmt, w, h, sha in staged:
            if sha_counts.get(sha, 0) >= 3:
                if sha in seen_repeated_sha:
                    continue
                seen_repeated_sha.add(sha)
            mime = _FMT_TO_MIME.get(fmt, "image/png")
            ext = "jpg" if fmt == "jpeg" else fmt
            derived_name = f"{stem}_img_{idx}.{ext}"
            bid = put_derived(b_data, mime, derived_name)
            blk: dict[str, Any] = {
                "type": "image",
                "ref": {"blob_id": bid},
                "mime_type": mime,
                "name": derived_name,
            }
            if w is not None and h is not None:
                blk["width"], blk["height"] = w, h
            out[idx] = blk
        return out

    @staticmethod
    def _interleave_markdown_and_images(md: str, image_blocks: dict[int, dict[str, Any]],
                                        loc: dict[str, Any],
                                        used_indices: set[int], *,
                                        page_raw_imgs: list[Any] | None = None) -> list[UnpackedBlock]:
        """按 xberg 注入的 `![](image_{idx}.ext)` 占位符将 Markdown 正文与提取出的图片块原位穿插组装。
        兼容 PDF 全局图片编号与 PPTX 单页局部从 0 编号两种模式。"""
        if not md or not md.strip():
            return []
        matches = list(_IMG_PLACEHOLDER_RE.finditer(md))
        use_page_local = bool(
            matches and page_raw_imgs
            and int(matches[0].group(1)) == 0
            and int(getattr(page_raw_imgs[0], "image_index", 0)) != 0
        )
        blocks: list[UnpackedBlock] = []
        cursor = 0
        for m in matches:
            before = md[cursor:m.start()].strip()
            if before:
                blocks.append(UnpackedBlock({"type": "text", "format": "markdown", "text": before}, dict(loc)))
            raw_idx = int(m.group(1))
            if use_page_local and page_raw_imgs and raw_idx < len(page_raw_imgs):
                img_idx = int(getattr(page_raw_imgs[raw_idx], "image_index", raw_idx))
            else:
                img_idx = raw_idx
            if img_idx in image_blocks and img_idx not in used_indices:
                used_indices.add(img_idx)
                blocks.append(UnpackedBlock(dict(image_blocks[img_idx]), dict(loc)))
            cursor = m.end()
        tail = md[cursor:].strip()
        if tail:
            blocks.append(UnpackedBlock({"type": "text", "format": "markdown", "text": tail}, dict(loc)))
        return blocks
