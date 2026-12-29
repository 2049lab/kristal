"""配置（docs/internals/infrastructure.md、README · Configuration）：同一套字段，按先后取第一个给了值的来源——
构造参数（库调用时传入）> 环境变量 KRISTAL_*（也读 .env）> 主配置文件 kristal.toml > 默认值。不在代码里写密钥。

主配置文件：KRISTAL_CONFIG 指定的路径，否则当前目录的 kristal.toml（没有就不读）。顶层的键就是下面的字段名（小写、不带前缀）；
模型配置写在同一个文件的 [models.*]、[stages]、[embedding]、[rerank] 几张表里（starter/runtime.py 读）。
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import Any, Literal

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict, TomlConfigSettingsSource

PROJECT_ROOT = Path(__file__).resolve().parents[3]
CONFIG_ENV = "KRISTAL_CONFIG"


def config_path() -> Path | None:
    """主配置文件：KRISTAL_CONFIG 指定的（指定了却不存在 → 报错，免得配置悄悄没生效），否则当前目录的 kristal.toml。"""
    explicit = (os.environ.get(CONFIG_ENV) or dotenv_values(PROJECT_ROOT / ".env").get(CONFIG_ENV) or "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"{CONFIG_ENV} 指向的配置文件不存在：{p}")
        return p
    p = Path.cwd() / "kristal.toml"
    return p if p.is_file() else None


def read_toml(path: Path) -> dict[str, Any]:
    with open(path, "rb") as f:
        return tomllib.load(f)


class MemoryTypeConfig(BaseModel):
    """部署级的记忆类型配置（kristal.toml 的 [memory_types.<名字>]，concepts · 记忆类型的路由与按需关注）。"""

    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None             # 不写：按类型的默认（自建默认启用，外部记忆框架默认不启用）
    sources: list[str] | None = None        # 硬边界覆盖，如 ["conversation/*"]；不写用类型的默认值（内置默认 ["*/*"]）
    lens_enabled: bool | None = None        # 是否开启认知透镜 JEV 分档（默认 true）
    title: str | None = None                # 可选：覆盖切面中文标题
    what: str | None = None                 # 可选：覆盖切面定位说明
    purpose: str | None = None              # 可选：覆盖切面用途
    focus: list[Any] | None = None          # 可选：覆盖关注维度列表
    ignore: list[str] | None = None         # 可选：覆盖明确忽略项列表
    criteria_full: str | None = None        # 可选：覆盖 full 档标准
    criteria_index: str | None = None       # 可选：覆盖 index 档标准
    criteria_none: str | None = None        # 可选：覆盖 none 档标准
    options: dict[str, Any] = {}            # 类型自己的配置项（外部记忆框架的连接、模型等），由类型自己校验


class Settings(BaseSettings):
    """服务配置。基础设施各段留空即不启用，服务退回内存 mock 照常可用（本地开发、单测都不需要连基建）。

    密码、密钥用 SecretStr：打印、日志、异常里只显示 ******。
    """

    model_config = SettingsConfigDict(env_prefix="KRISTAL_", env_file=PROJECT_ROOT / ".env", extra="ignore")

    @classmethod
    def settings_customise_sources(cls, settings_cls: type[BaseSettings], init_settings: PydanticBaseSettingsSource,
                                   env_settings: PydanticBaseSettingsSource, dotenv_settings: PydanticBaseSettingsSource,
                                   file_secret_settings: PydanticBaseSettingsSource):
        path = settings_cls.model_config.get("toml_file") or config_path()
        toml = (TomlConfigSettingsSource(settings_cls, toml_file=path),) if path else ()
        return (init_settings, env_settings, dotenv_settings, *toml, file_secret_settings)

    host: str = "127.0.0.1"
    port: int = 8000
    web_workers: int = 1     # web 的进程数：服务无状态，每个进程各自建连接池；单机部署只能是 1；多实例部署按 CPU 核数调大【初值】
    # 全部路径挂在这个前缀下（docs/api.md §1.2），网关按它转发；签名的 PATH 也包含它
    base_path: str = ""
    # strict：每个请求都要 AK/SK 签名（docs/api.md §1.1），管理接口要配置 admin_token；
    # relaxed：只认 AK、不验签，管理凭证留空时任意非空值都放行，只用于本地开发和测试
    auth_mode: Literal["relaxed", "strict"] = "strict"
    admin_token: str = ""
    user_deletion_apps: list[str] = []  # 允许调用 POST /v1/users:delete 委托注销用户的 app_id 白名单（仅 strict 生效）
    trace_header: str = "X-Trace-Id"    # 请求头与响应头里的链路 ID 名
    trace_field: str = "trace_id"       # 响应 JSON 信封里的链路 ID 字段名
    timestamp_skew_seconds: int = 300
    log_dir: Path = PROJECT_ROOT / "logs"
    log_level: str = "INFO"
    log_line_max_chars: int = 16000  # 一条日志的数据超过它拆成多行、不截断（docs/internals/observability.md §2.2）【初值】
    log_json: bool = False           # stderr 每行一条 JSON（容器里交给日志采集）
    privacy_mode: Literal["off", "redact"] = "off"   # redact：日志与 Langfuse 脱敏用户正文，仅保留结构化元数据与长度
    debug_allowlist_users: list[str] = []            # 隐私模式下保留明文日志与 Langfuse 的测试用户列表（domain:user_id 或 user_id）
    encryption_key: SecretStr = SecretStr("")        # 可选本地 32 字节主密钥（64 位 hex 或 Base64），启用存储层一户一密信封加密
    encryption_cache_ttl_seconds: float = Field(600.0, gt=0)
    encryption_cache_max_users: int = Field(10000, ge=1)
    # —— langfuse（大模型调用日志，docs/internals/observability.md §3）：公钥和私钥都有才启用 ——
    langfuse_public_key: str = ""
    langfuse_secret_key: SecretStr = SecretStr("")
    langfuse_host: str = ""                    # 留空用 langfuse SDK 的默认地址（Langfuse Cloud）
    langfuse_environment: str = ""             # 留空为 local
    langfuse_release: str = ""
    mock_data_dir: Path | None = None  # 示例数据目录（测试用 tests/fixtures/mock_data）：内存存储启动时加载；None：不加载
    seed_mock_data: bool = False   # 数据库（SQLite / MySQL）是空的时把 mock 数据写进去：演示、端到端测试用，别对真实数据开
    public_base_url: str = "http://127.0.0.1:8000"  # 对外的 scheme://host[:port]，不含 base_path

    # —— MySQL：host 留空 = 不启用 ——
    mysql_host: str = ""
    mysql_port: int = 3306
    mysql_user: str = ""
    mysql_password: SecretStr = SecretStr("")
    mysql_database: str = ""
    mysql_table_prefix: str = "kristal_"
    mysql_pool_size: int = 20      # 一个进程一个池：接口线程和消费线程共用（消费线程多在等模型，不长期占连接）【初值】
    mysql_max_overflow: int = 20

    # —— Redis：地址留空 = 不启用 ——
    redis_url: str = ""                # redis://[:密码@]主机:端口/库，TLS 用 rediss://
    redis_cluster: bool = False        # Redis Cluster 模式
    redis_prefix: str = "kristal"      # 所有 key 的前缀：多个部署共用一个 Redis 时用它隔离

    # —— S3 兼容的对象存储（AWS S3、MinIO 等）：bucket 留空 = 不启用 ——
    s3_bucket: str = ""
    s3_endpoint: str = ""             # 服务端读写、ffmpeg 和模型读用的内网域名
    s3_public_endpoint: str = ""      # 签给调用方的上传、下载地址用的外网域名；留空 = 同 s3_endpoint
    s3_region: str = "us-east-1"
    s3_addressing: Literal["virtual", "path"] = "virtual"   # virtual：<bucket>.<endpoint>；path：<endpoint>/<bucket>
    s3_prefix: str = ""               # 本服务的对象 key 前缀（受保护：不许登记成外部对象），和同桶的其他业务隔离
    # 凭证：两项都空时走 boto3 默认凭证链（环境变量、实例角色等）
    s3_access_key: SecretStr = SecretStr("")
    s3_secret_key: SecretStr = SecretStr("")
    s3_url_expires_seconds: int = 900

    # —— Milvus：uri 留空 = 不启用；集合按需创建，名字带前缀 ——
    # 业务数据放哪：auto（配了 MySQL 用 MySQL，否则 SQLite）/ sqlite / mysql / memory（进程内，单测、演示，不持久）
    storage: str = "auto"
    # 生产链路：auto（多实例用 redis，否则 local）/ off（不接入，segmenting = skipped）/ local（进程内队列）/ redis（Redis Streams）
    pipeline: str = "auto"
    # 单机部署的数据目录：SQLite 文件、没配 S3 时的文件内容都在这里
    data_dir: Path = Path("~/.kristal")
    sqlite_path: str = ""          # 留空 = {data_dir}/kristal.db
    db_auto_schema: bool = True    # 启动时自动建表（CREATE TABLE IF NOT EXISTS，已有的表不动）
    lease_ttl_seconds: float = 30  # 单实例租约：持有进程每 1/3 时间续一次，进程没了这么久之后别的进程才能接管【初值】
    local_workers_main: int = 2    # 进程内队列的线程数：切段、理解这类快任务【初值】
    # 写叙事、事件、汇总、画像这类调大模型的慢任务：几乎都在等模型，多开几个线程让不同的日子、事件并行写；
    # 同一个对象的互斥靠分发层的锁，每个模型的并发上限在模型配置里（concurrency）【初值】
    local_workers_heavy: int = 4
    # redis 队列：处理它的进程没了、超过这么久没确认的任务重新入队；要大于最长的任务时长（T4 可达十几分钟）【初值】
    queue_claim_idle_seconds: float = 1800
    pipeline_gap_seconds: float = 300        # 切段：相邻单元间隔超过它硬切【初值】
    pipeline_max_seconds: float = 900        # 切段：一段的目标时长【初值】
    pipeline_silence_seconds: float = 600    # 切段：素材线静默多久尾部才闭合【初值】
    pipeline_debounce_seconds: float = 1800  # 记忆重建防抖（各记忆类型跨素材线合并窗口，默认 30 分钟）【初值】
    # 人生叙事的几个延迟，留空按防抖推算（归事件 1 倍、重写梗概 1/6 倍、重写事件叙事 6 倍）
    pipeline_assign_delay_seconds: float | None = None
    pipeline_event_debounce_seconds: float | None = None
    pipeline_story_debounce_seconds: float | None = None
    pipeline_social_delay_seconds: float | None = None
    pipeline_bulk_after_hours: float = 24    # 车道分界：最新内容的发生时间距今超过它走批量车道，否则走实时车道【初值】
    pipeline_profile_delay_seconds: float = 600      # 日叙事写完多久再补写画像（同一天多次重写只写一次）【初值】
    pipeline_interpret_delay_seconds: float = 1800   # 画像写成多久再写解读（期间画像的多次更新只解读一次）【初值】
    pipeline_erase_recheck_seconds: float = 600      # 注销后多久复查一遍，删掉在途任务写回的派生数据【初值】
    pipeline_correction_debounce_seconds: float = 120  # 人物订正后的回刷按原文防抖（多次订正只重新生成一次）【初值】
    # 写入背压（concepts §6.9）：同一用户每分钟写入条数。超过软上限照常保存、后续处理走批量车道；超过硬上限返回 429。0 = 不启用
    write_soft_per_minute: int = 200
    write_hard_per_minute: int = 5000
    # 进程里要不要起 worker（消费任务 + 巡检）：PIPELINE=redis 时默认开，一个服务一个进程；只想对外提供接口时关掉
    # 这个进程消费哪些队列：rt / bulk / heavy-rt / heavy-bulk，逗号分隔；留空 = 全部
    worker_enabled: bool = True
    worker_lanes: str = ""
    worker_concurrency_rt: int = 4           # 实时车道的并发（每个进程，每个并发一个线程）
    worker_concurrency_bulk: int = 2         # 批量车道的并发（存量导入、补传、巡检补发、重新生成）
    worker_concurrency_heavy_rt: int = 16    # 耗时任务池实时车道的并发（主要在等模型）【初值】
    worker_concurrency_heavy_bulk: int = 4   # 耗时任务池批量车道的并发【初值】

    # 可选能力（默认关）：身份比对（多模态模型 + ffmpeg，docs/api.md §8 身份比对）、画像的第二层解读（concepts §8.8）
    recognition_enabled: bool = False
    interpretation_enabled: bool = False
    # 人生来信的频控（concepts §8.8），0 = 不限制；不满足时跳过，等画像下次更新，不补写
    letter_first_min_hours: float = Field(0, ge=0)      # 用户第一次出现满多少小时才写第一封
    letter_min_interval_hours: float = Field(0, ge=0)   # 距上一封写成至少多少小时

    # 生成模型（docs/internals/llm.md）：auto（有模型配置就用，没有启动报错并说明怎么配）/ config / mock（确定性，不调外部）
    llm_provider: str = "auto"
    # 库调用时传进来的：主配置文件（代替 KRISTAL_CONFIG）、直接给的模型配置（models / stages / embedding / rerank）
    config_file: str = ""
    models_config: dict[str, Any] | None = None
    # 启用哪些记忆类型、各自消费哪些素材（[memory_types.<名字>]）；不写时全部启用、按类型自己的声明
    memory_types: dict[str, MemoryTypeConfig] = {}
    # 单独的模型配置文件（.toml 或 .json，内容是 models / stages / embedding / rerank）；留空读主配置文件里的这几张表，
    # 都没有而设置了 OPENAI_API_KEY 时用 OpenAI 的默认配置。密钥只写环境变量名（api_key_env），值从进程环境或 .env 读
    llm_config: str = ""
    # 只设置了 OPENAI_API_KEY 时用的模型（OPENAI_BASE_URL 可换成任何 OpenAI 兼容的地址）
    openai_model: str = "gpt-4o-mini"
    openai_embedding_model: str = "text-embedding-3-small"
    openai_embedding_dimensions: int = 1536

    milvus_uri: str = ""
    milvus_user: str = ""
    milvus_password: SecretStr = SecretStr("")
    milvus_collection_prefix: str = "kristal_"

    @property
    def data_path(self) -> Path:
        return self.data_dir.expanduser()

    @property
    def sqlite_file(self) -> Path:
        return Path(self.sqlite_path).expanduser() if self.sqlite_path else self.data_path / "kristal.db"

    @property
    def files_dir(self) -> Path:
        return self.data_path / "files"

    @field_validator("base_path")
    @classmethod
    def _normalize_base_path(cls, v: str) -> str:
        v = v.strip().strip("/")
        return f"/{v}" if v else ""

    @field_validator("trace_header")
    @classmethod
    def _validate_trace_header(cls, v: str) -> str:
        v = v.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", v):
            raise ValueError("trace_header 只能由字母、数字、下划线和连字符组成（1–64 字符）")
        return v

    @field_validator("trace_field")
    @classmethod
    def _validate_trace_field(cls, v: str) -> str:
        v = v.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", v):
            raise ValueError("trace_field 必须是合法 JSON 标识符（字母或下划线开头，1–64 字符）")
        return v


def settings_from(config_file: str | Path | None = None, **values: Any) -> Settings:
    """库调用：指定主配置文件（不走 KRISTAL_CONFIG）+ 构造参数。优先级不变：参数 > 环境变量 > 配置文件 > 默认值。"""
    if not config_file:
        return Settings(**values)
    path = Path(config_file).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"配置文件不存在：{path}")
    cls = type("Settings", (Settings,), {"model_config": {**Settings.model_config, "toml_file": path}})
    return cls(config_file=str(path), **values)
