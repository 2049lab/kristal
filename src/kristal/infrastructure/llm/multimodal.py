"""可选通用多模态理解器（docs/internals/llm.md §2.6）：一处配置 `[multimodal]` 全局复用，支持 `[stages]` 按模态覆盖，未配自动回退空实现。"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, Callable, Mapping

from kristal.domain.ports import MediaDescribeInput, MediaDescriber, NoopMediaDescriber

from .openai_compat import Endpoint, OpenAICompatClient, header_pairs
from .router import LlmConfigError, ModelEntry, StageEntry, _ENDPOINT_KEYS, _MODEL_KEYS, PROVIDERS, _obj, \
    _resolve_models, _resolve_stages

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
_MULTIMODAL_KEYS = _MODEL_KEYS | {"max_media_mb"}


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


def _media_part(inp: MediaDescribeInput, uri: str) -> dict[str, Any]:
    if inp.media_type == "audio":
        return {"type": "input_audio", "input_audio": {"data": uri, "format": _audio_format(inp.mime_type, inp.name)}}
    if inp.media_type == "video":
        return {"type": "video_url", "video_url": {"url": uri}}
    return {"type": "image_url", "image_url": {"url": uri}}


def _prompt_for(inp: MediaDescribeInput) -> str:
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


class MockMediaDescriber(MediaDescriber):
    """单测与离线调测用确定性多模态描述实现。"""

    def describe(self, inp: MediaDescribeInput, *, trace: str = "-") -> str | None:
        if inp.data is None and not inp.url:
            return None
        tag = {"image": "模拟看图", "audio": "模拟转写", "video": "模拟看视频"}.get(inp.media_type, "模拟媒体")
        label = inp.name or inp.mime_type
        ctx = inp.context.strip().splitlines()[0][:30] if inp.context.strip() else ""
        return f"{tag}（{label}）" + (f"：{ctx}" if ctx else "")


class LlmMediaDescriber(MediaDescriber):
    """基于通用 OpenAI 兼容多模态 `/chat/completions`（支持非流式与 `stream: true` SSE）的理解器实现。"""

    def __init__(self, targets: dict[str, tuple[ModelEntry, StageEntry | None]],
                 clients: dict[str, OpenAICompatClient], *, max_media_bytes: int = DEFAULT_MAX_MEDIA_MB * 1024 * 1024):
        self.targets = targets
        self.clients = clients
        self.max_media_bytes = max_media_bytes
        self.mock = MockMediaDescriber()

    def request_body(self, inp: MediaDescribeInput) -> tuple[str, StageEntry | None, dict[str, Any]] | None:
        pair = self.targets.get(inp.media_type)
        if pair is None:
            return None
        m, st = pair
        if inp.data is not None:
            mime = (inp.mime_type or "application/octet-stream").split(";")[0].strip()
            uri = f"data:{mime};base64,{base64.b64encode(inp.data).decode('ascii')}"
        elif inp.url and inp.url.startswith(("http://", "https://", "data:")):
            uri = inp.url
        else:
            return None
        stream = next((x for x in ((st.stream if st else None), m.stream) if x is not None), False)
        temp = next((x for x in ((st.temperature if st else None), m.temperature) if x is not None), None)
        max_tokens = (st.max_tokens if st and st.max_tokens else None) or m.max_tokens or 1024
        extra = {**m.extra_body, **(st.extra_body if st else {})}
        body: dict[str, Any] = {
            "model": m.model,
            "stream": bool(stream),
            "max_tokens": max_tokens,
            **({"temperature": temp} if temp is not None else {}),
            **extra,
            "messages": [{
                "role": "user",
                "content": [_media_part(inp, uri), {"type": "text", "text": _prompt_for(inp)}],
            }],
        }
        return m.name, st, body

    def describe(self, inp: MediaDescribeInput, *, trace: str = "-") -> str | None:
        pair = self.targets.get(inp.media_type)
        if pair is None:
            return None
        m, st = pair
        if m.provider == "mock":
            return self.mock.describe(inp, trace=trace)
        built = self.request_body(inp)
        if built is None:
            return None
        entry_name, st, body = built
        stage_name = MULTIMODAL_STAGES.get(inp.media_type, f"observation.describe.{inp.media_type}")
        text = self.clients[entry_name].complete(
            body, task=stage_name, stage=stage_name, entry=entry_name, trace=trace,
            timeout=st.timeout_seconds if st else None,
            max_retries=st.max_retries if st else None,
        )
        cleaned = " ".join(ln.strip() for ln in (text or "").splitlines() if ln.strip())
        return cleaned or None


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
    extra_body = {**(base_entry.extra_body if base_entry else {}),
                  **_obj(cfg_dict.get("extra_body", {}), "multimodal.extra_body")}
    stream = bool(cfg_dict["stream"]) if cfg_dict.get("stream") is not None else (
        base_entry.stream if base_entry else None
    )
    temp = cfg_dict["temperature"] if "temperature" in cfg_dict else (base_entry.temperature if base_entry else None)
    max_tok = cfg_dict["max_tokens"] if "max_tokens" in cfg_dict else (base_entry.max_tokens if base_entry else None)
    entry = ModelEntry("multimodal", provider, model_name or "multimodal", ep, temp, max_tok, extra_body, stream)
    return entry, int(max_mb * 1024 * 1024)


def build_media_describer(raw: Mapping[str, Any], secret: Callable[[str], str | None], *,
                          client_factory: Callable[[Endpoint], Any] = OpenAICompatClient) -> MediaDescriber:
    """按配置组装多模态理解器：完全未配时返回 NoopMediaDescriber；配了 [multimodal] 或显式多模态阶段时启用。"""
    mm_raw = raw.get("multimodal")
    stages_raw = _obj(raw.get("stages", {}), "stages") if raw.get("stages") else {}
    has_stage = any(st in stages_raw for st in MULTIMODAL_STAGES.values())
    if mm_raw is None and not has_stage:
        return NoopMediaDescriber()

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
        return NoopMediaDescriber()

    clients: dict[str, OpenAICompatClient] = {}
    shared: dict[tuple, OpenAICompatClient] = {}
    for m, _ in targets.values():
        if m.provider != "openai" or m.name in clients:
            continue
        env = m.endpoint["api_key_env"]
        key = secret(env)
        if not key:
            raise LlmConfigError(f"多模态模型 {m.name} 的密钥环境变量 {env} 为空")
        ep = Endpoint(**{k: v for k, v in m.endpoint.items() if k != "api_key_env"}, api_key=key)
        ident = (ep, m.model)
        clients[m.name] = shared.get(ident) or shared.setdefault(ident, client_factory(ep))
    return LlmMediaDescriber(targets, clients, max_media_bytes=max_bytes)
