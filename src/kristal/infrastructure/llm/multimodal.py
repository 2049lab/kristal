"""可选通用多模态理解与分析组件（docs/internals/llm.md §2.6）：
一处配置 `[multimodal]` 全局复用，支持 `[stages]` 按模态覆盖，未配自动回退空实现。

当前提供基于通用多模态大模型（MLLM）的基础实现：
- `SimpleMultimodalDescriber`：对话/文档内嵌单媒体块生成紧凑客观 `description`；
- `SimpleMultimodalAnalyzer`：独立 `media/{image,audio,video}` 解析为 `MediaClip[]`（图片输出文本；音频输出时间段+说话人轮次+转写 JSON；视频输出时间段+分镜内容 JSON；大文件与长音视频在具备 `ffmpeg` 时自动分窗降采样并发理解）。
后续新增抽帧图文视频理解器或专业声纹 ASR 只需实现 `MediaAnalyzer` 接口。
"""

from __future__ import annotations

import base64
import concurrent.futures
import contextvars
import json
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Mapping

from loguru import logger

from kristal.domain.ports import (MediaAnalyzeInput, MediaAnalyzer, MediaClip, MediaDescribeInput, MediaDescriber,
                                  NoopMediaAnalyzer, NoopMediaDescriber)

from .gemini import GEMINI_DEFAULT_AUTH_HEADER, GEMINI_DEFAULT_BASE_URL
from .openai_compat import AUTH_HEADERS, Endpoint, OpenAICompatClient, header_pairs
from .router import (_CLIENT_BY_PROVIDER, LlmConfigError, ModelEntry, PROVIDERS, StageEntry, _ENDPOINT_KEYS,
                     _MODEL_KEYS, _obj, _resolve_models, _resolve_stages)

MULTIMODAL_STAGES: dict[str, str] = {
    "image": "observation.describe.image",
    "audio": "observation.describe.audio",
    "video": "observation.describe.video",
}

_AUDIO_EXT_MAP = {
    "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav",
    "audio/mpeg": "mp3", "audio/mp3": "mp3",
    "audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/m4a": "m4a",
    "audio/aac": "aac", "audio/ogg": "ogg", "audio/flac": "flac", "audio/webm": "webm",
}
DEFAULT_MAX_MEDIA_MB = 50
AUDIO_DIRECT_MAX_BYTES = 15 * 1024 * 1024   # 【初值】超过 15 MiB 的音频优先走 ffmpeg 降采样分窗
VIDEO_DIRECT_MAX_BYTES = 20 * 1024 * 1024   # 【初值】超过 20 MiB 的视频优先走 ffmpeg 480p 分窗降采样
AUDIO_WINDOW_MS = 300_000                   # 【初值】长音频单窗 5 分钟
VIDEO_WINDOW_MS = 240_000                   # 【初值】长视频单窗 4 分钟
MAX_WINDOW_CONCURRENCY = 4                  # 【初值】单文件多时间窗最大并发数
FFMPEG_TIMEOUT_SECONDS = 90
_MULTIMODAL_KEYS = _MODEL_KEYS | {"max_media_mb"}
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def _audio_format(mime_type: str, name: str = "") -> str:
    low = (mime_type or "").lower().split(";")[0].strip()
    if low in _AUDIO_EXT_MAP:
        return _AUDIO_EXT_MAP[low]
    if name and "." in name:
        ext = Path(name).suffix.lstrip(".").lower()
        if ext in {"wav", "mp3", "m4a", "aac", "ogg", "flac", "webm", "mp4"}:
            return ext
    if low.startswith("audio/"):
        return low.split("/", 1)[1].removeprefix("x-")
    return "wav"


def _media_part(media_type: str, mime_type: str, name: str, uri: str) -> dict[str, Any]:
    if media_type == "audio":
        return {"type": "input_audio", "input_audio": {"data": uri, "format": _audio_format(mime_type, name)}}
    if media_type == "video":
        return {"type": "video_url", "video_url": {"url": uri}}
    return {"type": "image_url", "image_url": {"url": uri}}


