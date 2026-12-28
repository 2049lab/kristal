"""专用语音转写与声纹级说话人分离模块（docs/internals/llm.md §2.7）：配置段 `[asr]`。

单一职责：专门承接独立 `media/audio` 裸音频的语音识别与说话人分离（`spk1`, `spk2`, ...），不与视觉 MLLM 混用、不静默降级。
当前内置实现：
- `DashScopeAsrAnalyzer`（`protocol = "dashscope_asr"`，如 `qwen-audio-3.1-asr-flash`）：
  1. 本机具备 `ffmpeg` 时自动将任意容器音频流式规整为 `16kHz` 单声道 `wav`（超 4.5 分钟自动分窗有界并发调用）；
  2. 默认开启 `speaker_diarization_enabled = true`，解析词级毫秒时间戳与 `speaker_id`，聚合成自然语句与 `spk1`/`spk2` 代号；
- `MockAsrAnalyzer`（`provider = "mock"`）：离线单测确定性说话人分离实现。
新增其他语音分离服务（如 FunASR / Deepgram / WhisperX）只需新增 `MediaAnalyzer` 子类并注册到 `ASR_PROTOCOLS`。
"""

from __future__ import annotations

import base64
import concurrent.futures
import contextvars
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

import httpx
from loguru import logger

from kristal.domain.ports import (GenerationError, MediaAnalyzeInput, MediaAnalyzer, MediaClip, NoopMediaAnalyzer,
                                  RateLimited)
from kristal.infrastructure.telemetry import langfuse
from kristal.infrastructure.telemetry.logs import step

from .openai_compat import Endpoint, Rejected, auth_headers, header_pairs
from .router import ModelEntry, _ENDPOINT_KEYS, _obj, _resolve_models

ASR_PROTOCOLS = ("dashscope_asr",)
ASR_PROVIDERS = ("dashscope", "openai", "mock")
ASR_WINDOW_MS = 270_000               # 【初值】单窗 4.5 分钟（严守同步 ASR 5 分钟上限）
ASR_MAX_WINDOW_CONCURRENCY = 4        # 【初值】单条长音频多窗口最大并发数
ASR_PAUSE_SPLIT_MS = 2_000            # 【初值】同说话人词间停顿 >= 2s 切新句
ASR_SOFT_UTTERANCE_MS = 25_000        # 【初值】同说话人单句满 25s 遇句末标点软切
ASR_HARD_UTTERANCE_MS = 45_000        # 【初值】同说话人单句满 45s 强制切句
FFMPEG_ASR_TIMEOUT_SECONDS = 90
_SENTENCE_END_PUNCT = frozenset({"。", "！", "？", ".", "!", "?", "；", ";"})
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_ASR_KEYS = {
    "base", "provider", "protocol", "base_url", "api_key_env", "auth_header", "extra_headers",
    "model", "speaker_diarization", "language_hints", "extra_parameters",
    "timeout_seconds", "max_retries", "concurrency",
}


class AsrConfigError(ValueError):
    """语音转写与说话人分离 `[asr]` 配置缺失或不合法：启动即失败。"""


def resolve_dashscope_asr_url(base_url: str) -> str:
    u = base_url.strip().rstrip("/")
    if u.endswith("/generation"):
        return u
    return f"{u}/services/aigc/multimodal-generation/generation"


def _join_word_token(buf: str, piece: str) -> str:
    if not buf:
        return piece.lstrip()
    if not piece:
        return buf
    if not piece[0].isspace() and buf[-1].isascii() and (buf[-1].isalnum() or buf[-1] in ",;:.!?") \
            and piece[0].isascii() and piece[0].isalnum():
        return f"{buf} {piece}"
    return f"{buf}{piece}"


def _audio_block(inp: MediaAnalyzeInput, *, description: str,
                 time_ms: tuple[int, int] | None) -> dict[str, Any]:
    b: dict[str, Any] = {"type": "audio", "ref": dict(inp.ref)}
    if inp.mime_type:
        b["mime_type"] = inp.mime_type
    if inp.name:
        b["name"] = inp.name
    if inp.duration_ms is not None:
        b["duration_ms"] = inp.duration_ms
    if time_ms is not None:
        b["time_ms"] = [int(time_ms[0]), int(time_ms[1])]
    b["description"] = description
    return b


