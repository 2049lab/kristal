"""社交图谱的公共小工具：给接口层和其他子域用的薄入口，实际能力都在 PersonService（service.py）。"""

from __future__ import annotations

from typing import Any

from kristal.domain.graph.persons import PersonRecord
from kristal.domain.models import ItemRecord

from ..support import AppContext


def attach_people(ctx: AppContext, repo, binding_cache=None) -> None:
    """组合根调用：按存储选好的仓储组装人物服务，挂到 ctx 上（变更通知、agent 的显示名都从 ctx 取）。
    binding_cache：说话人映射的缓存（Redis）；不给时直接读表。"""
    from .service import PersonService

    def origin_name(item: ItemRecord) -> str:
        origin = (item.source or {}).get("origin") or item.owner_app_id
        return (ctx.origins.get(origin) or {}).get("name") or ctx.app_name(origin)

    def regenerate(d: str, u: str, item_ids, trace: str) -> int:
        # 订正回刷：没接生产链路的进程（pipeline=off）不重新生成，段和叙事在下次生产时自然用上订正后的归属
        return ctx.pipeline.regenerate_items(d, u, item_ids, trace) if ctx.pipeline is not None else 0

    def segment_items(d: str, u: str, segment_ids) -> set[str]:
        segs = ctx.pipeline.segments if ctx.pipeline is not None else getattr(ctx.derived_view, "segments", None)
        if segs is None:
            return set()
        return {src["item_id"] for s in segs.get_many(d, u, list(segment_ids), light=True) for src in s.sources}

    ctx.people = PersonService(repo, lambda d, u, change: emit(ctx, d, u, change), origin_name, regenerate,
                               segment_items, binding_cache=binding_cache)


def task_handlers(ctx: AppContext) -> list:
    """人物子域的异步任务（身份比对、外貌描述、画像）：组合根交给生产链路的分发器。"""
    from .tasks import DescribePerson, IdentifyPersons, InterpretPerson, RefreshProfile
    return [IdentifyPersons(ctx), DescribePerson(ctx), RefreshProfile(ctx), InterpretPerson(ctx)]


def attach_recognition(ctx: AppContext, identifications, media_store, clipper, generator) -> None:
    """组装身份比对和外貌描述（可选能力，要多模态模型；组合根在建好生成器之后调）。比对第一版用多模态模型，失败时只看线索。"""
    from kristal.domain.graph.identifiers import ModelIdentifier

    from .recognition import PersonRecognition
    ctx.recognition = PersonRecognition(ctx, identifications, media_store, clipper, ModelIdentifier(generator),
                                        generator)


def attach_profiles(ctx: AppContext, generator, interpretation: bool = True, pieces=None) -> None:
    """组装画像生产；合并之后要重新蒸馏画像，挂到人物服务的“身份变了”上。
    画像的第二层（解读）挂在画像“写成新的一版”上：画像服务只调回调，不认识解读（单向，concepts §8.8）。
    interpretation=False：不组装解读（可选能力，默认关），画像照常。pieces：按部署配置组装的解读项，不给用默认的。"""
    from .profiles import PersonProfiles
    ctx.person_profiles = PersonProfiles(ctx, generator)
    ctx.people.on_identity_changed(ctx.person_profiles.identity_changed)
    if interpretation:
        from kristal.domain.graph.interpretation.registry import PIECES

        from .interpretation.service import PersonInterpretations
        ctx.person_interpretations = PersonInterpretations(ctx, generator, PIECES if pieces is None else pieces)
        ctx.person_profiles.on_written(ctx.person_interpretations.profile_written)


def ensure_me(ctx: AppContext, domain: str, user: str) -> PersonRecord:
    """每个 (账号域, 用户) 有且只有一条 user 人物，第一次出现时自动创建。"""
    return ctx.people.ensure_me(domain, user)


def domain_apps(ctx: AppContext, domain: str) -> set[str]:
    return {a.app_id for a in ctx.domain_apps(domain)}


def emit(ctx: AppContext, domain: str, user: str, change: dict[str, Any]) -> None:
    """社交图谱的变化发给账号域内所有 app。"""
    ctx.add_change(domain, user, domain_apps(ctx, domain), change, "persons")


def item_attributions(ctx: AppContext, item: ItemRecord, payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    """读原文时随 Item 返回的归属；被挡住的消息上的归属不返回。批量读原文时用 PersonService.attributions_out。"""
    view = item if payload is None else _with_payload(item, payload)
    return ctx.people.attributions_out([view])[item.item_id]


def _with_payload(item: ItemRecord, payload: dict[str, Any]) -> ItemRecord:
    from dataclasses import replace
    return replace(item, payload=payload)
