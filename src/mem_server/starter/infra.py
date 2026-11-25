"""把配置组装成基础设施连接（infrastructure/clients/connections.Infra）。各组件懒加载，这里不触网。"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values

from mem_server.infrastructure.clients.connections import Infra
from mem_server.infrastructure.clients.milvus import Milvus
from mem_server.infrastructure.clients.mq import MQ
from mem_server.infrastructure.clients.mysql import MySQL
from mem_server.infrastructure.clients.redis import Redis
from mem_server.infrastructure.clients.ros import ROS

from .config import PROJECT_ROOT, Settings
from .log_setup import restore_after_redinfra
from .secrets import key_pair, secret

# 公司 SDK（redinfra、Events、redkms）直接读这些不带前缀的进程环境变量；线上由平台注入，本地开发写在 .env 里
PLATFORM_ENV_PREFIXES = ("XHS_", "EDS_", "APPID", "NAMESPACE", "SERVICE_ENV_TAG", "events_", "COUNTRY", "SEC_ID",
                         "NEW_SEC_ID", "KMS_", "PRO_META")


def export_platform_env(env_file: Path = PROJECT_ROOT / ".env") -> list[str]:
    """把 .env 里的平台变量导出到进程环境（已存在的不覆盖，平台注入优先）。只导平台变量，
    MEM_SERVER_* 仍只经 Settings 读取，免得污染进程环境、影响单测里显式构造的 Settings。"""
    if not env_file.exists():
        return []
    exported = []
    for k, v in dotenv_values(env_file).items():
        if k.startswith(PLATFORM_ENV_PREFIXES) and v and k not in os.environ:
            os.environ[k] = v
            exported.append(k)
    return exported


def build_infra(s: Settings) -> Infra:
    infra = Infra()
    if s.mysql_host:
        infra.mysql = MySQL(host=s.mysql_host, port=s.mysql_port, user=s.mysql_user,
                            password=s.mysql_password.get_secret_value(), database=s.mysql_database,
                            table_prefix=s.mysql_table_prefix, pool_size=s.mysql_pool_size,
                            max_overflow=s.mysql_max_overflow)
    if s.redis_cluster:
        infra.redis = Redis(cluster=s.redis_cluster,
                            on_first_connect=lambda: restore_after_redinfra(s.log_dir, s.log_level))
    if s.ros_bucket:
        if bool(s.ros_access_key_kms_key_id) != bool(s.ros_secret_key_kms_key_id):
            raise ValueError("ROS 的两个 KMS 凭证引用要么都配、要么都不配")
        if s.ros_credentials_kms_alias and s.ros_access_key_kms_key_id:
            raise ValueError("ROS 的 KMS 凭证：别名（JSON）和 AK、SK 两个引用只能配一种")
        plain = (s.ros_access_key.get_secret_value(), s.ros_secret_key.get_secret_value())
        if all(plain) or not s.ros_credentials_kms_alias:   # 明文优先；其次 AK、SK 两个 KMS 引用
            ak = secret("ROS_ACCESS_KEY", plain[0], s.ros_access_key_kms_key_id)
            sk = secret("ROS_SECRET_KEY", plain[1], s.ros_secret_key_kms_key_id)
        else:                                              # HCMP 托管的别名：一个 JSON 里有 AK 和 SK
            ak, sk = key_pair("ROS_CREDENTIALS", s.ros_credentials_kms_alias)
        infra.ros = ROS(access_key=ak, secret_key=sk,
                        bucket=s.ros_bucket, endpoint=s.ros_endpoint, public_endpoint=s.ros_public_endpoint,
                        region=s.ros_region, addressing=s.ros_addressing, prefix=s.ros_prefix,
                        url_expires_seconds=s.ros_url_expires_seconds)
    if s.mq_topic_rt:
        infra.mq = MQ(topics={"rt": s.mq_topic_rt, "bulk": s.mq_topic_bulk, "heavy-rt": s.mq_topic_heavy_rt,
                              "heavy-bulk": s.mq_topic_heavy_bulk},
                      groups={"rt": s.mq_group_rt, "bulk": s.mq_group_bulk, "heavy-rt": s.mq_group_heavy_rt,
                              "heavy-bulk": s.mq_group_heavy_bulk})
    if s.milvus_uri:
        infra.milvus = Milvus(uri=s.milvus_uri, user=s.milvus_user, password=s.milvus_password.get_secret_value(),
                              collection_prefix=s.milvus_collection_prefix)
    return infra