def _prompt_for_describe(inp: MediaDescribeInput) -> str:
    ctx = inp.context.strip()
    name_hint = f"\n文件名：{inp.name.strip()}" if inp.name.strip() else ""
    if inp.media_type == "audio":
        base = (
            "请准确转写这段录音中的说话内容（若包含明显环境音可顺带简述）。"
            "要求：直接输出一段紧凑的纯文本，禁止写“这段录音是”“转写如下”等套话或前缀，不要使用 Markdown 标题或列表。"
        )
        return (
            f"{base}{name_hint}\n\n【相关上下文（仅辅助理解专有名词与语境，必须以录音实听内容为准）】\n{ctx}"
            if ctx else f"{base}{name_hint}"
        )
    if inp.media_type == "video":
        base = (
            "请客观、准确地写出这段视频的画面场景、人物动作、屏幕关键文字及语音内容。"
            "要求：直接用一段连贯紧凑的纯文本陈述事实，禁止写“这段视频展示了”等套话开头，不要分点换行或使用 Markdown 列表。"
        )
        return (
            f"{base}{name_hint}\n\n【相关上下文（仅辅助定位关注点，必须以视频真实画面与声音为准）】\n{ctx}"
            if ctx else f"{base}{name_hint}"
        )
    base = (
        "请直接写出画面主体、界面状态，并完整提取关键文字、报错原文或图表核心数值。"
        "要求：用一段紧凑连贯的纯文本直接陈述视觉内容，禁止写“这张图片展示了”“图中显示”等任何套话开头，"
        "不要分点换行或使用 Markdown 列表/加粗，看不清的内容不要猜测。"
    )
    if ctx:
        return (
            f"{base}{name_hint}\n\n"
            "【相关上下文（含前后对话，仅用于帮你定位需要重点提取的区域与指标；输出内容必须严格以图中真实可见信息为准，切勿照抄上下文中图上没有的内容）】\n"
            f"{ctx}"
        )
    return f"{base}{name_hint}"


def _prompt_for_analyze(media_type: str, *, name: str = "", context: str = "",
                        duration_ms: int | None = None) -> str:
    ctx = context.strip()
    name_hint = f"\n文件名：{name.strip()}" if name.strip() else ""
    dur_hint = f"\n已知本段媒体时长约 {duration_ms} 毫秒（{duration_ms / 1000:.1f} 秒）。" if duration_ms else ""
    ctx_block = (
        f"\n\n【相关背景（仅辅助理解专有名词与场景，输出内容必须严格以媒体真实信息为准）】\n{ctx}"
        if ctx else ""
    )
    if media_type == "audio":
        return (
            "请将这段音频按自然语义停顿、话题转换或说话人切换切分为适中的时间段并准确转写。\n"
            "要求：\n"
            "1. 每个时间段建议控制在 10～45 秒（10000～45000 毫秒）；若整段音频较短（如不足 15 秒）且为同一人连贯发言，直接输出 1 段即可，不要切得过碎。\n"
            "2. 用 `speaker` 标记区分不同说话人（如 \"spk_1\"、\"spk_2\"；若只有一人或无法区分可填 \"spk_1\" 或留空 \"\"），切勿猜测真实人名。\n"
            "3. `text` 仅写该时间段内真实的说话内容（若有显著环境音可简短括注），若整段完全静音无有效内容则 `segments` 返回空数组 `[]`。\n"
            "4. 严格只输出合法 JSON 对象，不要输出 Markdown 代码块或任何解释文字，格式固定为：\n"
            '{"segments": [{"time_ms": [0, 18500], "speaker": "spk_1", "text": "转写内容"}]}'
            f"{name_hint}{dur_hint}{ctx_block}"
        )
    return (
        "请将这段视频按画面场景切换、界面/页面翻页、关键操作步骤或话题转折切分为适中的时间段分镜。\n"
        "要求：\n"
        "1. 每个分镜建议控制在 10～60 秒（10000～60000 毫秒）；若整段视频较短（如不足 20 秒）且场景单一，直接输出 1 个分镜即可。\n"
        "2. `text` 用一段紧凑客观的纯文本直接写出该时间段的画面场景、关键操作、屏幕可见文字/报错/核心指标及语音台词，禁止写“本段视频展示了”等套话。\n"
        "3. 若画面完全损坏或无任何可识别内容则 `segments` 返回空数组 `[]`。\n"
        "4. 严格只输出合法 JSON 对象，不要输出 Markdown 代码块或任何解释文字，格式固定为：\n"
        '{"segments": [{"time_ms": [0, 22000], "text": "分镜画面与语音内容"}]}'
        f"{name_hint}{dur_hint}{ctx_block}"
    )


def _parse_clock_to_ms(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return max(0, int(round(val)))
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if ":" in s:
            parts = s.split(":")
            try:
                if len(parts) == 2:
                    return max(0, int(round((int(parts[0]) * 60 + float(parts[1])) * 1000)))
                if len(parts) == 3:
                    return max(0, int(round((int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])) * 1000)))
            except ValueError:
                return None
        try:
            return max(0, int(round(float(s))))
        except ValueError:
            return None
    return None


