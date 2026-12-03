"""基础设施连接的集合：未配置的组件为 None，调用方据此判断能力是否可用。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .milvus import Milvus
from .mysql import MySQL
from .redis import Redis
from .s3 import S3


@dataclass
class Infra:
    mysql: MySQL | None = None
    redis: Redis | Any | None = None
    s3: S3 | None = None
    milvus: Milvus | None = None

    def enabled(self) -> dict[str, bool]:
        return {"mysql": self.mysql is not None, "redis": self.redis is not None,
                "s3": self.s3 is not None, "milvus": self.milvus is not None}

    def close(self) -> None:
        for c in (self.mysql, self.redis, self.s3, self.milvus):
            if c is not None and hasattr(c, "close"):
                c.close()
