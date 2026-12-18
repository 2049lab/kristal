"""写入端内联多模态块归一化与自动落 Blob（docs/data-model.md ContentBlock）。

支持调用方在对话 messages 或文档 content/attachments 中直接提交：
1. 标准媒体块（image/audio/video/file）携带 `data`（Base64 或 `data:<mime>;base64,...`）或 `ref.url` 为 `data:` URI；
2. OpenAI 多模态格式：`image_url`、`video_url`、`input_audio`；
3. Anthropic / Claude Code 多模态格式：`source = {"type": "base64" | "url", ...}`。

所有内联二进制自动解码并写入 BlobStorage（按 sha256 秒传去重），原地替换为标准 `ref: {"blob_id": "..."}`；
严禁将任何字符串当作服务端本机文件路径读取，杜绝任意文件读取风险。
"""

from __future__ import annotations

import base64
import binascii
from typing import Any, Callable, Mapping

from kristal.domain.errors import DomainError
from kristal.domain.models import Kind

PutBlobFn = Callable[[bytes, str, str | None], str]

_DEFAULT_MIME = {
    "image": "image/png",
    "audio": "audio/wav",
    "video": "video/mp4",
    "file": "application/octet-stream",
}
_AUDIO_FMT_MIME = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "aac": "audio/aac",
    "ogg": "audio/ogg",
    "flac": "audio/flac",
    "webm": "audio/webm",
}


def sniff_mime(raw: bytes, fallback_type: str = "file", explicit_mime: str | None = None) -> str:
    if explicit_mime and "/" in explicit_mime:
        return explicit_mime.split(";")[0].strip()
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WAVE":
        return "audio/wav"
    if raw.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
        return "audio/mpeg"
    if raw.startswith(b"OggS"):
        return "audio/ogg"
    if raw.startswith(b"fLaC"):
        return "audio/flac"
    if len(raw) >= 12 and raw[4:8] == b"ftyp":
        return "audio/mp4" if fallback_type == "audio" else "video/mp4"
    if raw.startswith(b"%PDF-"):
        return "application/pdf"
    return _DEFAULT_MIME.get(fallback_type, "application/octet-stream")


def _decode_inline_b64(value: Any, path: str) -> tuple[bytes, str | None]:
    """解析 `data:<mime>;base64,...` 或纯 Base64 字符串；拒绝本地路径与非法编码。"""
    if not isinstance(value, str) or not value.strip():
        raise DomainError(422, "schema_invalid", "内联媒体 data 必须是非空 Base64 字符串", {"path": path})
    s = value.strip()
    if s.startswith(("/", "./", "../", "~/", "file://")):
        raise DomainError(422, "schema_invalid", "HTTP JSON 不接受本地文件路径，请传 Base64 或使用 SDK 传入 Path 对象",
                          {"path": path})
    header_mime: str | None = None
    if s.startswith("data:"):
        if ";base64," not in s:
            raise DomainError(422, "schema_invalid", "data URI 必须使用 ;base64, 编码", {"path": path})
        head, b64_part = s.split(";base64,", 1)
        mime_candidate = head[5:].strip()
        if "/" in mime_candidate:
            header_mime = mime_candidate.split(";")[0].strip()
    else:
        b64_part = "".join(s.split())
        # 纯 Base64 至少应为合法字母表且长度合理，防止普通短词或路径误解码成乱码字节
        if len(b64_part) < 8:
            raise DomainError(422, "schema_invalid", "内联媒体 data 不是有效的 Base64 内容", {"path": path})
    cleaned = "".join(b64_part.split())
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError):
        raise DomainError(422, "schema_invalid", "内联媒体 data Base64 解码失败", {"path": path}) from None
    if not raw:
        raise DomainError(422, "schema_invalid", "内联媒体解码后字节为空", {"path": path})
    return raw, header_mime