def parse_dashscope_asr_response(data: Mapping[str, Any], *, offset_ms: int = 0,
                                 duration_ms: int | None = None,
                                 speaker_diarization: bool = True) -> list[tuple[tuple[int, int] | None, str, str]]:
    """解析百炼 DashScope `multimodal-generation` ASR 响应，输出 `[((start_ms, end_ms), text, spk_code), ...]`。
    按首次出现顺序将底层整数/字符串 `speaker_id` 归一化为 `spk1`, `spk2`, ...。"""
    out_l1 = data.get("output") if isinstance(data.get("output"), Mapping) else data
    inner = out_l1.get("output") if isinstance(out_l1.get("output"), Mapping) else out_l1

    raw_sents: list[Mapping[str, Any]] = []
    if isinstance(inner.get("sentences"), list):
        raw_sents = [s for s in inner["sentences"] if isinstance(s, Mapping)]
    elif isinstance(inner.get("sentence"), list):
        raw_sents = [s for s in inner["sentence"] if isinstance(s, Mapping)]
    elif isinstance(inner.get("sentence"), Mapping):
        raw_sents = [inner["sentence"]]

    spk_map: dict[str, str] = {}

    def map_spk(raw_spk: Any) -> str:
        if raw_spk is None or (isinstance(raw_spk, str) and not raw_spk.strip()):
            return "spk1" if speaker_diarization else "unknown"
        key = str(raw_spk).strip()
        if key not in spk_map:
            spk_map[key] = f"spk{len(spk_map) + 1}"
        return spk_map[key]

    all_words: list[tuple[int, int, str, str, Any]] = []
    for sent in raw_sents:
        sent_spk = sent.get("speaker_id")
        for w in sent.get("words") or []:
            if not isinstance(w, Mapping):
                continue
            w_txt = str(w.get("text") or "")
            w_punct = str(w.get("punctuation") or "")
            if not w_txt.strip() and not w_punct.strip():
                continue
            b_ms = max(0, int(w.get("begin_time") or 0))
            e_ms = max(b_ms, int(w.get("end_time") if w.get("end_time") is not None else b_ms))
            w_spk = w.get("speaker_id") if w.get("speaker_id") is not None else sent_spk
            all_words.append((b_ms, e_ms, w_txt, w_punct, w_spk))

    if all_words:
        results: list[tuple[tuple[int, int] | None, str, str]] = []
        cur_start, cur_end = all_words[0][0], all_words[0][1]
        cur_spk = map_spk(all_words[0][4])
        cur_text = ""
        prev_punct = ""

        def flush_cur() -> None:
            txt = cur_text.strip()
            if not txt:
                return
            s_val, e_val = cur_start, max(cur_start, cur_end)
            if duration_ms is not None and duration_ms > 0:
                s_val = min(s_val, duration_ms)
                e_val = min(max(s_val, e_val), duration_ms)
            results.append(((s_val + offset_ms, e_val + offset_ms), txt, cur_spk))

        for idx, (b_ms, e_ms, w_txt, w_punct, raw_spk) in enumerate(all_words):
            spk = map_spk(raw_spk)
            if idx > 0:
                gap = b_ms - cur_end
                dur = e_ms - cur_start
                spk_changed = spk != cur_spk
                pause_cut = gap >= ASR_PAUSE_SPLIT_MS
                soft_cut = dur >= ASR_SOFT_UTTERANCE_MS and any(ch in _SENTENCE_END_PUNCT for ch in prev_punct)
                hard_cut = dur >= ASR_HARD_UTTERANCE_MS
                if spk_changed or pause_cut or soft_cut or hard_cut:
                    flush_cur()
                    cur_start = b_ms
                    cur_spk = spk
                    cur_text = ""
            cur_end = max(cur_end, e_ms)
            cur_text = _join_word_token(cur_text, f"{w_txt}{w_punct}")
            prev_punct = w_punct

        flush_cur()
        return results

    # 无词级时间戳回退：按 sentences[] 或顶层文本提取
    if raw_sents:
        sent_out: list[tuple[tuple[int, int] | None, str, str]] = []
        for sent in raw_sents:
            txt = str(sent.get("text") or "").strip()
            if not txt:
                continue
            spk = map_spk(sent.get("speaker_id"))
            if sent.get("begin_time") is not None and sent.get("end_time") is not None:
                b_ms = max(0, int(sent["begin_time"]))
                e_ms = max(b_ms, int(sent["end_time"]))
                sent_out.append(((b_ms + offset_ms, e_ms + offset_ms), txt, spk))
            else:
                span = (offset_ms, offset_ms + duration_ms) if duration_ms else None
                sent_out.append((span, txt, spk))
        if sent_out:
            return sent_out

    plain = str(inner.get("text") or "").strip()
    if not plain and isinstance(inner.get("choices"), list) and inner["choices"]:
        msg = (inner["choices"][0] or {}).get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):
            plain = " ".join(str(x.get("text") or "").strip() for x in content if isinstance(x, Mapping)).strip()
        elif isinstance(content, str):
            plain = content.strip()
    if not plain:
        return []
    span = (offset_ms, offset_ms + duration_ms) if duration_ms else ((offset_ms, offset_ms) if offset_ms > 0 else None)
    return [(span, plain, "spk1" if speaker_diarization else "unknown")]


