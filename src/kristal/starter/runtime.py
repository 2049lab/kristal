"""按配置组装运行时（docs/internals/infrastructure.md）：配了哪个基建就用哪个，没配的用默认，部署档位由此推出。

| 组件 | 配了 | 没配 |
|---|---|---|
| 数据库 | MySQL | SQLite 文件（{data_dir}/kristal.db） |
| 文件 | S3 | 本地目录（{data_dir}/files） |
| 向量 | Milvus | 数据库里的一张表，按用户暴力检索 |
| 去重、锁、计数 | Redis | 进程内 |
| 令牌、票据、nonce | Redis | 数据库 |
| 任务队列 | Redis Streams | 进程内队列 + 巡检（重启后从数据库补回） |

- 没配 Redis = 单机（standalone）：启动时抢数据库里的单实例租约，抢不到拒绝启动；
- 配了 Redis = 多实例（cluster）：必须是 MySQL（SQLite 只能一个进程写）、必须配 S3（本地目录在实例之间不共享）；
- KRISTAL_STORAGE=memory：全在进程内存（单测、演示），加载 mock 数据，不持久。
web 和 kristal-worker 用同一个函数组装，保证两边看到同一套仓储和队列。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable

from dotenv import dotenv_values
from loguru import logger

from kristal.application.container import Services, assemble, default_registries, memory_context
from kristal.application.memory.retrieval import Retrieval
from kristal.application.pipeline.runtime import PipelineConfig, PipelineRuntime
from kristal.application.pipeline.tasks import Dispatcher
from kristal.application.support import AppContext
from kristal.domain import timeutil
from kristal.domain.observation.kinds.common import GapDurationSegmentation
from kristal.domain.ports import Generator, NoVectorIndex
from kristal.infrastructure.clients.connections import Infra
from kristal.infrastructure.llm.mock import MockGenerator
from kristal.infrastructure.llm.router import LlmConfigError, ModelRouter
from kristal.infrastructure.mock.seed import load_seed
from kristal.infrastructure.tasks.local import LocalTaskQueue, SystemClock

from .config import PROJECT_ROOT, Settings, config_path, read_toml


class ConfigError(RuntimeError):
    """配置组合不合法：启动即失败，不带着错误配置运行。"""


@dataclass(frozen=True)
class Plan:
    """按配置推出来的组装方案：启动日志打印它，健康检查返回它。"""

    storage: str        # memory / sqlite / mysql
    pipeline: str       # off / local / redis
    deployment: str     # memory / standalone / cluster
    db_path: str = ""   # SQLite 文件

    def describe(self) -> str:
        return (f"deployment={self.deployment} storage={self.storage}" + (f"({self.db_path})" if self.db_path else "")
                + f" pipeline={self.pipeline}")


@dataclass
class Runtime:
    services: Services
    pipeline: PipelineRuntime | None
    queue: object | None
    plan: Plan = Plan("memory", "off", "memory")
    db: Any = None
    lease: Any = None
    background: list = field(default_factory=list)   # start() 起的后台部分（巡检线程、worker），stop() 时停

    def start(self, settings: Settings, infra: Infra) -> None:
        """后台部分：单机的巡检（启动时先补一次重启前没做完的活）；多实例的 worker（消费 + 巡检）。"""
        if self.pipeline is None:
            return
        if self.plan.deployment == "standalone":
            self.background.append(_StandaloneSweeper(self.pipeline, self.db))
        elif self.plan.pipeline in ("redis", "external") and settings.worker_enabled:
            from .worker import Worker
            self.background.append(Worker(settings, self, infra))
        for b in self.background:
            b.start()

    def stop(self) -> None:
        """先停后台和队列（等手上的任务做完一小段时间），再放租约、关库。还有线程没停下来时不关 SQLite 连接：
        另一个线程正在用的连接被关掉会让进程崩溃；进程退出时自然会关。"""
        for b in reversed(self.background):
            b.stop()
        self.background.clear()
        stopped = True
        if self.queue is not None and hasattr(self.queue, "close"):
            stopped = self.queue.close() is not False
        if stopped and self.pipeline is not None:   # 记忆类型自己打开的连接（外部记忆框架的本地向量库等）
            for model in self.pipeline.models:
                model.close()
        if stopped and getattr(self.services.ctx, "decision", None) is not None:
            self.services.ctx.decision.close()
        if self.lease is not None:
            self.lease.release()
            self.lease = None
        if self.db is not None and self.plan.storage == "sqlite":
            if stopped:
                self.db.close()
            else:
                logger.warning("还有任务没做完，SQLite 连接留给进程退出时关")


class _StandaloneSweeper:
    """单机的巡检：进程内队列重启就丢了，启动时先按零阈值补一次（只有本进程在用这个库，pending 的都是重启前没做完的），
    之后每分钟一轮兜底。分片租约用进程内的锁（只有一个进程）。"""

    INTERVAL_SECONDS = 60

    def __init__(self, pipeline, db):
        import threading
        from kristal.application.pipeline.sweeper import SweepConfig, Sweeper
        from kristal.infrastructure.memory.pipeline import MemoryLocker
        from kristal.infrastructure.storage.mysql.sweep import MySQLSweepSource
        source = MySQLSweepSource(db, pipeline.ctx.cipher)
        self.recover = Sweeper(pipeline, source, MemoryLocker(),
                               SweepConfig(stuck_after_seconds=0, dirty_after_seconds=0, followup_grace_seconds=0,
                                           lease_seconds=1))
        self.sweeper = Sweeper(pipeline, source, MemoryLocker())
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="sweeper")

    def _round(self, sweeper) -> dict[str, int]:
        """一轮：逐个分片查（每个分片之间看一眼要不要停）。"""
        from kristal.domain.sharding import SHARDS
        total: dict[str, int] = {}
        for shard in range(SHARDS):
            if self._stop.is_set():
                break
            for k, v in sweeper.sweep_shard(shard).items():
                total[k] = total.get(k, 0) + v
        return total

    def _loop(self) -> None:
        try:
            logger.info("启动补偿巡检完成 {}", self._round(self.recover))
        except Exception:  # noqa: BLE001
            logger.exception("启动补偿巡检失败")
        while not self._stop.wait(self.INTERVAL_SECONDS):
            try:
                self._round(self.sweeper)
            except Exception:  # noqa: BLE001  巡检失败不影响处理，下一轮再来
                logger.exception("巡检失败")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(30)


def env_value(name: str) -> str | None:
    """模型配置里引用的密钥：先看进程环境（平台注入），再看 .env（本地开发）。值不进日志、不进配置文件。"""
    return os.environ.get(name) or dotenv_values(PROJECT_ROOT / ".env").get(name) or None


def openai_defaults(s: Settings) -> dict[str, Any]:
    """只设置了 OPENAI_API_KEY 时的模型配置：所有阶段一个模型，向量用 OpenAI 的 embedding，不精排，快速决策回退 mock。
    OPENAI_BASE_URL 可以换成任何 OpenAI 兼容的地址。"""
    base = env_value("OPENAI_BASE_URL") or "https://api.openai.com/v1"
    conn = {"base_url": base, "api_key_env": "OPENAI_API_KEY"}
    return {"models": {"openai": {**conn, "model": s.openai_model}}, "stages": {"default": {"model": "openai"}},
            "embedding": {**conn, "model": s.openai_embedding_model, "dimensions": s.openai_embedding_dimensions},
            "jev": {"provider": "mock"}}


def model_config(s: Settings) -> tuple[dict[str, Any], str]:
    """(模型配置, 来源)：KRISTAL_LLM_CONFIG 指定的文件 > 主配置文件里的 models / stages / embedding / rerank 表 >
    OPENAI_API_KEY 的默认配置。都没有 → 启动失败，并说明怎么配。"""
    from kristal.infrastructure.llm.router import SECTIONS, read_model_file
    if s.models_config:
        return {k: v for k, v in s.models_config.items() if k in SECTIONS}, "models_config"
    if s.llm_config:
        try:
            return read_model_file(Path(s.llm_config).expanduser()), s.llm_config
        except LlmConfigError as e:
            raise ConfigError(str(e)) from e
    path = Path(s.config_file) if s.config_file else config_path()
    if path is not None:
        raw = {k: v for k, v in read_toml(path).items() if k in SECTIONS}
        if raw.get("models"):
            return raw, str(path)
    if env_value("OPENAI_API_KEY"):
        return openai_defaults(s), "OPENAI_API_KEY"
    raise ConfigError("没有模型配置：在 kristal.toml 里写 [models.<名字>] 和 [stages]（见 examples/config/），"
                      "或设置 OPENAI_API_KEY；只想跑通流程可以用 KRISTAL_LLM_PROVIDER=mock")


def build_generator(s: Settings, stages: Iterable[str] | None = None):
    """stages：代码声明的全部模型阶段；给了就校验每个都配了模型，配置有错启动即失败。"""
    if s.llm_provider == "mock":
        return MockGenerator()
    if s.llm_provider not in ("auto", "config"):
        raise ConfigError(f"KRISTAL_LLM_PROVIDER 只能是 auto / config / mock：{s.llm_provider}")
    raw, source = model_config(s)
    try:
        router = ModelRouter.from_dict(raw, env_value)
        if stages is not None:
            router.require(stages)
    except LlmConfigError as e:
        raise ConfigError(f"模型配置（{source}）：{e}") from e
    logger.info("模型配置已加载 source={} stages={}", source, router.describe())
    return router


def build_decision(s: Settings):
    """快速结构化决策模型（[jev]）：作为必需配置项校验并装配；mock 模式走进程内确定性实现。"""
    from kristal.infrastructure.llm.jev import JevConfigError, MockDecisionModel, build_decision_model
    if s.llm_provider == "mock":
        return MockDecisionModel()
    raw, source = model_config(s)
    try:
        model = build_decision_model(raw, env_value)
    except JevConfigError as e:
        raise ConfigError(f"模型配置（{source}）的 jev：{e}") from e
    logger.info("快速决策模型已组装 source={} impl={}", source, type(model).__name__)
    return model


def build_multimodal(s: Settings):
    """组装视觉/视频多模态理解器与专用语音分离分析器（`llm_provider='mock'` 且无显式配置时返回 Noop）。"""
    from kristal.domain.ports import NoopMediaAnalyzer, NoopMediaDescriber
    from kristal.infrastructure.llm.asr import AsrConfigError, build_asr_analyzer
    from kristal.infrastructure.llm.multimodal import CompositeMediaAnalyzer, build_multimodal_suite
    from kristal.infrastructure.llm.router import LlmConfigError
    if s.llm_provider == "mock" and not s.llm_config and not s.models_config:
        return NoopMediaDescriber(), NoopMediaAnalyzer()
    raw, source = model_config(s) if (s.llm_provider != "mock" or s.llm_config or s.models_config) else ({}, "none")
    try:
        describer, visual = build_multimodal_suite(raw, env_value)
        audio = build_asr_analyzer(raw, env_value, required=bool(raw.get("asr") is not None))
    except (LlmConfigError, AsrConfigError) as e:
        raise ConfigError(f"模型配置（{source}）的多模态/ASR：{e}") from e
    analyzer = CompositeMediaAnalyzer(visual=visual, audio=audio) if (
        not isinstance(visual, NoopMediaAnalyzer) or not isinstance(audio, NoopMediaAnalyzer)
    ) else NoopMediaAnalyzer()
    return describer, analyzer


def build_llm_preflight(s: Settings, stages: Iterable[str] | None = None):
    """统一启动前模型预检（供 `kristal serve` / `kristal worker` 与 `Kristal(...)` SDK 共用）：
    - `llm_provider == 'mock'`：返回全套进程内确定性 Mock 实现；
    - `llm_provider in ('auto', 'config')`：强制一次性校验全部 6 大 `[* 必填]` 模块，任一缺失汇总抛 `ConfigError`。"""
    from kristal.domain.ports import NoopMediaAnalyzer, NoopMediaDescriber
    from kristal.infrastructure.llm.jev import MockDecisionModel
    from kristal.infrastructure.llm.preflight import LlmBundle, LlmPreflightError, validate_and_build_llm_bundle
    from kristal.infrastructure.llm.retrieval import MockEmbedder, MockReranker
    if s.llm_provider == "mock":
        return LlmBundle(
            generator=MockGenerator(),
            decision=MockDecisionModel(),
            media_describer=NoopMediaDescriber(),
            media_analyzer=NoopMediaAnalyzer(),
            embedder=MockEmbedder(),
            reranker=MockReranker(),
        )
    if s.llm_provider not in ("auto", "config"):
        raise ConfigError(f"KRISTAL_LLM_PROVIDER 只能是 auto / config / mock：{s.llm_provider}")
    raw, source = model_config(s)
    try:
        bundle = validate_and_build_llm_bundle(raw, source=source, secret=env_value, declared_stages=stages)
    except LlmPreflightError as e:
        raise ConfigError(str(e)) from e
    logger.info(
        "模型预检通过 [6/6 REQUIRED *] source={} stages={} multimodal={} asr={} jev={} embedding={} rerank={}",
        source,
        bundle.generator.describe() if hasattr(bundle.generator, "describe") else type(bundle.generator).__name__,
        type(bundle.media_describer).__name__,
        type(getattr(bundle.media_analyzer, "audio", bundle.media_analyzer)).__name__,
        type(bundle.decision).__name__,
        type(bundle.embedder).__name__,
        type(bundle.reranker).__name__,
    )
    return bundle


def resolve_plan(s: Settings, infra: Infra, *, has_external_queue: bool = False) -> Plan:
    """配置 → 组装方案。不合法的组合启动即失败，并说明怎么改。"""
    storage = s.storage
    if storage == "auto":
        storage = "mysql" if infra.mysql is not None else "sqlite"
    if storage not in ("memory", "sqlite", "mysql"):
        raise ConfigError(f"KRISTAL_STORAGE 只能是 auto / memory / sqlite / mysql：{s.storage}")
    if storage == "mysql" and infra.mysql is None:
        raise ConfigError("KRISTAL_STORAGE=mysql 需要配置 KRISTAL_MYSQL_HOST 等连接信息")
    if storage == "memory":
        deployment = "memory"
    elif infra.redis is not None:
        deployment = "cluster"
        if storage != "mysql":
            raise ConfigError("配了 Redis 就是多实例部署：数据库要用 MySQL（SQLite 只能一个进程写）。"
                              "只跑一个进程的话去掉 KRISTAL_REDIS_URL")
        if infra.s3 is None:
            raise ConfigError("多实例部署要配 S3（KRISTAL_S3_BUCKET 等）：本地目录在实例之间不共享")
    else:
        deployment = "standalone"
    pipeline = s.pipeline
    if pipeline == "auto":
        pipeline = "external" if has_external_queue else ("redis" if deployment == "cluster" else "local")
    if pipeline not in ("off", "local", "redis", "external"):
        raise ConfigError(f"KRISTAL_PIPELINE 只能是 auto / off / local / redis / external：{s.pipeline}")
    if pipeline == "external":
        if not has_external_queue:
            raise ConfigError("KRISTAL_PIPELINE=external 需要注入外部 TaskQueue 实例")
        if deployment != "cluster":
            raise ConfigError("KRISTAL_PIPELINE=external 需要 MySQL + Redis + S3 的多实例部署")
    if pipeline == "redis" and deployment != "cluster":
        raise ConfigError("KRISTAL_PIPELINE=redis 需要 MySQL + Redis 的多实例部署")
    if pipeline == "local" and deployment == "cluster":
        raise ConfigError("多实例部署不能用进程内队列（KRISTAL_PIPELINE=local）：任务要在实例之间共享")
    return Plan(storage, pipeline, deployment, str(s.sqlite_file) if storage == "sqlite" else "")


def open_database(plan: Plan, s: Settings, infra: Infra):
    """SQLite 或 MySQL 连接层；按配置自动建表（CREATE TABLE IF NOT EXISTS）。"""
    if plan.storage == "memory":
        return None
    if plan.storage == "sqlite":
        from kristal.infrastructure.clients.sqlite import SQLite
        db: Any = SQLite(path=s.sqlite_file, table_prefix=s.mysql_table_prefix)
    else:
        db = infra.mysql
    if s.db_auto_schema:
        from kristal.infrastructure.storage.schema import ensure_schema
        ensure_schema(db)
    return db


def build_cipher(plan: Plan, s: Settings, db=None, *, master_key: Any = None, field_cipher: Any = None):
    """按配置或注入参数构造字段级加解密端口；默认返回零开销的 NoopFieldCipher。"""
    from kristal.domain.ports import NOOP_CIPHER, FieldCipher
    if field_cipher is not None:
        if not isinstance(field_cipher, FieldCipher):
            raise ConfigError(f"field_cipher 必须实现 FieldCipher：{type(field_cipher).__name__}")
        return field_cipher
    raw_key = s.encryption_key.get_secret_value().strip()
    if master_key is None and not raw_key:
        return NOOP_CIPHER
    from kristal.infrastructure.storage.cipher import (
        EnvelopeFieldCipher,
        LocalMasterKey,
        MemoryUserKeyRepo,
        MySQLUserKeyRepo,
    )
    try:
        mk = master_key if master_key is not None else LocalMasterKey(raw_key)
        repo: Any = MemoryUserKeyRepo() if plan.storage == "memory" else MySQLUserKeyRepo(db)
        return EnvelopeFieldCipher(
            mk, repo, cache_max=s.encryption_cache_max_users, cache_ttl_seconds=s.encryption_cache_ttl_seconds
        )
    except (RuntimeError, ValueError) as e:
        raise ConfigError(f"字段加密配置错误：{e}") from e


def _sql_context(plan: Plan, s: Settings, infra: Infra, db, public_url: str, cipher=None) -> AppContext:
    """数据库上的上下文：文件内容配了 S3 用 S3，否则本地目录；多实例时令牌、票据、nonce、说话人缓存在 Redis。"""
    from kristal.application.container import sql_context
    if infra.s3 is not None:
        from kristal.infrastructure.storage.s3_blobs import S3BlobStorage
        blob_storage: Any = S3BlobStorage(infra.s3)
    else:
        from kristal.infrastructure.storage.local_blobs import LocalBlobStorage
        blob_storage = LocalBlobStorage(s.files_dir, public_url)
    if plan.deployment != "cluster":
        return sql_context(db, public_url, blob_storage=blob_storage, cipher=cipher)
    from kristal.infrastructure.storage.redis_kv import RedisBindingCache, RedisNonceRepo, RedisTicketRepo, RedisTokenRepo
    r = infra.redis
    return sql_context(db, public_url, blob_storage=blob_storage, tickets=RedisTicketRepo(r), tokens=RedisTokenRepo(r),
                       nonces=RedisNonceRepo(r), binding_cache=RedisBindingCache(r), cipher=cipher)


def extra_models(s: Settings, generator: Generator | None = None, embedder: Any = None, shared: bool = False,
                 reranker: Any = None) -> list:
    """配置里写了的外部记忆框架（[memory_types.<名字>]）：只在写了时才导入它的适配器（适配器在启用时才导入框架本身）。"""
    out = []
    if "mem0" in s.memory_types:
        from kristal.infrastructure.memory_frameworks.mem0 import Mem0Model
        out.append(Mem0Model(s.data_path / "mem0", generator, embedder, shared, secret=env_value))
    if "hindsight" in s.memory_types:
        from kristal.infrastructure.memory_frameworks.hindsight import HindsightModel
        out.append(HindsightModel(secret=env_value))
    if "graphiti" in s.memory_types:
        from kristal.infrastructure.memory_frameworks.graphiti import GraphitiModel
        out.append(GraphitiModel(generator, embedder, reranker, secret=env_value))
    if "timem" in s.memory_types:
        from kristal.infrastructure.memory_frameworks.timem import TiMemModel
        out.append(TiMemModel(s.data_path / "timem", generator, embedder, shared))
    return out


def memory_type_overrides(s: Settings) -> dict[str, dict[str, Any]]:
    """部署级的记忆类型配置（[memory_types.<名字>]）；写了不认识的类型、配置项不对、全部关掉时启动报错。"""
    overrides = {
        name: {
            k: v for k, v in cfg.model_dump().items()
            if k in ("enabled", "sources", "options") or v is not None
        }
        for name, cfg in s.memory_types.items()
    }
    try:
        default_registries(None, memory_types=overrides, extra_models=extra_models(s))
    except ValueError as e:
        raise ConfigError(str(e)) from None
    return overrides


def declared_stages(recognition: bool = True, interpretation: bool = True, memory_types=None,
                    extra=()) -> set[str]:
    """代码声明的模型阶段（清洗规则包的理解、各记忆类型的生成和读取时的规划、画像；开了的话加上身份比对、解读）。"""
    from kristal.domain.graph.identify_prompts import STAGES as PERSON_STAGES
    from kristal.domain.graph.interpretation.registry import STAGES as INTERPRET_STAGES
    from kristal.domain.graph.profile_prompts import STAGES as PROFILE_STAGES
    profiles, models = default_registries(None, memory_types=memory_types, extra_models=extra)
    return (profiles.stages() | models.stages() | set(PROFILE_STAGES) | (set(PERSON_STAGES) if recognition else set())
            | (set(INTERPRET_STAGES) if interpretation else set()))


def _recognition(plan: Plan, s: Settings, infra: Infra, ctx: AppContext, generator: Generator) -> None:
    """画像（必有）+ 两项可选能力：身份比对（比对单在 Redis 或进程内存；样本小文件在 S3 或文件存储；截取用 ffmpeg）、
    画像解读。"""
    from kristal.application.container import memory_recognition
    from kristal.application.graph.support import attach_profiles, attach_recognition
    from kristal.domain.graph.interpretation.registry import build_pieces
    from kristal.infrastructure.graph.media import FfmpegClipper, MemoryMediaStore, S3MediaStore
    attach_profiles(ctx, generator, s.interpretation_enabled,
                    build_pieces(s.letter_first_min_hours, s.letter_min_interval_hours))
    if not s.recognition_enabled:
        return
    if plan.deployment != "cluster":  # 比对单是几分钟的临时状态：单机放进程内存，重启丢了让调用方重提
        memory_recognition(ctx, generator, FfmpegClipper() if s.llm_provider != "mock" else None)
        return
    from kristal.infrastructure.storage.redis_kv import RedisIdentificationRepo
    media = S3MediaStore(infra.s3) if infra.s3 is not None else MemoryMediaStore(ctx.blob_storage)
    attach_recognition(ctx, RedisIdentificationRepo(infra.redis, ctx.cipher), media, FfmpegClipper(), generator)


def build_retrieval(plan: Plan, s: Settings, infra: Infra, generator: Generator, db=None, *,
                    embedder: Any = None, reranker: Any = None) -> Retrieval:
    """读取时的模型和向量索引：web 和 worker 都装（web 查、worker 写索引）。
    向量和精排的配置在模型配置的 embedding、rerank 两段；mock 模式用进程内的确定性实现。
    向量索引：内存存储用进程内的；配了 Milvus 用 Milvus；否则存在数据库里（按用户暴力检索）。"""
    if embedder is None and reranker is None:
        if s.llm_provider == "mock":
            from kristal.infrastructure.llm.retrieval import MockEmbedder, MockReranker
            embedder, reranker = MockEmbedder(), MockReranker()
        else:
            from kristal.infrastructure.llm.retrieval import RetrievalConfigError, build_embedder, build_reranker
            raw, source = model_config(s)
            try:
                embedder, reranker = build_embedder(raw, env_value), build_reranker(raw, env_value)
            except (ValueError, RetrievalConfigError) as e:
                raise ConfigError(f"模型配置（{source}）的 embedding / rerank：{e}") from e
    if embedder is None:
        logger.warning("没有配置向量模型：带问题读取不走语义检索")
        vectors: Any = NoVectorIndex()
    elif plan.storage == "memory":
        from kristal.infrastructure.memory.vector import MemoryVectorIndex
        vectors = MemoryVectorIndex()
    elif infra.milvus is not None:
        from kristal.infrastructure.storage.milvus_index import MilvusVectorIndex
        vectors = MilvusVectorIndex(infra.milvus, embedder.dim,
                                    namespace=f"_mock{embedder.dim}" if s.llm_provider == "mock" else "")
    else:
        from kristal.infrastructure.storage.mysql.standalone import SqlVectorIndex
        vectors = SqlVectorIndex(db)
    logger.info("检索已组装 embedding={} rerank={} vectors={}", type(embedder).__name__, type(reranker).__name__,
                type(vectors).__name__)
    embed_timeout = float(getattr(embedder, "query_timeout", 2.0)) if embedder is not None else 2.0
    rerank_ep = getattr(getattr(reranker, "http", None), "ep", None)
    rerank_timeout = float(rerank_ep.timeout_seconds) if rerank_ep is not None else 2.0
    return Retrieval(generator, embedder, vectors, reranker, embed_timeout=embed_timeout, rerank_timeout=rerank_timeout)


def _sql_repos(db, cipher=None):
    from kristal.application.container import sql_repos
    return sql_repos(db, cipher=cipher)


def _external(plan: Plan, s: Settings, ctx: AppContext, generator: Generator) -> list:
    """这次运行用的外部记忆框架：模型和向量用 Kristal 的；多实例部署时要求共享存储。"""
    try:
        emb = ctx.retrieval.embedder if ctx.retrieval else None
        rk = ctx.retrieval.reranker if ctx.retrieval else None
        models = extra_models(s, generator, emb, shared=plan.deployment == "cluster", reranker=rk)
        default_registries(None, memory_types=memory_type_overrides(s), extra_models=models)   # 在这里校验，报错带上原因
    except ValueError as e:
        raise ConfigError(str(e)) from None
    return models


def _pipeline(plan: Plan, s: Settings, infra: Infra, ctx: AppContext, generator: Generator, db,
              external_queue: Any = None) -> tuple[PipelineRuntime, object]:
    seg = GapDurationSegmentation(gap=s.pipeline_gap_seconds, max_duration=s.pipeline_max_seconds,
                                  silence=s.pipeline_silence_seconds)
    profiles, models = default_registries(generator, seg, s.pipeline_debounce_seconds, s.pipeline_assign_delay_seconds,
                                          s.pipeline_event_debounce_seconds, s.pipeline_story_debounce_seconds,
                                          memory_type_overrides(s), _external(plan, s, ctx, generator),
                                          social_delay=s.pipeline_social_delay_seconds)
    clock = SystemClock()
    if plan.pipeline == "external":
        queue: Any = external_queue
    elif plan.pipeline == "redis":
        from kristal.infrastructure.tasks.redis import RedisTaskQueue
        queue = RedisTaskQueue(infra.redis, claim_idle_seconds=s.queue_claim_idle_seconds)
    else:
        # 两个池各一组线程：模拟 main、heavy 两组 worker，叙事慢时不挡住切段
        queue = LocalTaskQueue(clock, autostart=True, workers={"main": s.local_workers_main,
                                                               "heavy": s.local_workers_heavy})
    if plan.storage == "memory":
        from kristal.infrastructure.memory.types.life_timeline import MemoryLifeEventRepo
        from kristal.infrastructure.memory.pipeline import (
            MemoryCounter, MemoryCursorRepo, MemoryDedup, MemoryDirtyRepo, MemoryLabelRepo, MemoryLocker,
            MemoryMemoryRepo, MemoryObservationRepo, MemorySegmentAttentionRepo, MemorySegmentRepo,
        )
        from kristal.infrastructure.memory.types.social_graph import MemorySocialGraphRepo
        obs = MemoryObservationRepo()
        segs = MemorySegmentRepo(obs, ctx.items)
        repos: Any = SimpleNamespace(observations=obs, segments=segs, labels=MemoryLabelRepo(),
                                     cursors=MemoryCursorRepo(), dirty=MemoryDirtyRepo(),
                                     memories=MemoryMemoryRepo(segs, ctx.items), life_events=MemoryLifeEventRepo(),
                                     social_graph=MemorySocialGraphRepo(), attentions=MemorySegmentAttentionRepo())
        dispatcher = Dispatcher(queue, MemoryDedup(), MemoryLocker(), MemoryCounter())
    else:
        repos = _sql_repos(db, ctx.cipher)
        if plan.deployment == "cluster":
            from kristal.infrastructure.storage.redis_kv import RedisCounter, RedisDedup, RedisLocker
            r = infra.redis
            dispatcher = Dispatcher(queue, RedisDedup(r), RedisLocker(r), RedisCounter(r))
        else:   # 单机：只有一个进程（单实例租约保证），去重、锁、计数放进程内就是对的
            from kristal.infrastructure.memory.pipeline import MemoryCounter, MemoryDedup, MemoryLocker
            dispatcher = Dispatcher(queue, MemoryDedup(), MemoryLocker(), MemoryCounter())
    rt = PipelineRuntime(ctx, repos.observations, repos.segments, repos.labels, repos.cursors, repos.dirty,
                         repos.memories, dispatcher, clock, profiles, models, generator, ctx.people,
                         PipelineConfig(bulk_after_hours=s.pipeline_bulk_after_hours,
                                        correction_debounce_seconds=s.pipeline_correction_debounce_seconds,
                                        profile_delay_seconds=s.pipeline_profile_delay_seconds,
                                        interpret_delay_seconds=s.pipeline_interpret_delay_seconds,
                                        erase_recheck_seconds=s.pipeline_erase_recheck_seconds,
                                        write_soft_per_minute=s.write_soft_per_minute,
                                        write_hard_per_minute=s.write_hard_per_minute), repos.life_events,
                         repos.social_graph, repos.attentions)
    from kristal.application.graph.support import task_handlers
    from kristal.application.platform import erasure
    rt.register_handlers(task_handlers(ctx) + erasure.task_handlers(ctx))
    if isinstance(queue, LocalTaskQueue):
        queue.bind(dispatcher.handle)
    return rt, queue


def _lease(plan: Plan, s: Settings, db):
    """单机：一个库只能有一个进程在用。抢不到就拒绝启动，说明另一个进程在用、多进程要怎么配。"""
    from kristal.infrastructure.storage.mysql.standalone import SqlLease
    lease = SqlLease(db, ttl_seconds=s.lease_ttl_seconds)
    if not lease.try_acquire():
        cur = lease.current() or {}
        where = plan.db_path or "这个 MySQL 库"
        raise ConfigError(f"{where} 已经被另一个 Kristal 进程使用（{cur.get('holder', '?')}）。单机部署只能有一个进程；"
                          "要多个进程请配 MySQL + Redis（多实例部署），或者给这个进程换一个 KRISTAL_DATA_DIR")
    lease.start()
    return lease


def build_runtime(s: Settings, infra: Infra, public_url: str, *, task_queue: Any = None,
                  master_key: Any = None, field_cipher: Any = None) -> Runtime:
    plan = resolve_plan(s, infra, has_external_queue=task_queue is not None)
    db = open_database(plan, s, infra)
    lease = None
    try:
        from kristal.infrastructure.storage.catalog import bootstrap_catalog
        cipher = build_cipher(plan, s, db, master_key=master_key, field_cipher=field_cipher)
        if plan.storage == "memory":
            ctx = memory_context(public_url)
            ctx.cipher = cipher
            bootstrap_catalog(ctx)
            if s.mock_data_dir is not None:
                load_seed(ctx, s.mock_data_dir)
        else:
            if plan.deployment == "standalone":
                lease = _lease(plan, s, db)
            ctx = _sql_context(plan, s, infra, db, public_url, cipher=cipher)
            bootstrap_catalog(ctx)
            if s.seed_mock_data and s.mock_data_dir is not None and not ctx.apps.list():
                load_seed(ctx, s.mock_data_dir)
            v = _sql_repos(db, cipher=cipher)
            ctx.derived = [v.memories, v.dirty, v.cursors, v.attentions, v.labels, v.segments, v.observations,
                           v.life_events, v.social_graph]
            # 不接生产链路的进程（KRISTAL_PIPELINE=off）读记忆用的视图：和 PipelineRuntime 的读侧同名（含 user_offset）
            ctx.derived_view = SimpleNamespace(memories=v.memories, segments=v.segments, labels=v.labels,
                                               dirty=v.dirty, observations=v.observations, cursors=v.cursors,
                                               life_events=v.life_events, social_graph=v.social_graph,
                                               attentions=v.attentions,
                                               user_offset=lambda d, u: v.segments.latest_offset(d, u, timeutil.now())
                                               or timeutil.DEFAULT_OFFSET)
        # 启动预检（web、worker 与嵌入式 Kristal SDK 同源）：一次性强校验全部 6 大 [* 必填] 模型模块，任一缺失汇总报错拒绝启动
        from kristal.infrastructure.observation.file_unpacker import XbergFileUnpacker
        llm = build_llm_preflight(s, declared_stages(s.recognition_enabled, s.interpretation_enabled,
                                                     memory_type_overrides(s), extra_models(s)))
        generator = llm.generator
        ctx.decision = llm.decision
        ctx.media_describer = llm.media_describer
        ctx.media_analyzer = llm.media_analyzer
        ctx.file_unpacker = XbergFileUnpacker()
        ctx.retrieval = build_retrieval(plan, s, infra, generator, db,
                                        embedder=llm.embedder, reranker=llm.reranker)
        _recognition(plan, s, infra, ctx, generator)
        rt, queue = (None, None)
        if plan.pipeline != "off":
            rt, queue = _pipeline(plan, s, infra, ctx, generator, db, external_queue=task_queue)
    except BaseException:
        if lease is not None:
            lease.release()
        raise
    logger.info("运行时已组装 {} llm={}", plan.describe(), s.llm_provider)
    models = rt.models if rt else default_registries(None, memory_types=memory_type_overrides(s),
                                                     extra_models=_external(plan, s, ctx, generator))[1]
    if ctx.derived_view is not None:
        ctx.derived_view.models = models
    return Runtime(assemble(ctx, models), rt, queue, plan, db, lease)
