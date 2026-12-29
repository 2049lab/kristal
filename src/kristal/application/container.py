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
from .memory.flush import MemoryFlushAppService
from .memory.read import MemoryReadService
from .memory.retrieval import Retrieval
from .memory.types.life_timeline.events import LifeEventsAppService
from .memory.types.life_timeline.read import LifeTimelineAppService
from .memory.types.social_graph.read import SocialGraphAppService
from .observation.segments import SegmentAppService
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
    segments: SegmentAppService
    authorization: AuthorizationAppService
    config: ConfigAppService
    observe: ObserveAppService
    admin: AdminAppService
    persons: PersonAppService
    identity: IdentityAppService
    context: ContextAppService
    life_timeline: LifeTimelineAppService
    life_events: LifeEventsAppService
    social_graph: SocialGraphAppService
    workbench: WorkbenchAppService
    memory_flush: MemoryFlushAppService | None = None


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
    """memory_models 为空（没接生产链路）时仍注册全部记忆类型：组合规则照常校验，读取返回空组。
    app 级路由在这里绑到每个记忆类型上（生产链路和读取用的是同一个注册表）。"""
    from .memory.routing import AppProfileRouting
    default_profiles, default_models = default_registries(None)
    models = memory_models or default_models
    ctx.routing = AppProfileRouting(ctx.profiles)
    models.bind_policy(ctx.routing)
    config = ConfigAppService(ctx, models)
    reader = MemoryReadService(ctx, models)
    segments = SegmentAppService(ctx, default_profiles)
    context = ContextAppService(ctx, models, reader)
    life_timeline = LifeTimelineAppService(ctx, models, reader)
    social_graph = SocialGraphAppService(ctx, models, reader)
    authorization = AuthorizationAppService(ctx)
    authorization.memories = reader
    authorization.segments = segments
    return Services(ctx, TokenAppService(ctx), BlobAppService(ctx), ItemAppService(ctx), segments, authorization, config,
                    ObserveAppService(ctx), AdminAppService(ctx, config), PersonAppService(ctx),
                    IdentityAppService(ctx), context, life_timeline, LifeEventsAppService(ctx, models, reader),
                    social_graph, WorkbenchAppService(ctx, models), MemoryFlushAppService(ctx, models))


def default_registries(generator, segmentation=None, debounce_seconds: float | None = None,
                       assign_delay: float | None = None, event_debounce: float | None = None,
                       story_debounce: float | None = None, memory_types=None, extra_models=(),
                       social_delay: float | None = None):
    """注册清洗规则包和记忆类型：加一种 kind 或记忆，只在这里多注册一个。
    memory_types 是部署级配置（[memory_types.<名字>]：enabled、sources、options），按它启用和覆盖消费范围；
    extra_models 是额外可用的记忆类型（外部记忆框架的适配器、测试用的类型），同样按部署级配置启用。"""
    from kristal.domain.memory.registry import MemoryModelRegistry
    from kristal.domain.memory.types.life_timeline.model import LifeTimelineModel
    from kristal.domain.memory.types.social_graph.model import SocialGraphModel
    from kristal.domain.observation.kinds.audio import audio_profile
    from kristal.domain.observation.kinds.conversation import agent_session_profile, transcript_profile
    from kristal.domain.observation.kinds.document import doc_profile, note_profile
    from kristal.domain.observation.kinds.media import file_profile, image_profile, video_profile
    from kristal.domain.observation.profiles import ProfileRegistry
    silence = segmentation.silence if segmentation is not None else 600
    if debounce_seconds is not None:
        for m in extra_models:
            m.debounce_seconds = debounce_seconds
    return (ProfileRegistry([audio_profile(generator, segmentation), transcript_profile(generator, segmentation),
                             agent_session_profile(generator, silence),
                             note_profile(generator), doc_profile(generator),
                             image_profile(generator), video_profile(generator), file_profile(generator)]),
            MemoryModelRegistry([LifeTimelineModel(debounce_seconds, assign_delay, event_debounce, story_debounce),
                                 SocialGraphModel(debounce_seconds, social_delay),
                                 *extra_models]).configured(memory_types))