def _probe_audio_duration_ms(src_path: str, ffmpeg_bin: str) -> int | None:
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
            return int(round((int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))) * 1000))
    except Exception:  # noqa: BLE001
        pass
    return None


_FFMPEG_ASR_SEMAPHORE = threading.BoundedSemaphore(4)


def _transcode_wav_16k(ffmpeg_bin: str, src_path: str, start_ms: int, dur_ms: int | None) -> bytes | None:
    with _FFMPEG_ASR_SEMAPHORE:
        with tempfile.TemporaryDirectory(prefix="kristal-asr-") as tmp:
            out_wav = str(Path(tmp) / "out.wav")
            pre = ["-ss", f"{start_ms / 1000:.3f}"] if start_ms > 0 else []
            post = (["-t", f"{max(0.2, dur_ms / 1000):.3f}"] if dur_ms and dur_ms > 0 else []) + [
                "-vn", "-ac", "1", "-ar", "16000", "-f", "wav",
            ]
            cmd = [ffmpeg_bin, "-nostdin", "-loglevel", "error", "-y", *pre, "-i", src_path, *post, out_wav]
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=FFMPEG_ASR_TIMEOUT_SECONDS)
                if r.returncode != 0 or not Path(out_wav).is_file():
                    logger.warning("ffmpeg 转 16k wav 失败 start_ms={} code={} err={}",
                                   start_ms, r.returncode, (r.stderr or b"")[-200:])
                    return None
                raw = Path(out_wav).read_bytes()
                return raw if raw else None
            except Exception as exc:  # noqa: BLE001
                logger.warning("ffmpeg 转 16k wav 异常 start_ms={} err={}", start_ms, exc)
                return None


class MockAsrAnalyzer(MediaAnalyzer):
    """离线单测确定性说话人分离 ASR 实现：产出带 `spk1`、`spk2` 的音频时间段切片。"""

    def enabled_for(self, media_type: str) -> bool:
        return media_type == "audio"

    def analyze(self, inp: MediaAnalyzeInput, *, trace: str = "-") -> list[MediaClip]:
        if inp.media_type != "audio" or (inp.data is None and not inp.local_path and not inp.url):
            return []
        label = inp.name or inp.mime_type
        ctx = inp.context.strip().splitlines()[0][:30] if inp.context.strip() else ""
        suffix = f"（{ctx}）" if ctx else ""
        dur = inp.duration_ms if inp.duration_ms and inp.duration_ms > 0 else 16_000
        if dur >= 10_000:
            mid = dur // 2
            return [
                MediaClip(
                    blocks=(_audio_block(inp, description=f"模拟语音第一段：{label}{suffix}", time_ms=(0, mid)),),
                    time_ms=(0, mid), speaker="spk1", role="participant", speaker_tag="spk1",
                ),
                MediaClip(
                    blocks=(_audio_block(inp, description=f"模拟语音第二段：{label}", time_ms=(mid, dur)),),
                    time_ms=(mid, dur), speaker="spk2", role="participant", speaker_tag="spk2",
                ),
            ]
        return [MediaClip(
            blocks=(_audio_block(inp, description=f"模拟语音转写：{label}{suffix}", time_ms=(0, dur)),),
            time_ms=(0, dur), speaker="spk1", role="participant", speaker_tag="spk1",
        )]