def parse_timed_media_response(raw_text: str, *, duration_ms: int | None = None,
                               offset_ms: int = 0) -> list[tuple[tuple[int, int] | None, str, str]]:
    """解析模型返回的分段音视频 JSON，输出 `[(time_ms | None, text, speaker_tag), ...]`。
    内置容错：剥离代码块包裹、兼容 MM:SS 时间格式、自动单调规整与越界裁剪；短片段若直接返回纯文本则兜底为单段。"""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return []
    fenced = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()

    parsed_obj: Any = None
    for candidate in (fenced,):
        start_brace = candidate.find("{")
        start_bracket = candidate.find("[")
        starts = [idx for idx in (start_brace, start_bracket) if idx >= 0]
        if not starts:
            break
        pos = min(starts)
        end_pos = candidate.rfind("}" if candidate[pos] == "{" else "]")
        snippet = candidate[pos:end_pos + 1] if end_pos > pos else candidate[pos:]
        try:
            parsed_obj = json.loads(snippet)
            break
        except ValueError:
            parsed_obj = None

    raw_items: list[Any] | None = None
    if isinstance(parsed_obj, Mapping) and isinstance(parsed_obj.get("segments"), list):
        raw_items = parsed_obj["segments"]
    elif isinstance(parsed_obj, list):
        raw_items = parsed_obj

    if raw_items is not None:
        out: list[tuple[tuple[int, int] | None, str, str]] = []
        last_end = 0
        for elem in raw_items:
            if not isinstance(elem, Mapping):
                continue
            txt = " ".join(ln.strip() for ln in str(elem.get("text") or elem.get("description") or "").splitlines() if ln.strip())
            if not txt:
                continue
            spk = str(elem.get("speaker") or "").strip()
            tms = elem.get("time_ms")
            s_ms: int | None = None
            e_ms: int | None = None
            if isinstance(tms, (list, tuple)) and len(tms) == 2:
                s_ms, e_ms = _parse_clock_to_ms(tms[0]), _parse_clock_to_ms(tms[1])
            else:
                s_ms = _parse_clock_to_ms(elem.get("start_ms"))
                e_ms = _parse_clock_to_ms(elem.get("end_ms"))
            if s_ms is not None and e_ms is not None:
                if e_ms < s_ms:
                    s_ms, e_ms = e_ms, s_ms
                if duration_ms is not None and duration_ms > 0:
                    s_ms = min(s_ms, duration_ms)
                    e_ms = min(max(s_ms, e_ms), duration_ms)
                last_end = max(last_end, e_ms)
                out.append(((s_ms + offset_ms, e_ms + offset_ms), txt, spk))
            else:
                span = (last_end + offset_ms, (duration_ms or last_end) + offset_ms) if duration_ms else (
                    (offset_ms, offset_ms) if offset_ms > 0 else None
                )
                out.append((span, txt, spk))
        return out

    # 若模型对极短音视频直接输出了纯文本而非 JSON（排除空括号残片），兜底包成单段
    plain = " ".join(ln.strip() for ln in fenced.splitlines() if ln.strip())
    if not plain or plain in ("{}", "[]", "null"):
        return []
    if duration_ms is not None and duration_ms >= 0:
        return [((offset_ms, offset_ms + duration_ms), plain, "")]
    if offset_ms > 0:
        return [((offset_ms, offset_ms), plain, "")]
    return [(None, plain, "")]


def _has_ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def _probe_duration_ms(src_path: str, ffmpeg_bin: str) -> int | None:
    """用 ffprobe（优先）或 ffmpeg -i 探测音视频总毫秒时长，0 字节读入 Python 堆内存。"""
    ffprobe_bin = shutil.which("ffprobe")
    if ffprobe_bin:
        try:
            r = subprocess.run(
                [ffprobe_bin, "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", src_path],
                capture_output=True, text=True, timeout=15,
            )
            if r.returncode == 0 and r.stdout.strip():
                val = float(r.stdout.strip())
                if val > 0:
                    return int(round(val * 1000))
        except Exception:  # noqa: BLE001
            pass
    try:
        r = subprocess.run([ffmpeg_bin, "-nostdin", "-i", src_path], capture_output=True, text=True, timeout=15)
        m = _DURATION_RE.search(r.stderr or "")
        if m:
            hrs, mins, secs = int(m.group(1)), int(m.group(2)), float(m.group(3))
            return int(round((hrs * 3600 + mins * 60 + secs) * 1000))
    except Exception:  # noqa: BLE001
        pass
    return None


_FFMPEG_PROCESS_SEMAPHORE = threading.BoundedSemaphore(4)