def sql_context(db, public_base_url: str, *, blob_storage=None, tickets=None, tokens=None, nonces=None,
                binding_cache=None, cipher=None) -> AppContext:
    """数据库（SQLite / MySQL）上的应用上下文。令牌、票据、nonce 默认也放数据库（单机）；多实例时组合根传 Redis 的进来。
    文件存储不给时用内存 mock（单测）。"""
    from kristal.domain.ports import NOOP_CIPHER
    from kristal.infrastructure.ids import RandomIds
    from kristal.infrastructure.memory.capture import MemoryBlobStorage
    from kristal.infrastructure.storage.mysql.capture import MySQLBlobRepo, MySQLDeletionRepo, MySQLItemRepo
    from kristal.infrastructure.storage.mysql.graph import MySQLPersonRepo
    from kristal.infrastructure.storage.mysql.platform import (MySQLAppRepo, MySQLAuditRepo, MySQLChangeRepo,
                                                               MySQLDefinitionRepo, MySQLPermissionRepo,
                                                               MySQLProfileRepo)
    from kristal.infrastructure.storage.mysql.standalone import SqlNonceRepo, SqlTicketRepo, SqlTokenRepo

    from .graph.support import attach_people
    base = public_base_url.rstrip("/")
    active_cipher = cipher or NOOP_CIPHER
    ctx = AppContext(apps=MySQLAppRepo(db), profiles=MySQLProfileRepo(db), types=MySQLDefinitionRepo(db, "type"),
                     origins=MySQLDefinitionRepo(db, "origin"), items=MySQLItemRepo(db, active_cipher),
                     blobs=MySQLBlobRepo(db, active_cipher), blob_storage=blob_storage or MemoryBlobStorage(base),
                     deletions=MySQLDeletionRepo(db), permissions=MySQLPermissionRepo(db),
                     tickets=tickets or SqlTicketRepo(db), tokens=tokens or SqlTokenRepo(db),
                     nonces=nonces or SqlNonceRepo(db), changes=MySQLChangeRepo(db), audits=MySQLAuditRepo(db),
                     ids=RandomIds(), public_base_url=base, cipher=active_cipher)
    attach_people(ctx, MySQLPersonRepo(db, active_cipher), binding_cache)
    return ctx


def sql_repos(db, cipher=None):
    """观察层、记忆层的数据库仓储，名字和 PipelineRuntime 的读侧一致。"""
    from types import SimpleNamespace

    from kristal.domain.ports import NOOP_CIPHER
    from kristal.infrastructure.storage.mysql.types.life_timeline import MySQLLifeEventRepo
    from kristal.infrastructure.storage.mysql.pipeline import (
        MySQLCursorRepo, MySQLDirtyRepo, MySQLLabelRepo, MySQLMemoryRepo, MySQLObservationRepo,
        MySQLSegmentAttentionRepo, MySQLSegmentRepo,
    )
    from kristal.infrastructure.storage.mysql.types.social_graph import MySQLSocialGraphRepo
    active_cipher = cipher or NOOP_CIPHER
    return SimpleNamespace(observations=MySQLObservationRepo(db, active_cipher),
                           segments=MySQLSegmentRepo(db, active_cipher),
                           labels=MySQLLabelRepo(db), cursors=MySQLCursorRepo(db), dirty=MySQLDirtyRepo(db),
                           memories=MySQLMemoryRepo(db, active_cipher),
                           life_events=MySQLLifeEventRepo(db, active_cipher),
                           social_graph=MySQLSocialGraphRepo(db, active_cipher),
                           attentions=MySQLSegmentAttentionRepo(db))


