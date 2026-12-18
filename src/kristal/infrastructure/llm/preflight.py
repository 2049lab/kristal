"""全量模型配置启动前预检与组装器（docs/internals/llm.md §2）。

单一职责：
1. 集中声明当前版本要求强制配置的 6 大 `[* 必填]` 模型模块（后续若放宽某项，仅修改 `REQUIRED_MODEL_MODULES`）；
2. 在服务启动（`kristal serve` / `kristal worker`）与嵌入式 SDK 初始化（`Kristal(...)`）阶段执行一次性全量扫描，
   将所有缺失段、字段错误或空环境变量密钥汇总为一张清晰的表单式诊断清单后抛出，杜绝逐项挤牙膏式报错与半残运行；
3. 将视觉/视频分析器（`[multimodal]`）与专用语音说话人分离分析器（`[asr]`）组合为统一的 `CompositeMediaAnalyzer`。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from kristal.domain.ports import DecisionModel, Generator, MediaAnalyzer, MediaDescriber

from .asr import AsrConfigError, build_asr_analyzer
from .jev import JevConfigError, build_decision_model
from .multimodal import CompositeMediaAnalyzer, build_multimodal_suite
from .retrieval import RetrievalConfigError, build_embedder, build_reranker
from .router import LlmConfigError, ModelRouter

# 6 大强制必填模型模块清单（表单式 [* 必填] 唯一事实源）
REQUIRED_MODEL_MODULES: tuple[tuple[str, str], ...] = (
    ("models+stages", "文本生成模型连接池 [models.*] 与阶段路由 [stages]"),
    ("multimodal", "视觉与视频多模态理解模型 [multimodal]（负责 image / video）"),
    ("asr", "语音转写与说话人分离模型 [asr]（负责 audio -> spk1/spk2，不降级 MLLM）"),
    ("jev", "快速结构化决策模型 [jev]"),
    ("embedding", "文本向量化检索模型 [embedding]"),
    ("rerank", "语义重排序精排模型 [rerank]"),
)


class LlmPreflightError(ValueError):
    """模型配置未通过全量启动预检：携带完整的缺失/无效项列表。"""

    def __init__(self, source: str, issues: list[tuple[str, str]]):
        self.source = source
        self.issues = list(issues)
        lines = [f"模型配置不完整（来源：{source}），以下 [* 必填] 模型模块缺失或无效（共 {len(self.issues)} 项）："]
        for section, msg in self.issues:
            lines.append(f"  - [* {section}] {msg}")
        lines.append("请参照 kristal.toml.template 中 PART 1 [* REQUIRED] 补齐配置与对应环境变量密钥（离线单测可设 llm_provider = 'mock'）。")
        super().__init__("\n".join(lines))


@dataclass(frozen=True)
class LlmBundle:
    generator: Generator
    decision: DecisionModel
    media_describer: MediaDescriber
    media_analyzer: MediaAnalyzer
    embedder: Any
    reranker: Any


def validate_and_build_llm_bundle(
    raw: Mapping[str, Any],
    *,
    source: str,
    secret: Callable[[str], str | None],
    declared_stages: Iterable[str] | None = None,
) -> LlmBundle:
    """一次性校验并组装全部 6 大必需模型模块，收集全部错误后统一抛 `LlmPreflightError`。"""
    issues: list[tuple[str, str]] = []
    raw_dict = dict(raw)

    # 1. [models.*] + [stages]
    generator: ModelRouter | None = None
    if not raw_dict.get("models") or not raw_dict.get("stages"):
        issues.append(("models+stages", "缺少必填段 [models.<别名>] 或 [stages]"))
    else:
        try:
            generator = ModelRouter.from_dict(raw_dict, secret)
            if declared_stages is not None:
                generator.require(declared_stages)
        except LlmConfigError as exc:
            issues.append(("models+stages", str(exc)))

    # 2. [multimodal]（image + video 专用）
    describer: MediaDescriber | None = None
    visual_analyzer: MediaAnalyzer | None = None
    has_mm_stage = isinstance(raw_dict.get("stages"), Mapping) and any(
        k in raw_dict["stages"] for k in ("observation.describe.image", "observation.describe.video")
    )
    if raw_dict.get("multimodal") is None and not has_mm_stage:
        issues.append(("multimodal", "缺少必填段 [multimodal]（负责 image / video 视觉与视频分镜理解）"))
    else:
        try:
            describer, visual_analyzer = build_multimodal_suite(raw_dict, secret)
            missing_vis = [m for m in ("image", "video") if not visual_analyzer.enabled_for(m)]
            if missing_vis:
                issues.append(("multimodal", f"未覆盖必需模态 {missing_vis}（请配置顶层 [multimodal] 或补齐对应阶段）"))
        except LlmConfigError as exc:
            issues.append(("multimodal", str(exc)))

    # 3. [asr]（audio 说话人分离专用，不降级 MLLM）
    asr_analyzer: MediaAnalyzer | None = None
    try:
        asr_analyzer = build_asr_analyzer(
            raw_dict, secret, models=generator.models if generator is not None else None, required=True
        )
    except (AsrConfigError, LlmConfigError) as exc:
        issues.append(("asr", str(exc)))

    # 4. [jev]
    decision: DecisionModel | None = None
    try:
        decision = build_decision_model(raw_dict, secret)
    except JevConfigError as exc:
        issues.append(("jev", str(exc)))

    # 5. [embedding]
    embedder: Any = None
    if raw_dict.get("embedding") is None:
        issues.append(("embedding", "缺少必填段 [embedding]（文本向量化检索模型）"))
    else:
        try:
            embedder = build_embedder(raw_dict, secret)
        except (ValueError, RetrievalConfigError) as exc:
            issues.append(("embedding", str(exc)))

    # 6. [rerank]
    reranker: Any = None
    if raw_dict.get("rerank") is None:
        issues.append(("rerank", "缺少必填段 [rerank]（语义重排序精排模型）"))
    else:
        try:
            reranker = build_reranker(raw_dict, secret)
        except (ValueError, RetrievalConfigError) as exc:
            issues.append(("rerank", str(exc)))

    if issues:
        raise LlmPreflightError(source, issues)

    assert generator is not None and describer is not None and visual_analyzer is not None
    assert asr_analyzer is not None and decision is not None and embedder is not None and reranker is not None
    combined_analyzer = CompositeMediaAnalyzer(visual=visual_analyzer, audio=asr_analyzer)
    return LlmBundle(
        generator=generator,
        decision=decision,
        media_describer=describer,
        media_analyzer=combined_analyzer,
        embedder=embedder,
        reranker=reranker,
    )
