"""把配置组装成基础设施连接（infrastructure/clients/connections.Infra）。各组件懒加载，这里不触网。"""

from __future__ import annotations

from kristal.infrastructure.clients.connections import Infra
from kristal.infrastructure.clients.milvus import Milvus
from kristal.infrastructure.clients.mysql import MySQL
from kristal.infrastructure.clients.redis import Redis
from kristal.infrastructure.clients.s3 import S3

from .config import Settings


def build_infra(s: Settings) -> Infra:
    infra = Infra()
    if s.mysql_host:
        infra.mysql = MySQL(host=s.mysql_host, port=s.mysql_port, user=s.mysql_user,
                            password=s.mysql_password.get_secret_value(), database=s.mysql_database,
                            table_prefix=s.mysql_table_prefix, pool_size=s.mysql_pool_size,
                            max_overflow=s.mysql_max_overflow)
    if s.redis_url:
        workers = (s.worker_concurrency_rt + s.worker_concurrency_bulk
                   + s.worker_concurrency_heavy_rt + s.worker_concurrency_heavy_bulk) if s.worker_enabled else 0
        infra.redis = Redis(url=s.redis_url, prefix=s.redis_prefix, cluster=s.redis_cluster,
                            max_connections=max(128, workers * 3 + 64))
    if s.s3_bucket:
        ak, sk = s.s3_access_key.get_secret_value(), s.s3_secret_key.get_secret_value()
        infra.s3 = S3(access_key=ak, secret_key=sk,
                        bucket=s.s3_bucket, endpoint=s.s3_endpoint, public_endpoint=s.s3_public_endpoint,
                        region=s.s3_region, addressing=s.s3_addressing, prefix=s.s3_prefix,
                        url_expires_seconds=s.s3_url_expires_seconds)
    if s.milvus_uri:
        infra.milvus = Milvus(uri=s.milvus_uri, user=s.milvus_user, password=s.milvus_password.get_secret_value(),
                              collection_prefix=s.milvus_collection_prefix)
    return infra
