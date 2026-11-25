"""读密钥：明文配置优先（本地 .env、平台 secrets），没有就按 KMS 引用用公司的 redkms 读（线上无明文的目标态）。

做法照 personos（personos/config.py 的 get_secret）：
- 懒导 redkms：走明文的部署不触 KMS；
- redkms 底层的 pyapollo 默认把缓存目录建在 site-packages 里，容器非 root 写不了：import 前把缓存重定向到可写目录；
- 只记来源、长度和 sha256 前 8 位，排查“拿到的是不是那一份”时用，绝不记明文。
redkms 读 KMS 用的是平台注入的应用身份（XHS_ENV 等），本服务要在 KMS 上被授权读这些密钥。
"""

from __future__ import annotations

import hashlib
import os
from functools import cache

from loguru import logger


def _apollo_cache_writable() -> None:
    try:
        from pyapollo import apollo_client as ac
    except Exception:  # noqa: BLE001  没装 pyapollo：不用改
        return
    if getattr(ac.ApolloClient, "_mem_server_patched", False):
        return
    cache_dir = os.environ.get("MEM_SERVER_APOLLO_CACHE", "/tmp/mem-server-apollo-config")
    orig = ac.ApolloClient.__init__

    def init(self, *a, **kw):
        kw.setdefault("cache_file_path", cache_dir)
        orig(self, *a, **kw)

    ac.ApolloClient.__init__ = init
    ac.ApolloClient._mem_server_patched = True


@cache
def kms_secret(key_id: str) -> str:
    _apollo_cache_writable()
    from redkms import get_secret_value
    value = get_secret_value(key_id)
    if not value:
        raise RuntimeError(f"KMS 没有返回密钥：{key_id}")
    return value


_AK_FIELDS = ("accessKeyId", "AccessKeyId", "access_key_id", "accessKey", "access_key", "ak", "AK", "secretId", "SecretId")
_SK_FIELDS = ("accessKeySecret", "AccessKeySecret", "access_key_secret", "secretAccessKey", "SecretAccessKey",
              "secret_access_key", "secretKey", "secret_key", "sk", "SK")


def key_pair(name: str, kms_alias: str) -> tuple[str, str]:
    """HCMP 托管到 KMS 的 AK：一个别名，值是 JSON（{"accessKeyId": …, "accessKeySecret": …} 一类写法）。
    字段名按常见的几种写法找；不是 JSON 或缺字段时报错，错误里不带内容。"""
    import json
    raw = secret(name, "", kms_alias)
    try:
        data = json.loads(raw)
    except ValueError:
        raise RuntimeError(f"密钥 {name}（KMS {kms_alias}）不是 JSON；它是单个值时用 AK、SK 两个 KMS 引用") from None
    pick = lambda fields: next((str(data[f]) for f in fields if isinstance(data, dict) and data.get(f)), "")  # noqa: E731
    ak, sk = pick(_AK_FIELDS), pick(_SK_FIELDS)
    if not ak or not sk:
        keys = sorted(data) if isinstance(data, dict) else type(data).__name__
        raise RuntimeError(f"密钥 {name}（KMS {kms_alias}）里找不到 AK / SK，字段有：{keys}")
    return ak, sk


def secret(name: str, plain: str, kms_key_id: str = "") -> str:
    """name 只用于日志。plain 有值就用它；否则有 KMS 引用就读 KMS；都没有返回空串（调用方决定是否必需）。"""
    if plain:
        source, value = "plain", plain
    elif kms_key_id:
        try:
            value = kms_secret(kms_key_id)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"密钥 {name} 从 KMS（{kms_key_id}）读取失败：{type(e).__name__}") from None
        source = f"KMS({kms_key_id}, XHS_ENV={os.environ.get('XHS_ENV', '-')})"
    else:
        return ""
    logger.info("密钥 {} 来源={} len={} sha256[:8]={}", name, source, len(value),
                hashlib.sha256(value.encode()).hexdigest()[:8])
    return value