def _convert_block(b: Any, path: str, put_blob: PutBlobFn) -> Any:
    if not isinstance(b, Mapping):
        return b
    t = b.get("type")
    if t == "json" or t == "text":
        return dict(b)

    # 1. OpenAI image_url / video_url 格式
    if t in ("image_url", "video_url"):
        media_kind = "image" if t == "image_url" else "video"
        spec = b.get(t)
        url = spec.get("url") if isinstance(spec, Mapping) else (spec if isinstance(spec, str) else None)
        if not isinstance(url, str) or not url.strip():
            raise DomainError(422, "schema_invalid", f"{t} 缺少有效的 url", {"path": f"{path}.{t}"})
        extra = {k: b[k] for k in ("name", "description", "width", "height", "duration_ms", "time_ms") if k in b}
        if url.startswith("data:"):
            raw, h_mime = _decode_inline_b64(url, f"{path}.{t}.url")
            mime = sniff_mime(raw, media_kind, b.get("mime_type") or h_mime)
            bid = put_blob(raw, mime, b.get("name"))
            return {"type": media_kind, "ref": {"blob_id": bid}, "mime_type": mime, **extra}
        return {"type": media_kind, "ref": {"url": url.strip()}, **({"mime_type": b["mime_type"]} if b.get("mime_type") else {}), **extra}

    # 2. OpenAI input_audio 格式
    if t == "input_audio":
        spec = b.get("input_audio")
        if not isinstance(spec, Mapping) or not isinstance(spec.get("data"), str):
            raise DomainError(422, "schema_invalid", "input_audio 需要包含字符串 data", {"path": f"{path}.input_audio"})
        raw, h_mime = _decode_inline_b64(spec["data"], f"{path}.input_audio.data")
        fmt = str(spec.get("format") or "").lower().strip()
        mime = sniff_mime(raw, "audio", b.get("mime_type") or h_mime or _AUDIO_FMT_MIME.get(fmt))
        extra = {k: b[k] for k in ("name", "description", "duration_ms", "time_ms") if k in b}
        bid = put_blob(raw, mime, b.get("name"))
        return {"type": "audio", "ref": {"blob_id": bid}, "mime_type": mime, **extra}

    # 3. Anthropic / Claude Code source 格式（image / document）
    if t in ("image", "document", "audio", "video", "file") and isinstance(b.get("source"), Mapping):
        src = b["source"]
        src_type = src.get("type")
        media_type = str(src.get("media_type") or b.get("mime_type") or "").strip()
        target_type = "image" if media_type.startswith("image/") else ("file" if t == "document" else str(t))
        extra = {k: b[k] for k in ("name", "path", "width", "height", "duration_ms", "time_ms", "description") if k in b}
        if src_type == "base64":
            raw, h_mime = _decode_inline_b64(src.get("data"), f"{path}.source.data")
            mime = sniff_mime(raw, target_type, media_type or h_mime)
            bid = put_blob(raw, mime, b.get("name"))
            return {"type": target_type, "ref": {"blob_id": bid}, "mime_type": mime, **extra}
        if src_type == "url" and isinstance(src.get("url"), str) and src["url"].strip():
            out = {"type": target_type, "ref": {"url": src["url"].strip()}, **extra}
            if media_type:
                out["mime_type"] = media_type
            return out

    # 4. 标准媒体块（image / audio / video / file）携带内联 data 或 ref.url 为 data:...;base64,...
    if t in ("image", "audio", "video", "file"):
        out = dict(b)
        if "data" in out and out["data"] is not None:
            if out.get("ref") is not None:
                raise DomainError(422, "schema_invalid", "内容块不能同时传 ref 和内联 data", {"path": path})
            raw_val = out.pop("data")
            raw, h_mime = _decode_inline_b64(raw_val, f"{path}.data")
            mime = sniff_mime(raw, str(t), out.get("mime_type") or h_mime)
            bid = put_blob(raw, mime, out.get("name"))
            out["ref"] = {"blob_id": bid}
            out.setdefault("mime_type", mime)
            return out
        ref = out.get("ref")
        if isinstance(ref, Mapping) and isinstance(ref.get("url"), str) and ref["url"].startswith("data:"):
            raw, h_mime = _decode_inline_b64(ref["url"], f"{path}.ref.url")
            mime = sniff_mime(raw, str(t), out.get("mime_type") or h_mime)
            bid = put_blob(raw, mime, out.get("name"))
            out["ref"] = {"blob_id": bid}
            out.setdefault("mime_type", mime)
            return out
        return out

    return dict(b)


