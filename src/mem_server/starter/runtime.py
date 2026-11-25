"""按配置组装运行时：存储（memory / mysql）× 生产链路（off / local / mq）× 生成模型（mock / config：按模型配置文件）。

web 和 mem-worker 用同一个函数组装，保证两边看到同一套仓储和队列。组合规则：
- storage=mysql：业务数据进 MySQL，令牌 / nonce / 票据 / 去重 / 锁 / 计数进 Redis（两者都必须配置）；文件内容配了 ROS 就用 ROS；
- pipeline=mq：必须是 storage=mysql（任务在别的进程执行，状态只能在共享存储里）；
- pipeline=local：进程内队列 + 后台线程，只能单副本。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable

from dotenv import dotenv_values
from loguru import logger

from mem_server.application.container import Services, assemble, default_registries, memory_context
from mem_server.application.memory.retrieval import Retrieval
from mem_server.application.pipeline.runtime import PipelineConfig, PipelineRuntime
from mem_server.application.pipeline.tasks import Dispatcher
from mem_server.application.support import AppContext
from mem_server.domain import timeutil
from mem_server.domain.observation.kinds.common import GapDurationSegmentation
from mem_server.domain.ports import Generator, NoVectorIndex
from mem_server.infrastructure.clients.connections import Infra
from mem_server.infrastructure.ids import RandomIds
from mem_server.infrastructure.llm.mock import MockGenerator
from mem_server.infrastructure.llm.router import LlmConfigError, ModelRouter
from mem_server.infrastructure.memory.capture import MemoryBlobStorage
from mem_server.infrastructure.mock.seed import load_seed
from mem_server.infrastructure.tasks.local import LocalTaskQueue, SystemClock

from .config import PROJECT_ROOT, Settings


class ConfigError(RuntimeError):
    """配置组合不合法：启动即失败，不带着错误配置运行。"""


@dataclass
class Runtime:
    services: Services
    pipeline: PipelineRuntime | None
    queue: object | None


DEFAULT_LLM_CONFIG = Path(__file__).with_name("llm.json")


def env_value(name: str) -> str | None:
    """模型配置里引用的密钥：先看进程环境（平台注入），再看 .env（本地开发）。值不进日志、不进配置文件。"""
    return os.environ.get(name) or dotenv_values(PROJECT_ROOT / ".env").get(name) or None


def build_generator(s: Settings, stages: Iterable[str] | None = None):
    """stages：代码声明的全部模型阶段；给了就校验每个都配了模型，配置有错启动即失败。"""
    if s.llm_provider == "mock":
        return MockGenerator()
    if s.llm_provider != "config":
        raise ConfigError(f"MEM_SERVER_LLM_PROVIDER 只能是 mock / config：{s.llm_provider}")
    path = s.llm_config or DEFAULT_LLM_CONFIG
    try:
        router = ModelRouter.from_file(path, env_value)
        if stages is not None:
            router.require(stages)
    except LlmConfigError as e:
        raise ConfigError(f"模型配置 {path}：{e}") from e
    logger.info("模型配置已加载 file={} stages={}", path, router.describe())
    return router


def _mysql_context(s: Settings, infra: Infra, public_url: str) -> AppContext:
    from mem_server.infrastructure.storage.mysql.capture import MySQLBlobRepo, MySQLDeletionRepo, MySQLItemRepo
    from mem_server.infrastructure.storage.mysql.platform import (MySQLAppRepo, MySQLAuditRepo, MySQLChangeRepo,
                                                                  MySQLDefinitionRepo, MySQLPermissionRepo,
                                                                  MySQLProfileRepo)
    from mem_server.infrastructure.storage.ros_blobs import RosBlobStorage
    from mem_server.infrastructure.storage.redis_kv import (RedisBindingCache, RedisNonceRepo, RedisTicketRepo,
                                                            RedisTokenRepo)
    if infra.mysql is None or infra.redis is None:
        raise ConfigError("MEM_SERVER_STORAGE=mysql 需要同时配置 MySQL 和 Redis")
    db, r = infra.mysql, infra.redis
    if infra.ros is not None:
        blob_storage = RosBlobStorage(infra.ros)
    else:
        logger.warning("没有配置 ROS：文件内容放在进程内存的 mock 存储里，只能单副本")
        blob_storage = MemoryBlobStorage(public_url)
    from mem_server.application.graph.support import attach_people
    from mem_server.infrastructure.storage.mysql.graph import MySQLPersonRepo
    ctx = AppContext(apps=MySQLAppRepo(db), profiles=MySQLProfileRepo(db), types=MySQLDefinitionRepo(db, "type"),
                     origins=MySQLDefinitionRepo(db, "origin"), items=MySQLItemRepo(db), blobs=MySQLBlobRepo(db),
                     blob_storage=blob_storage, deletions=MySQLDeletionRepo(db), permissions=MySQLPermissionRepo(db),
                     tickets=RedisTicketRepo(r), tokens=RedisTokenRepo(r), nonces=RedisNonceRepo(r),
                     changes=MySQLChangeRepo(db), audits=MySQLAuditRepo(db), ids=RandomIds(),
                     public_base_url=public_url)
    attach_people(ctx, MySQLPersonRepo(db), RedisBindingCache(r))
    return ctx


def declared_stages() -> set[str]:
    """代码声明的全部模型阶段（清洗规则包的理解、各记忆类型的生成和读取时的规划、人物的比对和描述）。"""
    from mem_server.domain.graph.identify_prompts import STAGES as PERSON_STAGES
    from mem_server.domain.graph.interpretation.registry import STAGES as INTERPRET_STAGES
    from mem_server.domain.graph.profile_prompts import STAGES as PROFILE_STAGES
    profiles, models = default_registries(None)
    return profiles.stages() | models.stages() | set(PERSON_STAGES) | set(PROFILE_STAGES) | set(INTERPRET_STAGES)


def _recognition(s: Settings, infra: Infra, ctx: AppContext, generator: Generator) -> None:
    """身份比对：比对单在 Redis（MySQL 存储）或进程内存；样本小文件在 ROS（配了的话）；截取用 ffmpeg。"""
    from mem_server.application.container import memory_recognition
    from mem_server.application.graph.support import attach_recognition
    from mem_server.infrastructure.graph.media import FfmpegClipper, MemoryMediaStore, RosMediaStore
    if s.storage == "memory":  # 本地联调：mock 模型时不调 ffmpeg（mock 数据里的文件不是真的音视频）
        memory_recognition(ctx, generator, FfmpegClipper() if s.llm_provider != "mock" else None)
        return
    from mem_server.infrastructure.storage.redis_kv import RedisIdentificationRepo
    media = RosMediaStore(infra.ros) if infra.ros is not None else MemoryMediaStore(ctx.blob_storage)
    attach_recognition(ctx, RedisIdentificationRepo(infra.redis), media, FfmpegClipper(), generator)


def build_retrieval(s: Settings, infra: Infra, generator: Generator) -> Retrieval:
    """读取时的模型和向量索引：web 和 worker 都装（web 查、worker 写索引）。
    向量和精排的配置在模型配置文件的 embedding、rerank 两段；mock 模式用进程内的确定性实现。
    向量索引：内存存储用进程内的；MySQL 存储配了 Milvus 用 Milvus，没配就不走语义检索。"""
    if s.llm_provider == "mock":
        from mem_server.infrastructure.llm.retrieval import MockEmbedder, MockReranker
        embedder, reranker = MockEmbedder(), MockReranker()
    else:
        import json
        from mem_server.infrastructure.llm.retrieval import RetrievalConfigError, build_embedder, build_reranker
        path = s.llm_config or DEFAULT_LLM_CONFIG
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            embedder, reranker = build_embedder(raw, env_value), build_reranker(raw, env_value)
        except (OSError, ValueError, RetrievalConfigError) as e:
            raise ConfigError(f"模型配置 {path}（embedding / rerank）：{e}") from e
    if s.storage == "memory":
        from mem_server.infrastructure.memory.vector import MemoryVectorIndex
        vectors: Any = MemoryVectorIndex()
    elif infra.milvus is not None and embedder is not None:
        from mem_server.infrastructure.storage.milvus_index import MilvusVectorIndex
        vectors = MilvusVectorIndex(infra.milvus, embedder.dim,
                                    namespace=f"_mock{embedder.dim}" if s.llm_provider == "mock" else "")
    else:
        logger.warning("没有配置 Milvus 或向量模型：带问题读取不走语义检索")
        vectors = NoVectorIndex()
    logger.info("检索已组装 embedding={} rerank={} vectors={}", type(embedder).__name__, type(reranker).__name__,
                type(vectors).__name__)
    return Retrieval(generator, embedder, vectors, reranker)


def _pipeline(s: Settings, infra: Infra, ctx: AppContext, generator: Generator) -> tuple[PipelineRuntime, object]:
    seg = GapDurationSegmentation(gap=s.pipeline_gap_seconds, max_duration=s.pipeline_max_seconds,
                                  silence=s.pipeline_silence_seconds)
    profiles, models = default_registries(generator, seg, s.pipeline_debounce_seconds)
    clock = SystemClock()
    if s.pipeline == "mq":
        if s.storage != "mysql" or infra.mq is None:
            raise ConfigError("MEM_SERVER_PIPELINE=mq 需要 MEM_SERVER_STORAGE=mysql 并配置消息队列")
        from mem_server.infrastructure.tasks.mq import MQTaskQueue
        queue = MQTaskQueue(infra.mq)
    else:
        # 两个池各一个线程：模拟 main、heavy 两组 mem-worker，叙事慢时不挡住切段
        queue = LocalTaskQueue(clock, autostart=True, workers={"main": 1, "heavy": 1})
    if s.storage == "mysql":
        from mem_server.infrastructure.storage.mysql.pipeline import (MySQLCursorRepo, MySQLDirtyRepo, MySQLLabelRepo,
                                                                      MySQLMemoryRepo, MySQLObservationRepo,
                                                                      MySQLSegmentRepo)
        from mem_server.infrastructure.storage.redis_kv import RedisCounter, RedisDedup, RedisLocker
        db, r = infra.mysql, infra.redis
        from mem_server.infrastructure.storage.mysql.life_events import MySQLLifeEventRepo
        repos = (MySQLObservationRepo(db), MySQLSegmentRepo(db), MySQLLabelRepo(db), MySQLCursorRepo(db),
                 MySQLDirtyRepo(db), MySQLMemoryRepo(db))
        life_events: Any = MySQLLifeEventRepo(db)
        dispatcher = Dispatcher(queue, RedisDedup(r), RedisLocker(r), RedisCounter(r))
    else:
        from mem_server.infrastructure.memory.pipeline import (MemoryCounter, MemoryCursorRepo, MemoryDedup,
                                                               MemoryDirtyRepo, MemoryLabelRepo, MemoryLocker,
                                                               MemoryMemoryRepo, MemoryObservationRepo,
                                                               MemorySegmentRepo)
        obs = MemoryObservationRepo()
        segs = MemorySegmentRepo(obs, ctx.items)
        from mem_server.infrastructure.memory.life_events import MemoryLifeEventRepo
        repos = (obs, segs, MemoryLabelRepo(), MemoryCursorRepo(), MemoryDirtyRepo(), MemoryMemoryRepo(segs, ctx.items))
        life_events = MemoryLifeEventRepo()
        dispatcher = Dispatcher(queue, MemoryDedup(), MemoryLocker(), MemoryCounter())
    rt = PipelineRuntime(ctx, *repos, dispatcher, clock, profiles, models, generator, ctx.people,
                         PipelineConfig(bulk_after_hours=s.pipeline_bulk_after_hours,
                                        correction_debounce_seconds=s.pipeline_correction_debounce_seconds,
                                        profile_delay_seconds=s.pipeline_profile_delay_seconds,
                                        interpret_delay_seconds=s.pipeline_interpret_delay_seconds,
                                        write_soft_per_minute=s.write_soft_per_minute,
                                        write_hard_per_minute=s.write_hard_per_minute), life_events)
    from mem_server.application.graph.support import task_handlers
    rt.register_handlers(task_handlers(ctx))
    if isinstance(queue, LocalTaskQueue):
        queue.bind(dispatcher.handle)
    return rt, queue


def build_runtime(s: Settings, infra: Infra, public_url: str) -> Runtime:
    if s.storage == "memory":
        ctx = memory_context(public_url)
        if s.mock_data_dir is not None:
            load_seed(ctx, s.mock_data_dir)
    elif s.storage == "mysql":
        ctx = _mysql_context(s, infra, public_url)
        from mem_server.infrastructure.storage.mysql.pipeline import (MySQLCursorRepo, MySQLDirtyRepo, MySQLLabelRepo,
                                                                      MySQLMemoryRepo, MySQLObservationRepo,
                                                                      MySQLSegmentRepo)
        db = infra.mysql
        mem, segs, labels = MySQLMemoryRepo(db), MySQLSegmentRepo(db), MySQLLabelRepo(db)
        dirty, obs = MySQLDirtyRepo(db), MySQLObservationRepo(db)
        from mem_server.infrastructure.storage.mysql.life_events import MySQLLifeEventRepo
        cursors, life_events = MySQLCursorRepo(db), MySQLLifeEventRepo(db)
        ctx.derived = [mem, dirty, cursors, labels, segs, obs, life_events]
        # 只读的 web（MEM_SERVER_PIPELINE=off）读记忆用的视图：和 PipelineRuntime 的读侧同名（含 user_offset，带问题读上下文包要用）
        ctx.derived_view = SimpleNamespace(memories=mem, segments=segs, labels=labels, dirty=dirty, observations=obs,
                                           cursors=cursors, life_events=life_events,
                                           user_offset=lambda d, u: segs.latest_offset(d, u, timeutil.now())
                                           or timeutil.DEFAULT_OFFSET)
    else:
        raise ConfigError(f"MEM_SERVER_STORAGE 只能是 memory / mysql：{s.storage}")
    if s.pipeline not in ("off", "local", "mq"):
        raise ConfigError(f"MEM_SERVER_PIPELINE 只能是 off / local / mq：{s.pipeline}")
    # 生成器 web 和 worker 都建：worker 生产，web 读取时规划；配置有错（代码声明的阶段没配模型、密钥为空）启动即失败
    generator = build_generator(s, declared_stages())
    ctx.retrieval = build_retrieval(s, infra, generator)
    _recognition(s, infra, ctx, generator)
    rt, queue = (None, None)
    if s.pipeline != "off":
        rt, queue = _pipeline(s, infra, ctx, generator)
    logger.info("运行时已组装 storage={} pipeline={} llm={}", s.storage, s.pipeline, s.llm_provider)
    return Runtime(assemble(ctx, rt.models if rt else None), rt, queue)