def _transcode_window(ffmpeg_bin: str, src_path: str, media_type: str, start_ms: int,
                      dur_ms: int | None) -> tuple[bytes, str] | None:
    """截取指定时间窗并降采样为轻量分析片（进程级有界信号量限制并发 ffmpeg 数，防止嵌套线程池打爆 CPU/内存）。"""
    with _FFMPEG_PROCESS_SEMAPHORE:
        with tempfile.TemporaryDirectory(prefix="kristal-mm-") as tmp:
            pre: list[str] = []
            post: list[str] = []
            if start_ms > 0:
                pre += ["-ss", f"{start_ms / 1000:.3f}"]
            if dur_ms is not None and dur_ms > 0:
                post += ["-t", f"{max(0.2, dur_ms / 1000):.3f}"]
            if media_type == "audio":
                out_file, out_mime = str(Path(tmp) / "win.mp3"), "audio/mpeg"
                post += ["-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", "-f", "mp3"]
            else:
                out_file, out_mime = str(Path(tmp) / "win.mp4"), "video/mp4"
                post += [
                    "-vf", "scale='min(854,iw)':-2,fps=2",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
                    "-c:a", "aac", "-ac", "1", "-ar", "16000", "-b:a", "48k",
                    "-movflags", "+faststart",
                ]
            cmd = [ffmpeg_bin, "-nostdin", "-loglevel", "error", "-y", *pre, "-i", src_path, *post, out_file]
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=FFMPEG_TIMEOUT_SECONDS)
                if r.returncode != 0 or not Path(out_file).is_file():
                    logger.warning("ffmpeg 分窗降采样失败 media={} start_ms={} code={} err={}",
                                   media_type, start_ms, r.returncode, (r.stderr or b"")[-200:])
                    return None
                raw = Path(out_file).read_bytes()
                return (raw, out_mime) if raw else None
            except Exception as exc:  # noqa: BLE001
                logger.warning("ffmpeg 分窗降采样异常 media={} start_ms={} err={}", media_type, start_ms, exc)
                return None


def _base_media_block(inp: MediaAnalyzeInput, *, description: str,
                      time_ms: tuple[int, int] | None = None) -> dict[str, Any]:
    b: dict[str, Any] = {"type": inp.media_type, "ref": dict(inp.ref)}
    if inp.mime_type:
        b["mime_type"] = inp.mime_type
    if inp.name:
        b["name"] = inp.name
    if inp.media_type in ("image", "video"):
        if inp.width is not None:
            b["width"] = inp.width
        if inp.height is not None:
            b["height"] = inp.height
    if inp.media_type in ("audio", "video") and inp.duration_ms is not None:
        b["duration_ms"] = inp.duration_ms
    if time_ms is not None:
        b["time_ms"] = [int(time_ms[0]), int(time_ms[1])]
    b["description"] = description
    return b


class MockMediaDescriber(MediaDescriber):
    """单测与离线调测用确定性内嵌块多模态描述实现。"""

    def describe(self, inp: MediaDescribeInput, *, trace: str = "-") -> str | None:
        if inp.data is None and not inp.url:
            return None
        tag = {"image": "模拟看图", "audio": "模拟转写", "video": "模拟看视频"}.get(inp.media_type, "模拟媒体")
        label = inp.name or inp.mime_type
        ctx = inp.context.strip().splitlines()[0][:30] if inp.context.strip() else ""
        return f"{tag}（{label}）" + (f"：{ctx}" if ctx else "")


class MockMediaAnalyzer(MediaAnalyzer):
    """单测与离线调测用确定性视觉/视频分析器实现（独立音频由 asr.MockAsrAnalyzer 负责）。"""

    def enabled_for(self, media_type: str) -> bool:
        return media_type in ("image", "video")

    def analyze(self, inp: MediaAnalyzeInput, *, trace: str = "-") -> list[MediaClip]:
        if inp.media_type not in ("image", "video") or (inp.data is None and not inp.local_path and not inp.url):
            return []
        label = inp.name or inp.mime_type
        ctx = inp.context.strip().splitlines()[0][:30] if inp.context.strip() else ""
        suffix = f"（{ctx}）" if ctx else ""
        if inp.media_type == "image":
            desc = f"模拟图像理解：{label}{suffix}"
            return [MediaClip(blocks=(_base_media_block(inp, description=desc),))]
        dur = inp.duration_ms if inp.duration_ms and inp.duration_ms > 0 else 20_000
        if dur >= 30_000:
            mid = dur // 2
            return [
                MediaClip(
                    blocks=(_base_media_block(inp, description=f"模拟视频分镜一：{label}{suffix}", time_ms=(0, mid)),),
                    time_ms=(0, mid),
                ),
                MediaClip(
                    blocks=(_base_media_block(inp, description=f"模拟视频分镜二：{label}", time_ms=(mid, dur)),),
                    time_ms=(mid, dur),
                ),
            ]
        return [MediaClip(
            blocks=(_base_media_block(inp, description=f"模拟视频分镜：{label}{suffix}", time_ms=(0, dur)),),
            time_ms=(0, dur),
        )]


class CompositeMediaAnalyzer(MediaAnalyzer):
    """组合媒体分析路由器：图像与视频交由 visual（[multimodal]），音频交由 audio（[asr]），职责解耦、不互相静默降级。"""

    def __init__(self, *, visual: MediaAnalyzer, audio: MediaAnalyzer):
        self.visual = visual
        self.audio = audio
        self.max_media_bytes = getattr(visual, "max_media_bytes", DEFAULT_MAX_MEDIA_MB * 1024 * 1024)

    def enabled_for(self, media_type: str) -> bool:
        if media_type == "audio":
            return self.audio.enabled_for("audio")
        return self.visual.enabled_for(media_type)

    def analyze(self, inp: MediaAnalyzeInput, *, trace: str = "-") -> list[MediaClip]:
        if inp.media_type == "audio":
            return self.audio.analyze(inp, trace=trace)
        return self.visual.analyze(inp, trace=trace)


