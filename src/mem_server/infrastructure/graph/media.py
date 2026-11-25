"""样本媒体：截取片段（ffmpeg）、存取样本小文件、给模型签 URL（internals/storage.md §2、concepts §8.4）。

- FfmpegClipper：音频截段并转成 16k 单声道 wav（模型和以后的声纹都吃这个）；视频截段（mp4）；图片按相对坐标裁框（jpg）。
  ffmpeg 从服务端可读的 URL 读，只拉要的那一段（-ss 在 -i 前，按时间定位），不整文件下载；超时 60 秒。
- RosMediaStore：样本文件放 ROS 的 person-samples/{哈希(账号域, 用户)}/ 下；给模型的 URL 用外网域名签（MAAS 访问不到 ROS 内网域名）、10 分钟；ffmpeg 读原文件用内网域名。
- MemoryMediaStore：单测、本地：文件放进程内存，URL 是 mem://（mock 模型不读它）。
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Sequence

from loguru import logger

from mem_server.domain.graph.identify import MediaClipper
from mem_server.domain.models import BlobRecord

MODEL_URL_TTL = 600        # 给模型的签名 URL 有效期【初值】
FFMPEG_TIMEOUT = 60
_EXT = {"audio/wav": ".wav", "video/mp4": ".mp4", "image/jpeg": ".jpg"}


def media_of(mime: str) -> str:
    return "image" if mime.startswith("image/") else "video" if mime.startswith("video/") else "audio"


class FfmpegClipper(MediaClipper):
    def __init__(self, binary: str | None = None):
        self.binary = binary or shutil.which("ffmpeg") or "ffmpeg"

    def clip(self, source: str | bytes, media: str, range_ms: Sequence[int] | None,
             region: dict[str, float] | None) -> tuple[bytes, str, int | None]:
        with tempfile.TemporaryDirectory(prefix="clip-") as tmp:
            src = source
            if isinstance(source, bytes):
                src = str(Path(tmp) / "in")
                Path(src).write_bytes(source)
            pre, post = [], []
            if range_ms and media in ("audio", "video"):
                start, end = max(0, int(range_ms[0])), int(range_ms[1])
                pre += ["-ss", f"{start / 1000:.3f}"]
                post += ["-t", f"{max(0.1, (end - start) / 1000):.3f}"]
            if media == "audio":
                out, mime = str(Path(tmp) / "out.wav"), "audio/wav"
                post += ["-vn", "-ac", "1", "-ar", "16000", "-f", "wav"]
            elif media == "video":
                out, mime = str(Path(tmp) / "out.mp4"), "video/mp4"
                post += ["-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", "-movflags", "+faststart"]
                if region:
                    post += ["-vf", _crop(region)]
            else:
                out, mime = str(Path(tmp) / "out.jpg"), "image/jpeg"
                post += ["-frames:v", "1", "-q:v", "3"] + (["-vf", _crop(region)] if region else [])
            cmd = [self.binary, "-nostdin", "-loglevel", "error", "-y", *pre, "-i", src, *post, out]
            r = subprocess.run(cmd, capture_output=True, timeout=FFMPEG_TIMEOUT)
            if r.returncode != 0 or not Path(out).exists():
                raise RuntimeError(f"ffmpeg 截取失败 media={media} code={r.returncode} err={r.stderr[-200:]!r}")
            data = Path(out).read_bytes()
        duration = int(range_ms[1] - range_ms[0]) if range_ms else None
        return data, mime, duration


def _crop(region: dict[str, float]) -> str:
    """相对坐标（0–1）的框 → ffmpeg crop 表达式（按原图宽高算，不用先读尺寸）。"""
    x, y = float(region.get("x", 0)), float(region.get("y", 0))
    w, h = float(region.get("w", 1)), float(region.get("h", 1))
    return f"crop=trunc(iw*{w:.4f}/2)*2:trunc(ih*{h:.4f}/2)*2:iw*{x:.4f}:ih*{y:.4f}"


class RosMediaStore:
    """样本文件和原文件的读取地址都在 ROS。原文件的 key 和 RosBlobStorage 同一个规则（blob_object_key）。"""

    def __init__(self, ros):
        self.ros = ros

    def _blob_key(self, blob: BlobRecord) -> str:
        from mem_server.infrastructure.storage.ros_blobs import blob_object_key
        return blob_object_key(self.ros, blob)

    def source(self, blob: BlobRecord) -> str:
        """ffmpeg 读原文件用的地址（服务端在内网，用内网域名）。"""
        return self.ros.presign_get_internal(self._blob_key(blob), 900)

    def put(self, d: str, u: str, name: str, data: bytes, mime: str) -> dict[str, Any]:
        owner = hashlib.sha1(f"{d}\n{u}".encode()).hexdigest()[:16]
        key = self.ros.object_key("person-samples", owner, name + _EXT.get(mime, ""))
        self.ros.put_bytes(key, data, mime)
        return {"key": key, "mime": mime, "size": len(data)}

    def sign(self, ref: dict[str, Any], blob: BlobRecord | None = None) -> str:
        """给模型的地址：样本小文件按 key；整文件（注册时上传的照片、声音）按 blob。
        用外网域名签：模型服务（MAAS）访问不到 ROS 的内网域名（2026-11-16 实测：外网 1 秒返回，内网 100 秒超时）。"""
        if blob is not None:
            return self.ros.presign_get(self._blob_key(blob), MODEL_URL_TTL)
        return self.ros.presign_get(ref["key"], MODEL_URL_TTL)

    def delete(self, ref: dict[str, Any]) -> None:
        if ref and ref.get("key"):
            try:
                self.ros.delete(ref["key"])
            except Exception:  # noqa: BLE001  样本文件删不掉只是多占一点空间，不影响正确性
                logger.warning("样本文件删除失败 key={}", ref["key"])


class MemoryMediaStore:
    """单测、本地：原文件从内存 mock OSS 读，样本小文件放进程内存。"""

    def __init__(self, blob_storage=None):
        self.blob_storage = blob_storage
        self.files: dict[str, tuple[bytes, str]] = {}
        self._lock = threading.Lock()

    def source(self, blob: BlobRecord) -> bytes:
        data = self.blob_storage.read(blob) if self.blob_storage is not None else None
        return data or b""

    def put(self, d: str, u: str, name: str, data: bytes, mime: str) -> dict[str, Any]:
        owner = hashlib.sha1(f"{d}\n{u}".encode()).hexdigest()[:16]
        key = f"person-samples/{owner}/{name}{_EXT.get(mime, '')}"
        with self._lock:
            self.files[key] = (data, mime)
        return {"key": key, "mime": mime, "size": len(data)}

    def sign(self, ref: dict[str, Any], blob: BlobRecord | None = None) -> str:
        return f"mem://{blob.blob_id if blob is not None else ref['key']}"

    def delete(self, ref: dict[str, Any]) -> None:
        with self._lock:
            self.files.pop((ref or {}).get("key", ""), None)


class PassthroughClipper(MediaClipper):
    """单测用：不调 ffmpeg，原样返回（内容带上片段信息，便于断言）。"""

    def clip(self, source: str | bytes, media: str, range_ms: Sequence[int] | None,
             region: dict[str, float] | None) -> tuple[bytes, str, int | None]:
        mime = {"audio": "audio/wav", "video": "video/mp4"}.get(media, "image/jpeg")
        body = (source if isinstance(source, bytes) else source.encode())[:64]
        return body + f"|{range_ms}|{region}".encode(), mime, int(range_ms[1] - range_ms[0]) if range_ms else None
