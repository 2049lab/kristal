"""配置：全部来自环境变量（前缀 KRISTAL_）或项目根目录的 .env，不在代码里写密钥。"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    """服务配置。基础设施各段留空即不启用，服务退回内存 mock 照常可用（本地开发、单测都不需要连基建）。

    密码、密钥用 SecretStr：打印、日志、异常里只显示 ******。
    """

    model_config = SettingsConfigDict(env_prefix="KRISTAL_", env_file=PROJECT_ROOT / ".env", extra="ignore")

    host: str = "127.0.0.1"
    port: int = 8000
    web_workers: int = 1     # web 的进程数：服务无状态，每个进程各自建连接池；单进程的读吞吐约 45 次/秒（SIT 实测），按 CPU 核数调大【初值】
    # 全部路径挂在这个前缀下（docs/api.md §1.2），网关按它转发；签名的 PATH 也包含它
    base_path: str = "/api/mem"
    auth_mode: Literal["relaxed", "strict"] = "relaxed"
    admin_token: str = ""
    timestamp_skew_seconds: int = 300
    log_dir: Path = PROJECT_ROOT / "logs"
    log_level: str = "INFO"
    log_line_max_chars: int = 16000  # 一条日志的数据超过它拆成多行、不截断（docs/internals/observability.md §2.2）【初值】
    # —— langfuse（大模型调用日志，docs/internals/observability.md §3）：公钥和私钥都有才启用 ——
    langfuse_public_key: str = ""
    langfuse_secret_key: SecretStr = SecretStr("")
    langfuse_secret_key_kms_key_id: str = ""   # 线上不放明文私钥时配 KMS 引用
    langfuse_host: str = "https://xray-langfuse.devops.xiaohongshu.com/langfuse-microapp"
    langfuse_environment: str = ""             # 留空取 XHS_ENV，都没有时 local
    langfuse_release: str = ""
    mock_data_dir: Path | None = PROJECT_ROOT / "mock_data"  # None：不加载 mock 数据（共享存储下的脚本）
    public_base_url: str = "http://127.0.0.1:8000"  # 对外的 scheme://host[:port]，不含 base_path

    # —— MySQL（RedHub）：host 留空 = 不启用 ——
    mysql_host: str = ""
    mysql_port: int = 3306
    mysql_user: str = ""
    mysql_password: SecretStr = SecretStr("")
    mysql_database: str = ""
    mysql_table_prefix: str = "mem_"
    mysql_pool_size: int = 20      # 一个进程一个池：接口线程和消费线程共用（消费线程多在等模型，不长期占连接）【初值】
    mysql_max_overflow: int = 20

    # —— Redis（公司 corvus，经 redinfra 服务发现）：集群名留空 = 不启用 ——
    # 服务身份和发现地址用平台注入的 XHS_ENV / XHS_SERVICE / XHS_REGION / XHS_ZONE / EDS_HTTP_HOST（不带前缀），
    # 本地开发写在 .env 里，启动时导出到进程环境（见 starter/infra.py）
    redis_cluster: str = ""

    # —— ROS（公司对象存储，S3 协议；和 personal-context-apps 同桶、同凭证）：bucket 留空 = 不启用 ——
    ros_bucket: str = ""
    ros_endpoint: str = ""             # 服务端读写、ffmpeg 和模型读用的内网域名
    ros_public_endpoint: str = ""      # 签给调用方的上传、下载地址用的外网域名；留空 = 同 ros_endpoint
    ros_region: str = "ros-cn-sh"
    ros_addressing: Literal["virtual", "path"] = "virtual"   # virtual：<bucket>.<endpoint>；path：<endpoint>/<bucket>
    ros_prefix: str = ""               # 本服务的对象 key 前缀（受保护：不许登记成外部对象），和同桶的其他业务隔离
    # 凭证：明文优先（本地 .env）；没有明文时按 KMS 引用读（线上），两项都空时走 boto3 默认凭证链
    ros_access_key: SecretStr = SecretStr("")
    ros_secret_key: SecretStr = SecretStr("")
    ros_access_key_kms_key_id: str = ""
    ros_secret_key_kms_key_id: str = ""
    ros_credentials_kms_alias: str = ""   # HCMP 托管的 AK 别名：一个 KMS 值是 JSON（AK + SK），和上面两项二选一
    ros_url_expires_seconds: int = 900

    # —— 消息队列（公司 Events / Pulsar）：实时车道 topic 留空 = 不启用 ——
    # 服务发现用平台注入的 APPID / XHS_ENV / XHS_REGION / XHS_ZONE（不带前缀），本地写在 .env
    mq_topic_rt: str = ""
    mq_topic_bulk: str = ""
    mq_group_rt: str = ""
    mq_group_bulk: str = ""
    # 耗时任务池（T4 等调大模型的任务，internals/pipeline.md §2）；留空 = 这些任务退回 rt / bulk
    mq_topic_heavy_rt: str = ""
    mq_topic_heavy_bulk: str = ""
    mq_group_heavy_rt: str = ""
    mq_group_heavy_bulk: str = ""

    # —— Milvus：uri 留空 = 不启用；集合按需创建，名字带前缀 ——
    # 业务数据放哪：memory（进程内，单副本联调 / 单测）/ mysql（MySQL + Redis，可多副本）
    storage: str = "memory"
    # 生产链路：off（不接入，segmenting = skipped）/ local（进程内队列，后台线程执行）/ mq（消息队列 + kristal-worker）
    pipeline: str = "off"
    pipeline_gap_seconds: float = 300        # 切段：相邻单元间隔超过它硬切【初值】
    pipeline_max_seconds: float = 900        # 切段：一段的目标时长【初值】
    pipeline_silence_seconds: float = 600    # 切段：素材线静默多久尾部才闭合【初值】
    pipeline_debounce_seconds: float = 60    # 记忆重建防抖【初值】
    pipeline_bulk_after_hours: float = 24    # 车道分界：最新内容的发生时间距今超过它走批量车道，否则走实时车道【初值】
    pipeline_profile_delay_seconds: float = 600      # 日叙事写完多久再补写画像（同一天多次重写只写一次）【初值】
    pipeline_interpret_delay_seconds: float = 1800   # 画像写成多久再写解读（期间画像的多次更新只解读一次）【初值】
    pipeline_correction_debounce_seconds: float = 120  # 人物订正后的回刷按原文防抖（多次订正只重新生成一次）【初值】
    # 写入背压（concepts §6.9）：同一用户每分钟写入条数。超过软上限照常保存、后续处理走批量车道；超过硬上限返回 429。0 = 不启用
    write_soft_per_minute: int = 200
    write_hard_per_minute: int = 5000
    # 这个 kristal-worker 消费哪些队列：rt / bulk / heavy-rt / heavy-bulk，逗号分隔；留空 = 已配置 topic 的全部
    # 进程里要不要起 worker（消费任务 + 巡检）：PIPELINE=mq 时默认开，一个服务一个进程；只想对外提供接口时关掉
    worker_enabled: bool = True
    worker_lanes: str = ""
    worker_concurrency_rt: int = 4           # 实时车道的并发（每个 kristal-worker，SDK 每个并发是一个子进程）
    worker_concurrency_bulk: int = 2         # 批量车道的并发（存量导入、补传、巡检补发、重新生成）
    worker_concurrency_heavy_rt: int = 16    # 耗时任务池实时车道的并发（主要在等模型）【初值】
    worker_concurrency_heavy_bulk: int = 4   # 耗时任务池批量车道的并发【初值】

    # 生成模型（docs/internals/llm.md）：mock（确定性，不调外部）/ config（按模型配置文件，每个阶段用哪个模型）
    llm_provider: str = "mock"
    # 模型配置文件：留空用随代码提交的 starter/llm.json。文件里的密钥只写环境变量名（api_key_env），值从进程环境或 .env 读
    llm_config: str = ""

    milvus_uri: str = ""
    milvus_user: str = ""
    milvus_password: SecretStr = SecretStr("")
    milvus_collection_prefix: str = "mem_"

    @field_validator("base_path")
    @classmethod
    def _normalize_base_path(cls, v: str) -> str:
        v = v.strip().strip("/")
        return f"/{v}" if v else ""