class SimpleMultimodalDescriber(MediaDescriber):
    """基于通用 OpenAI 兼容多模态 `/chat/completions`（支持非流式与 `stream: true` SSE）的内嵌媒体描述实现。"""

    def __init__(self, targets: dict[str, tuple[ModelEntry, StageEntry | None]],
                 clients: dict[str, OpenAICompatClient], *, max_media_bytes: int = DEFAULT_MAX_MEDIA_MB * 1024 * 1024):
        self.targets = targets
        self.clients = clients
        self.max_media_bytes = max_media_bytes
        self.mock = MockMediaDescriber()

    def _build_chat_body(self, media_type: str, mime_type: str, name: str, *,
                         data: bytes | None, url: str | None, prompt: str,
                         min_max_tokens: int = 1024) -> tuple[str, StageEntry | None, dict[str, Any]] | None:
        pair = self.targets.get(media_type)
        if pair is None:
            return None
        m, st = pair
        if data is not None:
            mime = (mime_type or "application/octet-stream").split(";")[0].strip()
            uri = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
        elif url and url.startswith(("http://", "https://", "data:")):
            uri = url
        else:
            return None
        stream = next((x for x in ((st.stream if st else None), m.stream) if x is not None), False)
        temp = next((x for x in ((st.temperature if st else None), m.temperature) if x is not None), None)
        cfg_tok = (st.max_tokens if st and st.max_tokens else None) or m.max_tokens
        max_tokens = max(cfg_tok, min_max_tokens) if cfg_tok else min_max_tokens
        extra = {**m.extra_body, **(st.extra_body if st else {})}
        body: dict[str, Any] = {
            "model": m.model,
            "stream": bool(stream),
            "max_tokens": max_tokens,
            **({"temperature": temp} if temp is not None else {}),
            **extra,
            "messages": [{
                "role": "user",
                "content": [_media_part(media_type, mime_type, name, uri), {"type": "text", "text": prompt}],
            }],
        }
        return m.name, st, body

    def request_body(self, inp: MediaDescribeInput) -> tuple[str, StageEntry | None, dict[str, Any]] | None:
        return self._build_chat_body(
            inp.media_type, inp.mime_type, inp.name,
            data=inp.data, url=inp.url, prompt=_prompt_for_describe(inp),
        )

    def _complete_prompt(self, media_type: str, mime_type: str, name: str, *,
                         data: bytes | None, url: str | None, prompt: str, trace: str,
                         min_max_tokens: int = 1024) -> str | None:
        built = self._build_chat_body(
            media_type, mime_type, name, data=data, url=url, prompt=prompt, min_max_tokens=min_max_tokens,
        )
        if built is None:
            return None
        entry_name, st, body = built
        stage_name = MULTIMODAL_STAGES.get(media_type, f"observation.describe.{media_type}")
        return self.clients[entry_name].complete(
            body, task=stage_name, stage=stage_name, entry=entry_name, trace=trace,
            timeout=st.timeout_seconds if st else None,
            max_retries=st.max_retries if st else None,
        )

    def describe(self, inp: MediaDescribeInput, *, trace: str = "-") -> str | None:
        pair = self.targets.get(inp.media_type)
        if pair is None:
            return None
        m, _ = pair
        if m.provider == "mock":
            return self.mock.describe(inp, trace=trace)
        text = self._complete_prompt(
            inp.media_type, inp.mime_type, inp.name,
            data=inp.data, url=inp.url, prompt=_prompt_for_describe(inp), trace=trace,
        )
        cleaned = " ".join(ln.strip() for ln in (text or "").splitlines() if ln.strip())
        return cleaned or None


# 向后兼容别名
LlmMediaDescriber = SimpleMultimodalDescriber


