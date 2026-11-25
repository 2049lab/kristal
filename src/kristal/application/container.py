"""组合根：按配置选择仓储和端口的实现，组装各应用服务；starter 只从这里拿服务。

- 内存运行时：单测和本地联调（只能单副本）；
- 共享存储运行时（MySQL + Redis + 消息队列）：由 starter 传入已组装好的仓储（starter/runtime.py），这里只负责装配服务。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from kristal.infrastructure.ids import SequentialIds
from kristal.infrastructure.memory.access import MemoryNonceRepo, MemoryPermissionRepo, MemoryTicketRepo, \
    MemoryTokenRepo
from kristal.infrastructure.memory.capture import MemoryBlobRepo, MemoryBlobStorage, MemoryDeletionRepo, \
    MemoryItemRepo
from kristal.infrastructure.memory.platform import MemoryAppRepo, MemoryAuditRepo, MemoryChangeRepo, \
    MemoryDefinitionRepo, MemoryProfileRepo
from kristal.infrastructure.mock.seed import load_seed

from .access.authorization import AuthorizationAppService
from .access.tokens import TokenAppService
from .capture.blobs import BlobAppService
from .capture.items import ItemAppService
from .graph.identity import IdentityAppService
from .graph.persons import PersonAppService
from .memory.context import ContextAppService
from .memory.read import MemoryReadService
from .memory.retrieval import Retrieval
from .memory.types.life_timeline.events import LifeEventsAppService
from .memory.types.life_timeline.read import LifeTimelineAppService
from .platform.admin import AdminAppService
from .platform.config import ConfigAppService
from .platform.observe import ObserveAppService
from .platform.workbench import WorkbenchAppService
from .support import AppContext


@dataclass
class Services:
    ctx: AppContext
    tokens: TokenAppService
    blobs: BlobAppService
    items: ItemAppService
    authorization: AuthorizationAppService
    config: ConfigAppService
    observe: ObserveAppService
    admin: AdminAppService
    persons: PersonAppService
    identity: IdentityAppService
    context: ContextAppService
    life_timeline: LifeTimelineAppService
    life_events: LifeEventsAppService
    workbench: WorkbenchAppService


def memory_context(public_base_url: str) -> AppContext:
    from kristal.infrastructure.memory.graph import MemoryPersonRepo

    from .graph.support import attach_people
    base = public_base_url.rstrip("/")
    ctx = AppContext(apps=MemoryAppRepo(), profiles=MemoryProfileRepo(), types=MemoryDefinitionRepo(),
                     origins=MemoryDefinitionRepo(), items=MemoryItemRepo(), blobs=MemoryBlobRepo(),
                     blob_storage=MemoryBlobStorage(base), deletions=MemoryDeletionRepo(),
                     permissions=MemoryPermissionRepo(), tickets=MemoryTicketRepo(), tokens=MemoryTokenRepo(),
                     nonces=MemoryNonceRepo(), changes=MemoryChangeRepo(), audits=MemoryAuditRepo(),
                     ids=SequentialIds(), public_base_url=base)
    attach_people(ctx, MemoryPersonRepo())
    return ctx


def assemble(ctx: AppContext, memory_models=None) -> Services:
    """memory_models 为空（没接生产链路）时仍注册全部记忆类型：组合规则照常校验，读取返回空组。"""
    models = memory_models or default_registries(None)[1]
    config = ConfigAppService(ctx, models)
    reader = MemoryReadService(ctx, models)
    context = ContextAppService(ctx, models, reader)
    life_timeline = LifeTimelineAppService(ctx, models, reader)
    authorization = AuthorizationAppService(ctx)
    authorization.memories = reader
    return Services(ctx, TokenAppService(ctx), BlobAppService(ctx), ItemAppService(ctx), authorization, config,
                    ObserveAppService(ctx), AdminAppService(ctx, config), PersonAppService(ctx),
                    IdentityAppService(ctx), context, life_timeline, LifeEventsAppService(ctx, models, reader),
                    WorkbenchAppService(ctx))


def default_registries(generator, segmentation=None, debounce_seconds: float | None = None,
                       assign_delay: float | None = None, event_debounce: float | None = None,
                       story_debounce: float | None = None):
    """注册清洗规则包和记忆类型：加一种 kind 或记忆，只在这里多注册一个。"""
    from kristal.domain.memory.registry import MemoryModelRegistry
    from kristal.domain.memory.types.life_timeline import LifeTimelineModel
    from kristal.domain.observation.kinds.audio import audio_profile
    from kristal.domain.observation.kinds.conversation import transcript_profile
    from kristal.domain.observation.profiles import ProfileRegistry
    return (ProfileRegistry([audio_profile(generator, segmentation), transcript_profile(generator, segmentation)]),
            MemoryModelRegistry([LifeTimelineModel(debounce_seconds, assign_delay, event_debounce, story_debounce)]))


def memory_pipeline(ctx: AppContext, clock, queue, generator, segmentation=None, debounce_seconds=None,
                    directory=None, assign_delay: float | None = None, event_debounce: float | None = None,
                    story_debounce: float | None = None):
    """生产链路的内存运行时：仓储、去重、锁、计数都在进程内；queue 是 LocalTaskQueue。"""
    from kristal.infrastructure.memory.pipeline import (MemoryCounter, MemoryCursorRepo, MemoryDedup,
                                                           MemoryDirtyRepo, MemoryLabelRepo, MemoryLocker,
                                                           MemoryMemoryRepo, MemoryObservationRepo, MemorySegmentRepo)

    from kristal.infrastructure.memory.life_events import MemoryLifeEventRepo

    from .pipeline.runtime import PipelineRuntime
    from .pipeline.tasks import Dispatcher
    observations = MemoryObservationRepo()
    segments = MemorySegmentRepo(observations, ctx.items)
    profiles, models = default_registries(generator, segmentation, debounce_seconds, assign_delay, event_debounce,
                                          story_debounce)
    dispatcher = Dispatcher(queue, MemoryDedup(), MemoryLocker(), MemoryCounter())
    rt = PipelineRuntime(ctx, observations, segments, MemoryLabelRepo(), MemoryCursorRepo(), MemoryDirtyRepo(),
                         MemoryMemoryRepo(segments, ctx.items), dispatcher, clock, profiles, models, generator,
                         directory or ctx.people, life_events=MemoryLifeEventRepo())
    from .graph.support import task_handlers
    rt.register_handlers(task_handlers(ctx))
    queue.bind(dispatcher.handle)
    return rt


def build_services(mock_data_dir: Path | None, public_base_url: str, pipeline: bool = False, clock=None,
                   queue=None, generator=None, recognition: bool = True, interpretation: bool = True,
                   **pipeline_opts) -> Services:
    """内存运行时：启动时加载 mock 数据。pipeline=True 时接上内存版生产链路（单测传 ManualClock 手动驱动）。
    recognition / interpretation：身份比对、画像解读两项可选能力（单测默认都开）。"""
    from kristal.infrastructure.llm.mock import MockGenerator
    ctx = memory_context(public_base_url)
    if mock_data_dir is not None:
        load_seed(ctx, mock_data_dir)
    generator = generator or MockGenerator()
    ctx.retrieval = memory_retrieval(generator)
    if recognition:
        memory_recognition(ctx, generator)
    from .graph.support import attach_profiles
    attach_profiles(ctx, generator, interpretation)
    models = None
    if pipeline:
        from kristal.infrastructure.tasks.local import LocalTaskQueue, ManualClock
        clock = clock or ManualClock()
        rt = memory_pipeline(ctx, clock, queue or LocalTaskQueue(clock), generator, **pipeline_opts)
        models = rt.models
    return assemble(ctx, models)


def memory_recognition(ctx: AppContext, generator, clipper=None) -> None:
    """内存运行时的身份比对：比对单、样本小文件在进程内存；默认不调 ffmpeg（单测）。"""
    from kristal.infrastructure.graph.media import MemoryMediaStore, PassthroughClipper
    from kristal.infrastructure.memory.graph import MemoryIdentificationRepo

    from .graph.support import attach_recognition
    attach_recognition(ctx, MemoryIdentificationRepo(), MemoryMediaStore(ctx.blob_storage),
                       clipper or PassthroughClipper(), generator)


def memory_retrieval(generator) -> Retrieval:
    """内存运行时的检索：mock 向量（同样的字词相似）+ 进程内向量索引 + mock 精排。"""
    from kristal.infrastructure.llm.retrieval import MockEmbedder, MockReranker
    from kristal.infrastructure.memory.vector import MemoryVectorIndex
    return Retrieval(generator, MockEmbedder(), MemoryVectorIndex(), MockReranker())
