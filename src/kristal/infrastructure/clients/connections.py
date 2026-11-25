"""基础设施连接的集合：未配置的组件为 None，调用方据此判断能力是否可用。"""

from __future__ import annotations

from dataclasses import dataclass

from .milvus import Milvus
from .mq import MQ
from .mysql import MySQL
from .redis import Redis
from .ros import ROS


@dataclass
class Infra:
    mysql: MySQL | None = None
    redis: Redis | None = None
    ros: ROS | None = None
    milvus: Milvus | None = None
    mq: MQ | None = None

    def enabled(self) -> dict[str, bool]:
        return {"mysql": self.mysql is not None, "redis": self.redis is not None,
                "ros": self.ros is not None, "milvus": self.milvus is not None, "mq": self.mq is not None}

    def close(self) -> None:
        for c in (self.mysql, self.redis, self.ros, self.milvus, self.mq):
            if c is not None and hasattr(c, "close"):
                c.close()