def memory_pipeline(ctx: AppContext, clock, queue, generator, segmentation=None, debounce_seconds=None,
                    directory=None, assign_delay: float | None = None, event_debounce: float | None = None,
                    story_debounce: float | None = None, repos=None, memory_types=None, extra_models=(),
                    social_delay: float | None = None):
    """生产链路（单测、本地联调）：去重、锁、计数都在进程内；queue 是 LocalTaskQueue。
    repos 不给时观察层、记忆层的仓储也在进程内；给了（sql_repos）就用数据库的。"""
    from kristal.infrastructure.memory.pipeline import (
        MemoryCounter, MemoryCursorRepo, MemoryDedup, MemoryDirtyRepo, MemoryLabelRepo, MemoryLocker,
        MemoryMemoryRepo, MemoryObservationRepo, MemorySegmentAttentionRepo, MemorySegmentRepo,
    )

    from kristal.infrastructure.memory.types.life_timeline import MemoryLifeEventRepo
    from kristal.infrastructure.memory.types.social_graph import MemorySocialGraphRepo

    from .pipeline.runtime import PipelineRuntime
    from .pipeline.tasks import Dispatcher
    if repos is None:
        from types import SimpleNamespace
        observations = MemoryObservationRepo()
        segments = MemorySegmentRepo(observations, ctx.items)
        repos = SimpleNamespace(observations=observations, segments=segments, labels=MemoryLabelRepo(),
                                cursors=MemoryCursorRepo(), dirty=MemoryDirtyRepo(),
                                memories=MemoryMemoryRepo(segments, ctx.items), life_events=MemoryLifeEventRepo(),
                                social_graph=MemorySocialGraphRepo(), attentions=MemorySegmentAttentionRepo())
    profiles, models = default_registries(generator, segmentation, debounce_seconds, assign_delay, event_debounce,
                                          story_debounce, memory_types, extra_models, social_delay=social_delay)
    dispatcher = Dispatcher(queue, MemoryDedup(), MemoryLocker(), MemoryCounter())
    rt = PipelineRuntime(ctx, repos.observations, repos.segments, repos.labels, repos.cursors, repos.dirty,
                         repos.memories, dispatcher, clock, profiles, models, generator,
                         directory or ctx.people, life_events=repos.life_events,
                         social_graph=getattr(repos, "social_graph", None),
                         attentions=getattr(repos, "attentions", None))
    from .graph.support import task_handlers
    from .platform import erasure
    rt.register_handlers(task_handlers(ctx) + erasure.task_handlers(ctx))
    queue.bind(dispatcher.handle)
    return rt


def build_services(mock_data_dir: Path | None, public_base_url: str, pipeline: bool = False, clock=None,
                   queue=None, generator=None, recognition: bool = True, interpretation: bool = True, db=None,
                   cipher=None, **pipeline_opts) -> Services:
    """单测、本地联调的运行时：启动时加载 mock 数据。pipeline=True 时接上生产链路（单测传 ManualClock 手动驱动）。
    recognition / interpretation：身份比对、画像解读两项可选能力（单测默认都开）。
    db：给了（建好表的 SQLite / MySQL）就把业务数据放在数据库里，否则都在进程内存。"""
    from kristal.domain.ports import NOOP_CIPHER, NoopMediaAnalyzer, NoopMediaDescriber
    from kristal.infrastructure.llm.jev import MockDecisionModel
    from kristal.infrastructure.llm.mock import MockGenerator
    from kristal.infrastructure.observation.file_unpacker import XbergFileUnpacker
    active_cipher = cipher or NOOP_CIPHER
    ctx = memory_context(public_base_url) if db is None else sql_context(db, public_base_url, cipher=active_cipher)
    if db is None and cipher is not None:
        ctx.cipher = active_cipher
    if mock_data_dir is not None:
        load_seed(ctx, mock_data_dir)
    generator = generator or MockGenerator()
    ctx.decision = MockDecisionModel()
    ctx.media_describer = NoopMediaDescriber()
    ctx.media_analyzer = NoopMediaAnalyzer()
    ctx.file_unpacker = XbergFileUnpacker()
    ctx.retrieval = memory_retrieval(generator)
    repos = None
    if db is not None:
        from kristal.infrastructure.storage.mysql.standalone import SqlVectorIndex
        ctx.retrieval.vectors = SqlVectorIndex(db)
        repos = sql_repos(db, cipher=active_cipher)
        ctx.derived = [repos.memories, repos.dirty, repos.cursors, repos.attentions, repos.labels, repos.segments,
                       repos.observations, repos.life_events, repos.social_graph]
    if recognition:
        memory_recognition(ctx, generator)
    from .graph.support import attach_profiles
    attach_profiles(ctx, generator, interpretation)
    models = None
    if pipeline:
        from kristal.infrastructure.tasks.local import LocalTaskQueue, ManualClock
        clock = clock or ManualClock()
        rt = memory_pipeline(ctx, clock, queue or LocalTaskQueue(clock), generator, repos=repos, **pipeline_opts)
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