class SimpleMultimodalAnalyzer(MediaAnalyzer):
    """基于通用 MLLM 的独立视觉与视频理解实现类（单一职责：仅负责 `image` 与 `video`；`audio` 由 `[asr]` 负责）：
    - 图片：输出客观详实视觉/OCR 文本；
    - 视频：输出 `[start_ms, end_ms]` + 分镜内容；
    - 大视频：具备 `ffmpeg` 时自动按时间窗流式降采样并有界并发调用模型，原高清母文件零损保留。"""

    def __init__(self, describer: SimpleMultimodalDescriber):
        self.describer = describer
        self.max_media_bytes = describer.max_media_bytes
        self.mock = MockMediaAnalyzer()

    def enabled_for(self, media_type: str) -> bool:
        return media_type in ("image", "video") and media_type in self.describer.targets

    def analyze(self, inp: MediaAnalyzeInput, *, trace: str = "-") -> list[MediaClip]:
        if inp.media_type not in ("image", "video"):
            return []
        pair = self.describer.targets.get(inp.media_type)
        if pair is None:
            return []
        m, _ = pair
        if m.provider == "mock":
            if inp.size_bytes is not None and inp.size_bytes > self.max_media_bytes:
                logger.warning("媒体体积 {} 超过单次理解软上限 {}，跳过理解并退化占位", inp.size_bytes, self.max_media_bytes)
                return []
            return self.mock.analyze(inp, trace=trace)
        try:
            if inp.media_type == "image":
                return self._analyze_image(inp, trace=trace)
            if inp.media_type == "video":
                return self._analyze_timed(inp, trace=trace)
        except Exception as exc:  # noqa: BLE001
            logger.warning("独立视觉/视频多模态理解失败 media_type={} name={} err={}", inp.media_type, inp.name, exc)
        return []

    def _analyze_image(self, inp: MediaAnalyzeInput, *, trace: str) -> list[MediaClip]:
        raw = inp.data
        if raw is None and inp.local_path:
            p = Path(inp.local_path)
            if not p.is_file() or p.stat().st_size > self.max_media_bytes:
                logger.warning("独立图片超过理解上限或文件不存在 path={} max_bytes={}", inp.local_path, self.max_media_bytes)
                return []
            raw = p.read_bytes()
        desc = self.describer.describe(
            MediaDescribeInput(
                media_type="image", mime_type=inp.mime_type, data=raw,
                url=inp.url if raw is None else None, context=inp.context, name=inp.name,
            ),
            trace=trace,
        )
        if not desc:
            return []
        return [MediaClip(blocks=(_base_media_block(inp, description=desc),))]

    def _analyze_timed(self, inp: MediaAnalyzeInput, *, trace: str) -> list[MediaClip]:
        is_audio = inp.media_type == "audio"
        direct_cap = min(AUDIO_DIRECT_MAX_BYTES if is_audio else VIDEO_DIRECT_MAX_BYTES, self.max_media_bytes)
        win_ms = AUDIO_WINDOW_MS if is_audio else VIDEO_WINDOW_MS
        size = inp.size_bytes if inp.size_bytes is not None else (
            len(inp.data) if inp.data is not None else (
                Path(inp.local_path).stat().st_size if inp.local_path and Path(inp.local_path).is_file() else 0
            )
        )
        ffmpeg_bin = _has_ffmpeg()
        needs_windowing = (
            (size > direct_cap)
            or (inp.duration_ms is not None and inp.duration_ms > win_ms)
        )

        # 1. 若超出单次直传建议上限或超长，且有 ffmpeg，优先按时间窗流式降采样并发理解
        if needs_windowing and ffmpeg_bin:
            clips = self._analyze_via_ffmpeg_windows(inp, ffmpeg_bin, win_ms, trace=trace)
            if clips:
                return clips
            if size > self.max_media_bytes:
                return []

        # 2. 常规体积：直接送入 MLLM（若直传因容器编码兼容报错且本机有 ffmpeg，自动做一次转码重试）
        raw = inp.data
        if raw is None and inp.local_path and size <= self.max_media_bytes:
            raw = Path(inp.local_path).read_bytes()
        if raw is None and not inp.url:
            logger.warning("独立媒体超出内存软上限且无可用 ffmpeg 或外网 URL media={} size={}", inp.media_type, size)
            return []

        prompt = _prompt_for_analyze(
            inp.media_type, name=inp.name, context=inp.context, duration_ms=inp.duration_ms
        )
        try:
            resp = self.describer._complete_prompt(
                inp.media_type, inp.mime_type, inp.name,
                data=raw, url=inp.url if raw is None else None, prompt=prompt, trace=trace, min_max_tokens=2048,
            )
            parsed = parse_timed_media_response(resp or "", duration_ms=inp.duration_ms, offset_ms=0)
            if parsed:
                return self._clips_from_parsed(inp, parsed)
        except Exception as exc:  # noqa: BLE001
            logger.warning("直传多模态理解失败，尝试 ffmpeg 归一化回退 media={} name={} err={}",
                           inp.media_type, inp.name, exc)
            if ffmpeg_bin:
                return self._analyze_via_ffmpeg_windows(inp, ffmpeg_bin, win_ms, trace=trace)
        return []

    def _analyze_via_ffmpeg_windows(self, inp: MediaAnalyzeInput, ffmpeg_bin: str, win_ms: int, *,
                                    trace: str) -> list[MediaClip]:
        with tempfile.TemporaryDirectory(prefix="kristal-src-") as tmp_dir:
            src_arg: str | None = inp.local_path
            if not src_arg and inp.data is not None:
                tmp_in = Path(tmp_dir) / ("in_" + (Path(inp.name).name if inp.name else "media.bin"))
                tmp_in.write_bytes(inp.data)
                src_arg = str(tmp_in)
            elif not src_arg and inp.url:
                src_arg = inp.url
            if not src_arg:
                return []

            total_ms = inp.duration_ms or _probe_duration_ms(src_arg, ffmpeg_bin)
            windows: list[tuple[int, int | None]] = []
            if total_ms and total_ms > win_ms:
                pos = 0
                while pos < total_ms:
                    cur_dur = min(win_ms, total_ms - pos)
                    if cur_dur >= 500:
                        windows.append((pos, cur_dur))
                    pos += win_ms
            else:
                windows.append((0, total_ms))

            def _run_win(w_idx_pair: tuple[int, tuple[int, int | None]]) -> list[tuple[tuple[int, int] | None, str, str]]:
                w_idx, (w_start, w_dur) = w_idx_pair
                transcoded = _transcode_window(ffmpeg_bin, src_arg, inp.media_type, w_start, w_dur)
                if transcoded is None:
                    return []
                w_bytes, w_mime = transcoded
                win_name = f"{inp.name or inp.media_type}#part{w_idx + 1}"
                prompt = _prompt_for_analyze(
                    inp.media_type, name=win_name, context=inp.context, duration_ms=w_dur,
                )
                resp = self.describer._complete_prompt(
                    inp.media_type, w_mime, win_name,
                    data=w_bytes, url=None, prompt=prompt, trace=trace, min_max_tokens=2048,
                )
                rows = parse_timed_media_response(resp or "", duration_ms=w_dur, offset_ms=w_start)
                # 跨窗口说话人标签加窗口前缀防止把不同窗口偶发同名的 spk_1 错当同一轮合并
                return [
                    (span, txt, (f"w{w_idx}_{spk}" if spk and len(windows) > 1 else spk))
                    for span, txt, spk in rows
                ]

            indexed = list(enumerate(windows))
            if len(indexed) == 1:
                per_win = [_run_win(indexed[0])]
            else:
                workers = min(MAX_WINDOW_CONCURRENCY, len(indexed))
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                    futs = [pool.submit(contextvars.copy_context().run, _run_win, item) for item in indexed]
                    per_win = [f.result() for f in futs]

            flat = [row for rows in per_win for row in rows]
            return self._clips_from_parsed(inp, flat, resolved_duration_ms=total_ms)

    @staticmethod
    def _clips_from_parsed(inp: MediaAnalyzeInput,
                           parsed: list[tuple[tuple[int, int] | None, str, str]], *,
                           resolved_duration_ms: int | None = None) -> list[MediaClip]:
        eff_inp = inp if (inp.duration_ms is not None or resolved_duration_ms is None) else MediaAnalyzeInput(
            media_type=inp.media_type, mime_type=inp.mime_type, ref=inp.ref, data=inp.data,
            local_path=inp.local_path, url=inp.url, size_bytes=inp.size_bytes,
            duration_ms=resolved_duration_ms, width=inp.width, height=inp.height,
            name=inp.name, context=inp.context, put_derived_blob=inp.put_derived_blob,
        )
        clips: list[MediaClip] = []
        for span, txt, spk in parsed:
            block = _base_media_block(eff_inp, description=txt, time_ms=span)
            clips.append(MediaClip(
                blocks=(block,),
                time_ms=span,
                speaker_tag=spk or None,
            ))
        return clips


