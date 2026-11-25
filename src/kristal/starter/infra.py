"""把配置组装成基础设施连接（infrastructure/clients/connections.Infra）。各组件懒加载，这里不触网。"""

from __future__ import annotations

from kristal.infrastructure.clients.connections import Infra
from kristal.infrastructure.clients.milvus import Milvus
from kristal.infrastructure.clients.mq import MQ
from kristal.infrastructure.clients.mysql import MySQL
from kristal.infrastructure.clients.redis import Redis
from kristal.infrastructure.clients.ros import ROS

from .config import Settings


def build_infra(s: Settings) -> Infra:
    infra = Infra()
    if s.mysql_host:
        infra.mysql = MySQL(host=s.mysql_host, port=s.mysql_port, user=s.mysql_user,
                            password=s.mysql_password.get_secret_value(), database=s.mysql_database,
                            table_prefix=s.mysql_table_prefix, pool_size=s.mysql_pool_size,
                            max_overflow=s.mysql_max_overflow)
    if s.redis_url:
        infra.redis = Redis(url=s.redis_url, prefix=s.redis_prefix, cluster=s.redis_cluster)
    if s.ros_bucket:
        ak, sk = s.ros_access_key.get_secret_value(), s.ros_secret_key.get_secret_value()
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