class DashScopeAsrAnalyzer(MediaAnalyzer):
    """百炼 DashScope `multimodal-generation` 语音转写与说话人分离实现（如 `qwen-audio-3.1-asr-flash`）。"""

    def __init__(self, ep: Endpoint, model: str, *, speaker_diarization: bool = True,
                 language_hints: list[str] | None = None, extra_parameters: Mapping[str, Any] | None = None,
                 client: httpx.Client | None = None, use_ffmpeg: bool | None = None):
        self.ep = ep
        self.url = resolve_dashscope_asr_url(ep.base_url)
        self.model = model
        self.speaker_diarization = speaker_diarization
        self.language_hints = list(language_hints) if language_hints else None
        self.extra_parameters = dict(extra_parameters or {})
        self._client = client or httpx.Client(timeout=httpx.Timeout(ep.timeout_seconds, connect=10), trust_env=False)
        self._slots = threading.BoundedSemaphore(max(1, ep.concurrency))
        self._use_ffmpeg = use_ffmpeg

    def enabled_for(self, media_type: str) -> bool:
        return media_type == "audio"

    def request_body(self, audio_uri: str, *, fmt: str = "wav", sample_rate: str = "16000") -> dict[str, Any]:
        params: dict[str, Any] = {
            "format": fmt,
            "sample_rate": sample_rate,
            **self.extra_parameters,
        }
        if self.speaker_diarization:
            params.setdefault("speaker_diarization_enabled", True)
        if self.language_hints:
            params.setdefault("language_hints", self.language_hints)
        return {
            "model": self.model,
            "input": {
                "messages": [{
                    "role": "user",
                    "content": [{"type": "input_audio", "input_audio": {"data": audio_uri}}],
                }],
            },
            "parameters": params,
        }

    def _post_once(self, body: dict[str, Any], *, trace: str) -> dict[str, Any]:
        retries = self.ep.max_retries
        last: Exception | None = None
        uri_preview = body["input"]["messages"][0]["content"][0]["input_audio"]["data"]
        safe_uri = f"<data-uri len={len(uri_preview)}>" if uri_preview.startswith("data:") else uri_preview.split("?")[0]
        log_req = {"model": self.model, "audio": safe_uri, "parameters": body["parameters"]}
        step("ASR 说话人分离", f"调用 ASR（{self.model}）", url=self.url, request=log_req, trace_id=trace)

        with langfuse.observe("asr.transcribe", as_type="generation", model=self.model, input=log_req) as obs:
            for attempt in range(retries + 1):
                t0 = time.perf_counter()
                status: Any = "-"
                resp_text = ""
                try:
                    with self._slots:
                        resp = self._client.post(self.url, headers=auth_headers(self.ep), json=body)
                    status = resp.status_code
                    if status == 429:
                        raise RateLimited(f"ASR 限速 {self.model}")
                    if status >= 500:
                        resp_text = resp.text[:300]
                        raise GenerationError(f"ASR 服务异常 {status}")
                    if status >= 400:
                        resp_text = resp.text[:400]
                        step("ASR 说话人分离", f"ASR 拒绝请求（{status}），不重试", _level="WARNING",
                             status=status, response=resp_text)
                        raise Rejected(f"ASR 拒绝请求 {status}: {resp_text[:160]}")
                    payload = resp.json()
                    cost = round((time.perf_counter() - t0) * 1000)
                    obs.update(output={"status": status, "cost_ms": cost, "usage": payload.get("usage")})
                    step("ASR 说话人分离", f"ASR 返回：{status}，{cost}ms，第 {attempt + 1} 次",
                         status=status, cost_ms=cost, usage=payload.get("usage"))
                    return payload
                except Rejected:
                    raise
                except (httpx.TimeoutException, httpx.TransportError, GenerationError, ValueError) as exc:
                    last = exc
                    step("ASR 说话人分离", f"第 {attempt + 1} 次失败（{type(exc).__name__}）"
                         + ("，退避重试" if attempt < retries else "，不再重试"),
                         _level="WARNING", status=status, error=f"{type(exc).__name__}: {exc}", response=resp_text or None)
                    if attempt < retries:
                        time.sleep(min(5.0, 0.5 * (2 ** attempt) + random.random() * 0.2))
            if isinstance(last, RateLimited):
                raise last
            raise GenerationError(f"ASR 调用失败：{last}")

    def analyze(self, inp: MediaAnalyzeInput, *, trace: str = "-") -> list[MediaClip]:
        if inp.media_type != "audio":
            return []
        ffmpeg_bin = shutil.which("ffmpeg") if self._use_ffmpeg is not False else None
        try:
            if ffmpeg_bin and (inp.local_path or inp.data is not None):
                return self._analyze_via_ffmpeg(inp, ffmpeg_bin, trace=trace)
            return self._analyze_direct(inp, trace=trace)
        except RateLimited:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("ASR 语音转写分离失败 name={} err={}", inp.name, exc)
            return []

    def _analyze_direct(self, inp: MediaAnalyzeInput, *, trace: str) -> list[MediaClip]:
        if inp.data is not None:
            mime = (inp.mime_type or "audio/wav").split(";")[0].strip()
            uri = f"data:{mime};base64,{base64.b64encode(inp.data).decode('ascii')}"
            fmt = "mp3" if "mpeg" in mime or "mp3" in mime else ("m4a" if "mp4" in mime or "m4a" in mime else "wav")
        elif inp.url:
            uri = inp.url
            fmt = Path(inp.name).suffix.lstrip(".").lower() if inp.name and "." in inp.name else "wav"
        else:
            return []
        resp = self._post_once(self.request_body(uri, fmt=fmt or "wav", sample_rate="16000"), trace=trace)
        rows = parse_dashscope_asr_response(
            resp, offset_ms=0, duration_ms=inp.duration_ms, speaker_diarization=self.speaker_diarization,
        )
        return self._build_clips(inp, rows, multi_window=False)

    def _analyze_via_ffmpeg(self, inp: MediaAnalyzeInput, ffmpeg_bin: str, *, trace: str) -> list[MediaClip]:
        with tempfile.TemporaryDirectory(prefix="kristal-asr-in-") as tmp_dir:
            src_path = inp.local_path
            if not src_path and inp.data is not None:
                tmp_in = Path(tmp_dir) / ("in_" + (Path(inp.name).name if inp.name else "audio.bin"))
                tmp_in.write_bytes(inp.data)
                src_path = str(tmp_in)
            if not src_path:
                return []

            total_ms = inp.duration_ms or _probe_audio_duration_ms(src_path, ffmpeg_bin)
            windows: list[tuple[int, int | None]] = []
            if total_ms and total_ms > ASR_WINDOW_MS:
                pos = 0
                while pos < total_ms:
                    cur = min(ASR_WINDOW_MS, total_ms - pos)
                    if cur >= 400:
                        windows.append((pos, cur))
                    pos += ASR_WINDOW_MS
            else:
                windows.append((0, total_ms))

            def _run_win(pair: tuple[int, tuple[int, int | None]]) -> list[tuple[int, tuple[int, int] | None, str, str]]:
                w_idx, (w_start, w_dur) = pair
                wav_bytes = _transcode_wav_16k(ffmpeg_bin, src_path, w_start, w_dur)
                if not wav_bytes:
                    return []
                uri = f"data:audio/wav;base64,{base64.b64encode(wav_bytes).decode('ascii')}"
                resp = self._post_once(self.request_body(uri, fmt="wav", sample_rate="16000"), trace=trace)
                rows = parse_dashscope_asr_response(
                    resp, offset_ms=w_start, duration_ms=w_dur, speaker_diarization=self.speaker_diarization,
                )
                return [(w_idx, span, txt, spk) for span, txt, spk in rows]

            indexed = list(enumerate(windows))
            if len(indexed) == 1:
                win_outputs = [_run_win(indexed[0])]
            else:
                workers = min(ASR_MAX_WINDOW_CONCURRENCY, len(indexed))
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                    futs = [pool.submit(contextvars.copy_context().run, _run_win, item) for item in indexed]
                    win_outputs = [f.result() for f in futs]

            eff_inp = inp if (inp.duration_ms is not None or total_ms is None) else MediaAnalyzeInput(
                media_type=inp.media_type, mime_type=inp.mime_type, ref=inp.ref, data=inp.data,
                local_path=inp.local_path, url=inp.url, size_bytes=inp.size_bytes,
                duration_ms=total_ms, width=inp.width, height=inp.height,
                name=inp.name, context=inp.context, put_derived_blob=inp.put_derived_blob,
            )
            multi = len(windows) > 1
            clips: list[MediaClip] = []
            for rows in win_outputs:
                for w_idx, span, txt, spk in rows:
                    tag = f"w{w_idx}:{spk}" if multi else spk
                    clips.append(MediaClip(
                        blocks=(_audio_block(eff_inp, description=txt, time_ms=span),),
                        time_ms=span, speaker=spk, role="participant", speaker_tag=tag,
                    ))
            return clips

    @staticmethod
    def _build_clips(inp: MediaAnalyzeInput, rows: list[tuple[tuple[int, int] | None, str, str]], *,
                     multi_window: bool) -> list[MediaClip]:
        return [
            MediaClip(
                blocks=(_audio_block(inp, description=txt, time_ms=span),),
                time_ms=span, speaker=spk, role="participant",
                speaker_tag=f"w0:{spk}" if multi_window else spk,
            )
            for span, txt, spk in rows if txt.strip()
        ]