def _resolve_multimodal_entry(cfg: Mapping[str, Any], models: dict[str, ModelEntry]) -> tuple[ModelEntry, int]:
    cfg_dict = _obj(dict(cfg), "multimodal")
    unknown = set(cfg_dict) - _MULTIMODAL_KEYS
    if unknown:
        raise LlmConfigError(f"multimodal 有不认识的字段：{sorted(unknown)}，可用 {sorted(_MULTIMODAL_KEYS)}")
    max_mb = cfg_dict.get("max_media_mb", DEFAULT_MAX_MEDIA_MB)
    if not isinstance(max_mb, (int, float)) or isinstance(max_mb, bool) or max_mb <= 0:
        raise LlmConfigError("multimodal.max_media_mb 必须是大于 0 的数字")
    base_entry = models.get(cfg_dict["base"]) if cfg_dict.get("base") else None
    if cfg_dict.get("base") and base_entry is None:
        raise LlmConfigError(f"multimodal.base 引用了不存在的模型：{cfg_dict['base']!r}")
    provider = cfg_dict.get("provider", base_entry.provider if base_entry else "openai")
    if provider not in PROVIDERS:
        raise LlmConfigError(f"multimodal.provider 只能是 {PROVIDERS}：{provider!r}")
    ep = dict(base_entry.endpoint) if base_entry else {}
    for k in _ENDPOINT_KEYS:
        if k in cfg_dict:
            if k == "extra_headers":
                try:
                    ep[k] = header_pairs(cfg_dict[k], "multimodal")
                except ValueError as e:
                    raise LlmConfigError(str(e)) from None
            else:
                ep[k] = cfg_dict[k]
    model_name = cfg_dict.get("model") or (base_entry.model if base_entry else "")
    if provider == "openai" and not (ep.get("base_url") and ep.get("api_key_env") and model_name):
        raise LlmConfigError("multimodal 需要 base_url、api_key_env、model（或经 base 继承）")
    if provider == "gemini":
        if not (ep.get("api_key_env") and model_name):
            raise LlmConfigError("multimodal 需要 api_key_env、model（base_url 可省，默认官方 Gemini v1beta）")
        if not ep.get("base_url"):
            ep["base_url"] = GEMINI_DEFAULT_BASE_URL
        ep.setdefault("auth_header", GEMINI_DEFAULT_AUTH_HEADER)
    if "auth_header" in ep and ep["auth_header"] not in AUTH_HEADERS:
        raise LlmConfigError(f"multimodal.auth_header 只能是 {AUTH_HEADERS}：{ep['auth_header']}")
    extra_body = {**(base_entry.extra_body if base_entry else {}),
                  **_obj(cfg_dict.get("extra_body", {}), "multimodal.extra_body")}
    stream = bool(cfg_dict["stream"]) if cfg_dict.get("stream") is not None else (
        base_entry.stream if base_entry else None
    )
    temp = cfg_dict["temperature"] if "temperature" in cfg_dict else (base_entry.temperature if base_entry else None)
    max_tok = cfg_dict["max_tokens"] if "max_tokens" in cfg_dict else (base_entry.max_tokens if base_entry else None)
    entry = ModelEntry("multimodal", provider, model_name or "multimodal", ep, temp, max_tok, extra_body, stream)
    return entry, int(max_mb * 1024 * 1024)


