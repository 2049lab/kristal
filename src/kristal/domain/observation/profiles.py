"""清洗规则包 ObservationProfile 和它的注册表（internals/pipeline.md §5.4）。

一类数据从 Item 到 Observation 的全部策略组成一个不可变的 Profile；按 kind/subtype 选择器挑最具体的一个
（subtype 专属 → 前缀 → kind 默认，复用 scopes 的匹配规则），再用 accepts 按 payload 细分（如 media 里的音频）。
没有匹配的 Profile → 这类数据暂不进入观察层（segmenting = skipped）。换一项策略用 dataclasses.replace 派生。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from ..models import ItemRecord
from ..scopes import scope_matches, scope_specificity
from .strategies import SegmentationPolicy, SegmentRenderer, SegmentUnderstander, ThreadResolver, UnitExtractor


@dataclass(frozen=True)
class ObservationProfile:
    name: str
    selector: str                           # 'media/audio'、'conversation/*'
    threads: ThreadResolver
    units: UnitExtractor
    segmentation: SegmentationPolicy
    renderer: SegmentRenderer
    understander: SegmentUnderstander
    accepts: Callable[[ItemRecord], bool] = field(default=lambda item: True)
    # 静态快照型素材（如 document/*、media/file）各段靠章节位置就能看懂，不等上一段的前情：开启后多段并发调理解模型
    parallel_understand: bool = False

    @property
    def stages(self) -> tuple[str, ...]:
        """这个规则包里各策略调模型的阶段（策略的 stages 属性，如 LlmUnderstander 的 observation.understand.<profile>）。"""
        return tuple(s for strategy in (self.threads, self.units, self.segmentation, self.renderer,
                                        self.understander) for s in getattr(strategy, "stages", ()))


class ProfileRegistry:
    def __init__(self, profiles: list[ObservationProfile] | None = None):
        self._profiles: dict[str, ObservationProfile] = {}
        for p in profiles or []:
            self.register(p)

    def register(self, profile: ObservationProfile) -> None:
        if profile.name in self._profiles:
            raise ValueError(f"Profile 重名：{profile.name}")
        self._profiles[profile.name] = profile

    def select(self, item: ItemRecord) -> ObservationProfile | None:
        hits = [p for p in self._profiles.values() if scope_matches(p.selector, item.kind, item.subtype)
                and p.accepts(item)]
        return max(hits, key=lambda p: scope_specificity(p.selector)) if hits else None

    def get(self, name: str) -> ObservationProfile:
        """按 Observation 记下的名字取回；名字是持久化的，改名要做迁移。"""
        return self._profiles[name]

    def find(self, name: str) -> ObservationProfile | None:
        return self._profiles.get(name)

    def names(self) -> list[str]:
        return sorted(self._profiles)

    def selectors(self) -> list[str]:
        """当前已注册清洗规则包的全部 kind/subtype 选择器模式。"""
        return sorted({p.selector for p in self._profiles.values()})

    def stages(self) -> set[str]:
        """所有规则包声明的模型阶段：启动时据此校验模型配置。"""
        return {s for p in self._profiles.values() for s in p.stages}