def build_asr_analyzer(raw: Mapping[str, Any], secret: Callable[[str], str | None], *,
                       models: Mapping[str, ModelEntry] | None = None,
                       required: bool = True,
                       client: httpx.Client | None = None,
                       use_ffmpeg: bool | None = None) -> MediaAnalyzer:
    """从配置构建专用语音说话人分离分析器；required=True 时缺失或密钥为空直接抛 AsrConfigError。"""
    cfg_raw = raw.get("asr")
    if cfg_raw is None:
        if required:
            raise AsrConfigError("缺少必填段 [asr]（用于音频转写与 spk1/spk2 说话人分离）")
        return NoopMediaAnalyzer()
    if not isinstance(cfg_raw, Mapping):
        raise AsrConfigError("asr 必须是对象（TOML 的表 / JSON 对象）")
    cfg = dict(cfg_raw)
    unknown = set(cfg) - _ASR_KEYS
    if unknown:
        raise AsrConfigError(f"asr 有不认识的字段：{sorted(unknown)}，可用 {sorted(_ASR_KEYS)}")

    resolved_models = dict(models) if models is not None else (
        _resolve_models(_obj(dict(raw["models"]), "models")) if isinstance(raw.get("models"), Mapping) else {}
    )
    base_entry = resolved_models.get(cfg["base"]) if cfg.get("base") else None
    if cfg.get("base") and base_entry is None:
        raise AsrConfigError(f"asr.base 引用了不存在的模型：{cfg['base']!r}")

    provider = cfg.get("provider", base_entry.provider if base_entry else "dashscope")
    if provider not in ASR_PROVIDERS:
        raise AsrConfigError(f"asr.provider 只能是 {ASR_PROVIDERS}：{provider!r}")
    if provider == "mock":
        return MockAsrAnalyzer()

    protocol = str(cfg.get("protocol") or "dashscope_asr")
    if protocol not in ASR_PROTOCOLS:
        raise AsrConfigError(f"asr.protocol 只能是 {ASR_PROTOCOLS}：{protocol!r}")

    ep_dict = dict(base_entry.endpoint) if base_entry else {}
    for k in _ENDPOINT_KEYS:
        if k in cfg:
            if k == "extra_headers":
                try:
                    ep_dict[k] = header_pairs(cfg[k], "asr")
                except ValueError as e:
                    raise AsrConfigError(str(e)) from None
            else:
                ep_dict[k] = cfg[k]
    base_url = ep_dict.get("base_url")
    api_key_env = ep_dict.get("api_key_env")
    model_name = cfg.get("model")
    missing_fields = [f for f, v in (("base_url", base_url), ("api_key_env", api_key_env), ("model", model_name)) if not v]
    if missing_fields:
        raise AsrConfigError(f"asr 缺少必填字段：{missing_fields}")
    key = secret(str(api_key_env))
    if not key:
        raise AsrConfigError(f"asr 的密钥环境变量 {api_key_env} 为空")

    diar = cfg.get("speaker_diarization", True)
    if not isinstance(diar, bool):
        raise AsrConfigError("asr.speaker_diarization 必须是布尔值")
    hints = cfg.get("language_hints")
    if hints is not None and (not isinstance(hints, list) or not all(isinstance(x, str) and x.strip() for x in hints)):
        raise AsrConfigError("asr.language_hints 必须是非空字符串数组")
    extra_params = cfg.get("extra_parameters", {})
    if not isinstance(extra_params, Mapping):
        raise AsrConfigError("asr.extra_parameters 必须是对象")

    ep_kwargs = {k: v for k, v in ep_dict.items() if k != "api_key_env"}
    ep_kwargs.setdefault("timeout_seconds", 120.0)
    ep_kwargs.setdefault("max_retries", 2)
    ep_kwargs.setdefault("concurrency", 8)
    ep = Endpoint(**ep_kwargs, api_key=key)
    return DashScopeAsrAnalyzer(
        ep, str(model_name), speaker_diarization=diar,
        language_hints=hints, extra_parameters=extra_params,
        client=client, use_ffmpeg=use_ffmpeg,
    )
