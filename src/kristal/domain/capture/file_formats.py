"""`media/file` 前置文件格式白名单、分类与魔数安全校验规则（docs/data-model.md §media）。

单一职责（纯领域层规则，无任何第三方依赖）：
1. 维护解析器与多模态管线实际可处理的文件格式白名单（文档/演示、表格/结构化数据、网页/邮件/纯文本、源代码、图片/音频/视频）；
2. 明确拦截不支持或高风险的二进制格式（可执行程序、系统镜像、加密/未知二进制、以及 `.zip/.tar/.7z/.rar` 等压缩包以根绝压缩炸弹）；
3. 结合扩展名、声明 MIME 与文件头魔数（Magic Bytes）识别真实文件类别（`document` / `code` / `image` / `audio` / `video`），拦截伪造扩展名。
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Literal

from ..errors import schema_invalid

FileCategory = Literal["document", "code", "image", "audio", "video"]

# 明确拒收的压缩包与二进制可执行/镜像扩展名（防 Zip Bomb 与垃圾二进制入库）
FORBIDDEN_EXTENSIONS: frozenset[str] = frozenset({
    "zip", "tar", "gz", "tgz", "bz2", "tbz2", "xz", "txz", "7z", "rar", "zst", "lz4",
    "exe", "dll", "so", "dylib", "bin", "dmg", "pkg", "iso", "img", "apk", "ipa", "msi", "deb", "rpm",
    "wasm", "pyc", "pyo", "class", "jar", "war", "o", "a", "lib",
    "ttf", "otf", "woff", "woff2", "eot",
    "sqlite", "sqlite3", "db", "mdb", "parquet", "feather", "npy", "npz", "pt", "pth", "safetensors", "onnx",
})

FORBIDDEN_MIME_PREFIXES: tuple[str, ...] = (
    "application/zip",
    "application/x-zip",
    "application/x-tar",
    "application/gzip",
    "application/x-gzip",
    "application/x-7z",
    "application/x-rar",
    "application/vnd.rar",
    "application/x-bzip",
    "application/x-xz",
    "application/x-msdownload",
    "application/x-executable",
    "application/x-mach-binary",
    "application/x-sharedlib",
    "application/x-apple-diskimage",
    "application/vnd.android.package-archive",
    "font/",
)

# 代码源文件扩展名 -> Markdown 代码围栏语言名
CODE_EXTENSION_LANG: dict[str, str] = {
    "py": "python", "pyi": "python",
    "js": "javascript", "mjs": "javascript", "cjs": "javascript", "jsx": "jsx",
    "ts": "typescript", "tsx": "tsx",
    "go": "go", "rs": "rust", "java": "java", "kt": "kotlin", "kts": "kotlin",
    "swift": "swift", "c": "c", "h": "c", "cpp": "cpp", "cc": "cpp", "cxx": "cpp", "hpp": "cpp",
    "cs": "csharp", "rb": "ruby", "php": "php", "scala": "scala", "lua": "lua", "r": "r",
    "sh": "bash", "bash": "bash", "zsh": "zsh", "ps1": "powershell",
    "sql": "sql", "proto": "protobuf", "graphql": "graphql", "gql": "graphql",
    "json": "json", "jsonl": "json", "yaml": "yaml", "yml": "yaml", "toml": "toml",
    "css": "css", "scss": "scss", "less": "less",
    "dockerfile": "dockerfile", "makefile": "makefile", "cmake": "cmake",
    "vue": "vue", "svelte": "svelte", "dart": "dart", "zig": "zig", "elixir": "elixir", "ex": "elixir",
}

# 富文档、表格、演示、标记与结构化数据扩展名（交由 xberg 解析）
DOCUMENT_EXTENSIONS: frozenset[str] = frozenset({
    # PDF & Office & OpenDocument & eBook
    "pdf", "docx", "doc", "docm", "dotx", "odt", "rtf",
    "pptx", "ppt", "pptm", "ppsx", "odp",
    "xlsx", "xls", "xlsm", "xlsb", "ods",
    "epub", "fb2",
    # Web, Email & Markup
    "html", "htm", "xhtml", "xml", "eml", "msg",
    "md", "markdown", "txt", "text", "log", "rst", "org", "tex", "bib", "ipynb",
    # Structured data & tabular
    "csv", "tsv", "json", "jsonl", "ndjson", "yaml", "yml", "toml", "ini", "cfg", "conf",
})

IMAGE_EXTENSIONS: frozenset[str] = frozenset({
    "png", "jpg", "jpeg", "gif", "webp", "bmp", "tif", "tiff",
})

AUDIO_EXTENSIONS: frozenset[str] = frozenset({
    "wav", "mp3", "m4a", "aac", "ogg", "oga", "opus", "flac",
})

VIDEO_EXTENSIONS: frozenset[str] = frozenset({
    "mp4", "m4v", "mov", "webm", "mkv", "avi",
})

# ZIP 容器合法的现代文档扩展名与 MIME（只有这些允许携带 PK\x03\x04 文件头，普通 .zip 直接拦截）
_ZIP_BASED_DOC_EXTS: frozenset[str] = frozenset({
    "docx", "docm", "dotx", "pptx", "pptm", "ppsx", "xlsx", "xlsm", "xlsb",
    "odt", "ods", "odp", "epub",
})
_ZIP_BASED_DOC_MIMES: frozenset[str] = frozenset({
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-word.document.macroenabled.12",
    "application/vnd.ms-powerpoint.presentation.macroenabled.12",
    "application/vnd.ms-excel.sheet.macroenabled.12",
    "application/vnd.ms-excel.sheet.binary.macroenabled.12",
    "application/vnd.oasis.opendocument.text",
    "application/vnd.oasis.opendocument.spreadsheet",
    "application/vnd.oasis.opendocument.presentation",
    "application/epub+zip",
})

SUPPORTED_DOCUMENT_MIMES: frozenset[str] = _ZIP_BASED_DOC_MIMES | frozenset({
    "application/pdf",
    "application/msword",
    "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint",
    "application/rtf", "text/rtf",
    "application/json", "application/ld+json", "application/x-ndjson",
    "application/xml", "text/xml",
    "application/yaml", "application/x-yaml", "text/yaml",
    "application/toml",
    "application/x-ipynb+json",
    "message/rfc822", "application/vnd.ms-outlook",
    "text/html", "application/xhtml+xml",
    "text/markdown", "text/x-markdown",
    "text/csv", "text/tab-separated-values",
    "text/plain", "text/x-rst", "text/org",
})

CODE_MIMES: dict[str, str] = {
    "text/x-python": "python", "application/x-python-code": "python",
    "text/javascript": "javascript", "application/javascript": "javascript",
    "application/typescript": "typescript", "text/x-typescript": "typescript",
    "text/x-sql": "sql", "application/sql": "sql",
    "text/x-go": "go", "text/x-rust": "rust", "text/x-java-source": "java", "text/x-java": "java",
    "text/x-c": "c", "text/x-c++": "cpp", "text/x-shellscript": "bash", "application/x-sh": "bash",
    "application/json": "json", "application/x-yaml": "yaml", "application/yaml": "yaml", "text/yaml": "yaml",
    "application/toml": "toml",
    "text/css": "css",
}


def ext_of(name: str | None) -> str:
    if not name:
        return ""
    base = PurePosixPath(name.replace("\\", "/")).name.lower()
    if base in ("dockerfile", "makefile"):
        return base
    if "." not in base:
        return ""
    return base.rsplit(".", 1)[-1].strip()


def _detect_executable_or_archive_head(head: bytes, ext: str, mime: str) -> str | None:
    """检测伪造或禁止的文件头魔数，命中时返回拒绝原因。"""
    if not head:
        return None
    if head.startswith(b"\x7fELF") or head.startswith(b"MZ") or head[:4] in (
        b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"
    ):
        return "不支持可执行程序或二进制动态库文件"
    if head.startswith(b"\x00asm"):
        return "不支持 WebAssembly 二进制文件"
    if head.startswith(b"SQLite format 3\x00"):
        return "不支持原始 SQLite 数据库二进制文件"
    if head.startswith((b"\x1f\x8b", b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07", b"BZh", b"\xfd7zXZ\x00")):
        return "不支持压缩包文件（请解压后上传具体文档或媒体文件）"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        if ext not in _ZIP_BASED_DOC_EXTS and mime not in _ZIP_BASED_DOC_MIMES:
            return "不支持通用 ZIP 压缩包（仅支持 docx/pptx/xlsx/epub/odt 等标准文档容器）"
    return None


def classify_supported_file(name: str | None, mime_type: str | None, head: bytes = b"", *,
                            path: str = "$.payload") -> tuple[FileCategory, str]:
    """校验并返回 `(文件大类, 规范化子提示如代码语言或真实MIME)`；不支持或高危格式直接抛 `42201 schema_invalid`。"""
    ext = ext_of(name)
    mime = (mime_type or "").lower().split(";")[0].strip()

    if ext in FORBIDDEN_EXTENSIONS:
        raise schema_invalid(f"不支持的文件格式 .{ext}（仅支持可解析的文档、表格、代码、网页与音视图文件）", path)
    if any(mime.startswith(pfx) for pfx in FORBIDDEN_MIME_PREFIXES):
        raise schema_invalid(f"不支持的文件 MIME 类型 {mime!r}", path)

    bad_head = _detect_executable_or_archive_head(head, ext, mime)
    if bad_head:
        raise schema_invalid(bad_head, path)

    # 1. 按文件头魔数优先识别真实媒体或 PDF
    if head.startswith(b"%PDF-"):
        return "document", "application/pdf"
    if head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")) or (
        head.startswith(b"RIFF") and head[8:12] == b"WEBP"
    ):
        return "image", mime if mime.startswith("image/") else "image/png"
    if (head.startswith(b"RIFF") and head[8:12] == b"WAVE") or head.startswith(
        (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"fLaC")
    ):
        return "audio", mime if mime.startswith("audio/") else "audio/wav"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        if ext in AUDIO_EXTENSIONS or mime.startswith("audio/"):
            return "audio", mime if mime.startswith("audio/") else "audio/mp4"
        return "video", mime if mime.startswith("video/") else "video/mp4"

    # 2. 代码源文件优先保留语法围栏
    if ext in CODE_EXTENSION_LANG:
        return "code", CODE_EXTENSION_LANG[ext]
    if mime in CODE_MIMES:
        return "code", CODE_MIMES[mime]

    # 3. 显式媒体扩展名或 MIME
    if ext in IMAGE_EXTENSIONS or mime.startswith("image/"):
        if mime == "image/svg+xml" or ext == "svg":
            return "document", "image/svg+xml"
        return "image", mime or f"image/{'jpeg' if ext == 'jpg' else ext}"
    if ext in AUDIO_EXTENSIONS or mime.startswith("audio/"):
        return "audio", mime or f"audio/{ext or 'wav'}"
    if ext in VIDEO_EXTENSIONS or mime.startswith("video/"):
        return "video", mime or f"video/{ext or 'mp4'}"

    # 4. 受支持的富文档 / Office / 表格 / 网页 / 纯文本
    if ext in DOCUMENT_EXTENSIONS:
        return "document", mime or "application/octet-stream"
    if mime in SUPPORTED_DOCUMENT_MIMES or (mime.startswith("text/") and mime != "text/vnd.trolltech.linguist"):
        return "document", mime

    raise schema_invalid(
        f"不支持的文件格式（name={name!r}, mime_type={mime_type!r}）：仅支持文档(PDF/Office/EPUB/HTML/MD/TXT)、表格/结构化数据(CSV/JSON/YAML/XLSX)、主流代码文件及图音视频",
        path,
    )