def build_multimodal_suite(raw: Mapping[str, Any], secret: Callable[[str], str | None], *,
                           client_factory: Callable[[Endpoint], Any] | None = None) -> tuple[MediaDescriber, MediaAnalyzer]:
    """按配置同时组装内嵌块 `MediaDescriber` 与独立媒体 `MediaAnalyzer`（共享同一组底层 HTTP 客户端与限流信号量）。"""
    mm_raw = raw.get("multimodal")
    stages_raw = _obj(raw.get("stages", {}), "stages") if raw.get("stages") else {}
    has_stage = any(st in stages_raw for st in MULTIMODAL_STAGES.values())
    if mm_raw is None and not has_stage:
        return NoopMediaDescriber(), NoopMediaAnalyzer()

    models = _resolve_models(_obj(raw.get("models", {}), "models")) if (raw.get("models") or has_stage) else {}
    stages = _resolve_stages({k: v for k, v in stages_raw.items() if k in MULTIMODAL_STAGES.values()}, models)
    default_mm, max_bytes = (
        _resolve_multimodal_entry(_obj(mm_raw, "multimodal"), models)
        if mm_raw is not None else (None, DEFAULT_MAX_MEDIA_MB * 1024 * 1024)
    )

    targets: dict[str, tuple[ModelEntry, StageEntry | None]] = {}
    for media_type, stage_name in MULTIMODAL_STAGES.items():
        if stage_name in stages:
            st = stages[stage_name]
            targets[media_type] = (models[st.model], st)
        elif default_mm is not None:
            targets[media_type] = (default_mm, None)

    if not targets:
        return NoopMediaDescriber(), NoopMediaAnalyzer()

    clients: dict[str, Any] = {}
    shared: dict[tuple, Any] = {}
    for m, _ in targets.values():
        if m.provider == "mock" or m.name in clients:
            continue
        env = m.endpoint["api_key_env"]
        key = secret(env)
        if not key:
            raise LlmConfigError(f"多模态模型 {m.name} 的密钥环境变量 {env} 为空")
        ep = Endpoint(**{k: v for k, v in m.endpoint.items() if k != "api_key_env"}, api_key=key)
        factory = client_factory or _CLIENT_BY_PROVIDER[m.provider]
        ident = (m.provider, ep, m.model)
        clients[m.name] = shared.get(ident) or shared.setdefault(ident, factory(ep))
    describer = SimpleMultimodalDescriber(targets, clients, max_media_bytes=max_bytes)
    return describer, SimpleMultimodalAnalyzer(describer)


def build_media_describer(raw: Mapping[str, Any], secret: Callable[[str], str | None], *,
                          client_factory: Callable[[Endpoint], Any] | None = None) -> MediaDescriber:
    describer, _ = build_multimodal_suite(raw, secret, client_factory=client_factory)
    return describer


def build_media_analyzer(raw: Mapping[str, Any], secret: Callable[[str], str | None], *,
                         client_factory: Callable[[Endpoint], Any] | None = None) -> MediaAnalyzer:
    _, analyzer = build_multimodal_suite(raw, secret, client_factory=client_factory)
    return analyzer
