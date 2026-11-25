"""ROS（公司对象存储，S3 协议）连接层：服务端读写对象，以及给调用方签上传、下载地址（docs/api.md §3）。

和 personal-context-apps 的 personalcontext 后端用同一个桶、同一套凭证、同一种接法（boto3 的 S3 接口、SigV4）。

- 懒加载：构造不触网；签名 URL 是本地计算，不发请求。
- 两个域名：endpoint 给服务端自己读写、给 ffmpeg 读（内网域名）；public_endpoint 签给调用方的上传、下载地址，
  以及给模型服务读的地址（MAAS 访问不到 ROS 内网域名）。留空则同 endpoint。
- 寻址方式：virtual（bucket 在域名里，如 <bucket>.ros-cn-sh-prod.devops.xiaohongshu.com）或 path（bucket 在路径里）。
- 对象 key 一律经 object_key() 拼前缀（如 personalContext/mem/test/），和同桶的其他业务隔离；
  登记的外部对象（调用方自己的 key）直接用它的 key。
"""

from __future__ import annotations

import threading

from loguru import logger

MAX_EXPIRES_SECONDS = 7 * 24 * 3600


class ROS:
    def __init__(self, *, access_key: str, secret_key: str, bucket: str, endpoint: str, region: str,
                 prefix: str = "", public_endpoint: str = "", addressing: str = "virtual",
                 url_expires_seconds: int = 900):
        if not bucket or not endpoint:
            raise ValueError("ROS bucket 和 endpoint 都不能为空")
        if addressing not in ("virtual", "path"):
            raise ValueError("ROS 寻址方式只能是 virtual 或 path")
        self.bucket_name = bucket
        self.endpoint = _with_scheme(endpoint)
        self.public_endpoint = _with_scheme(public_endpoint or endpoint)
        self.region = region
        self.addressing = addressing
        self.prefix = prefix if not prefix or prefix.endswith("/") else prefix + "/"
        self.url_expires_seconds = url_expires_seconds
        self._keys = (access_key or None, secret_key or None)   # 都空时走 boto3 默认凭证链
        self._clients: dict[str, object] = {}
        self._lock = threading.Lock()

    def _client(self, endpoint: str):
        if endpoint not in self._clients:
            with self._lock:
                if endpoint not in self._clients:
                    import boto3
                    from botocore.config import Config
                    self._clients[endpoint] = boto3.client(
                        "s3", endpoint_url=endpoint, region_name=self.region,
                        aws_access_key_id=self._keys[0], aws_secret_access_key=self._keys[1],
                        config=Config(signature_version="s3v4", s3={"addressing_style": self.addressing},
                                      connect_timeout=3, read_timeout=30, retries={"total_max_attempts": 3},
                                      request_checksum_calculation="when_required",
                                      response_checksum_validation="when_required"))
                    logger.info("ROS 客户端已创建 bucket={} endpoint={} addressing={}", self.bucket_name, endpoint,
                                self.addressing)
        return self._clients[endpoint]

    @property
    def client(self):
        """服务端读写用的 S3 客户端（内网 endpoint）。"""
        return self._client(self.endpoint)

    def object_key(self, *parts: str) -> str:
        """业务路径 → 完整对象 key，如 object_key("blobs", "u1", "blob_1") == "<prefix>blobs/u1/blob_1"。"""
        clean = [p.strip("/") for p in parts if p and p.strip("/")]
        if not clean or any(".." in p.split("/") for p in clean):
            raise ValueError(f"对象路径不合法：{parts!r}")
        return self.prefix + "/".join(clean)

    def _expires(self, expires: int | None) -> int:
        return max(60, min(expires or self.url_expires_seconds, MAX_EXPIRES_SECONDS))

    def _sign(self, endpoint: str, method: str, key: str, expires: int | None, **params: str) -> str:
        return self._client(endpoint).generate_presigned_url(
            method, Params={"Bucket": self.bucket_name, "Key": key, **params}, ExpiresIn=self._expires(expires))

    def presign_put(self, key: str, content_type: str, expires: int | None = None) -> tuple[str, dict[str, str]]:
        """签一个给调用方直传的 PUT 地址。返回 (url, 上传时必须带的请求头)；Content-Type 参与签名，必须一致。"""
        return self._sign(self.public_endpoint, "put_object", key, expires, ContentType=content_type), \
            {"Content-Type": content_type}

    def presign_get(self, key: str, expires: int | None = None) -> str:
        """给调用方的下载地址（外网域名）。"""
        return self._sign(self.public_endpoint, "get_object", key, expires)

    def presign_get_internal(self, key: str, expires: int | None = None) -> str:
        """服务端自己（ffmpeg）读用的地址：内网 endpoint 签。模型服务读不到，给模型用 presign_get。"""
        return self._sign(self.endpoint, "get_object", key, expires)

    def head(self, key: str) -> dict | None:
        """对象元信息（size、etag、content_type），读不到返回 None；其他错误照常抛出。
        读不到包括 404 和 403：账号按目录授权、没有列目录（ListBucket）权限时，ROS 对不存在的对象回 403 而不是 404，
        所以这里分不清“不存在”和“没权限”。权限是否配好用 scripts/infra_check.py 核对。"""
        from botocore.exceptions import ClientError
        try:
            meta = self.client.head_object(Bucket=self.bucket_name, Key=key)
        except ClientError as e:
            if e.response.get("ResponseMetadata", {}).get("HTTPStatusCode") in (403, 404) or \
                    e.response.get("Error", {}).get("Code") in ("403", "404", "NoSuchKey", "NotFound", "AccessDenied",
                                                                "Forbidden"):
                return None
            raise
        return {"size": int(meta["ContentLength"]), "etag": meta.get("ETag"), "content_type": meta.get("ContentType")}

    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self.client.put_object(Bucket=self.bucket_name, Key=key, Body=data, ContentType=content_type)

    def sha256(self, key: str, chunk: int = 1 << 20) -> str | None:
        """按 1 MiB 分块流式算 SHA-256，不把整个对象读进内存；对象不存在为 None。"""
        import hashlib
        from botocore.exceptions import ClientError
        try:
            body = self.client.get_object(Bucket=self.bucket_name, Key=key)["Body"]
        except ClientError as e:
            if e.response.get("ResponseMetadata", {}).get("HTTPStatusCode") in (403, 404) or \
                    e.response.get("Error", {}).get("Code") in ("403", "404", "NoSuchKey", "NotFound", "AccessDenied"):
                return None
            raise
        h = hashlib.sha256()
        for part in body.iter_chunks(chunk):
            h.update(part)
        return h.hexdigest()

    def get_bytes(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket_name, Key=key)["Body"].read()

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket_name, Key=key)

    def close(self) -> None:
        with self._lock:
            for c in self._clients.values():
                try:
                    c.close()
                except Exception:  # noqa: BLE001
                    pass
            self._clients.clear()


def _with_scheme(endpoint: str) -> str:
    return endpoint if endpoint.startswith(("http://", "https://")) else "https://" + endpoint