def extract_inline_media(kind: str | Kind, payload: dict[str, Any], put_blob: PutBlobFn) -> dict[str, Any]:
    """扫描 conversation / document 原文中的内容块，将内联二进制自动落入 Blob 并替换为标准 ref。"""
    if not isinstance(payload, dict):
        return payload
    k = str(kind)
    if k == Kind.CONVERSATION:
        msgs = payload.get("messages")
        if not isinstance(msgs, list):
            return payload
        new_msgs = []
        changed = False
        for i, m in enumerate(msgs):
            if not isinstance(m, Mapping):
                new_msgs.append(m)
                continue
            mc = dict(m)
            content = mc.get("content")
            if isinstance(content, list):
                conv = [_convert_block(b, f"$.payload.messages[{i}].content[{j}]", put_blob)
                        for j, b in enumerate(content)]
                if conv != content:
                    mc["content"] = conv
                    changed = True
            ao = mc.get("async_output")
            if isinstance(ao, Mapping) and isinstance(ao.get("content"), list):
                ao_conv = [_convert_block(b, f"$.payload.messages[{i}].async_output.content[{j}]", put_blob)
                           for j, b in enumerate(ao["content"])]
                if ao_conv != ao["content"]:
                    mc["async_output"] = {**ao, "content": ao_conv}
                    changed = True
            new_msgs.append(mc)
        return {**payload, "messages": new_msgs} if changed else payload

    if k == Kind.DOCUMENT:
        out = dict(payload)
        changed = False
        for field in ("content", "attachments"):
            blocks = out.get(field)
            if isinstance(blocks, list):
                conv = [_convert_block(b, f"$.payload.{field}[{j}]", put_blob) for j, b in enumerate(blocks)]
                if conv != blocks:
                    out[field] = conv
                    changed = True
        return out if changed else payload

    if k == Kind.MEDIA:
        out = dict(payload)
        mtype = str(out.get("media_type") or "file")
        changed = False
        if out.get("data") is not None:
            if out.get("ref") is not None or out.get("files") is not None:
                raise DomainError(422, "schema_invalid", "media 不能同时传内联 data 与 ref / files",
                                  {"path": "$.payload.data"})
            raw_val = out.pop("data")
            raw, h_mime = _decode_inline_b64(raw_val, "$.payload.data")
            mime = sniff_mime(raw, mtype, out.get("mime_type") or h_mime)
            bid = put_blob(raw, mime, out.get("name") or out.get("title"))
            out["ref"] = {"blob_id": bid}
            out.setdefault("mime_type", mime)
            changed = True
        elif isinstance(out.get("ref"), Mapping) and isinstance(out["ref"].get("url"), str) \
                and out["ref"]["url"].startswith("data:"):
            raw, h_mime = _decode_inline_b64(out["ref"]["url"], "$.payload.ref.url")
            mime = sniff_mime(raw, mtype, out.get("mime_type") or h_mime)
            bid = put_blob(raw, mime, out.get("name") or out.get("title"))
            out["ref"] = {"blob_id": bid}
            out.setdefault("mime_type", mime)
            changed = True

        files = out.get("files")
        if isinstance(files, list):
            new_files = []
            for idx, f in enumerate(files):
                if not isinstance(f, Mapping):
                    new_files.append(f)
                    continue
                fc = dict(f)
                fpath = f"$.payload.files[{idx}]"
                if fc.get("data") is not None:
                    if fc.get("ref") is not None:
                        raise DomainError(422, "schema_invalid", "media.files 项不能同时传 ref 与内联 data",
                                          {"path": f"{fpath}.data"})
                    raw_val = fc.pop("data")
                    raw, h_mime = _decode_inline_b64(raw_val, f"{fpath}.data")
                    mime = sniff_mime(raw, mtype, fc.get("mime_type") or h_mime)
                    bid = put_blob(raw, mime, fc.get("name"))
                    fc["ref"] = {"blob_id": bid}
                    fc.setdefault("mime_type", mime)
                    changed = True
                elif isinstance(fc.get("ref"), Mapping) and isinstance(fc["ref"].get("url"), str) \
                        and fc["ref"]["url"].startswith("data:"):
                    raw, h_mime = _decode_inline_b64(fc["ref"]["url"], f"{fpath}.ref.url")
                    mime = sniff_mime(raw, mtype, fc.get("mime_type") or h_mime)
                    bid = put_blob(raw, mime, fc.get("name"))
                    fc["ref"] = {"blob_id": bid}
                    fc.setdefault("mime_type", mime)
                    changed = True
                new_files.append(fc)
            if changed:
                out["files"] = new_files
        return out if changed else payload

    return payload
