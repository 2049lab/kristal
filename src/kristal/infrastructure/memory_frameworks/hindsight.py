"""Hindsight 适配器（服务形态，HTTP 接入）：将外部独立运行的 Hindsight 服务接成 Kristal 的 `hindsight` 记忆类型。

- Kristal 进程内不启动、不托管 Hindsight 进程，零第三方重依赖（仅用核心 httpx）；
- 命名空间映射为 Hindsight 的 `bank_id`（完全隔离不同用户与不同权限配料表的数据）；
- 按段聚合写入：使用确定性 `document_id = seg_<segment_id>`，支持幂等覆盖；metadata 记录字符串化的 `kristal_refs`
  用于检索溯源（Hindsight metadata 要求字符串键值），同时账本记录 `document_id` 兜底观测类记忆的段级溯源；
- 改写与撤出：按 `document_id` 调用 `DELETE /v1/{tenant}/banks/{bank_id}/documents/{document_id}` 级联清除该段抽取的全部事实与图边；
- 注销：调用 `DELETE /v1/{tenant}/banks/{bank_id}` 清空整个存储库。
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any, Callable, Literal, Sequence
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field

from kristal.domain import timeutil
from kristal.domain.memory.external import ExternalChange, ExternalHit, ExternalMemoryModel, Ledger
from kristal.infrastructure.telemetry.logs import step

from .http import FrameworkHttpClient, HttpServiceEndpoint, resolve_secret


class HindsightOptions(BaseModel):
    """[memory_types.hindsight.options]。"""

    model_config = ConfigDict(extra="forbid")
    base_url: str = ""                    # 启用时必填，在 configure() 中校验
    tenant: str = "default"
    api_key_env: str = ""                 # 本地自托管免鉴权时可留空；云端或开启鉴权时填环境变量名
    auth_header: str = "bearer"
    extra_headers: dict[str, str] = Field(default_factory=dict)
    budget: Literal["low", "mid", "high"] = "mid"
    types: list[Literal["world", "experience", "observation"]] = Field(
        default_factory=lambda: ["world", "experience", "observation"])
    prefer_observations: bool = False
    max_tokens: int = 4096
    context_label: str = "conversation"
    write_timeout_seconds: float = 240.0
    search_timeout_seconds: float = 20.0
    max_retries: int = 2
    concurrency: int = 4


def _parse_refs(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    if isinstance(raw, list):
        return tuple(str(x) for x in raw if x)
    if isinstance(raw, str):
        try:
            val = json.loads(raw)
            if isinstance(val, list):
                return tuple(str(x) for x in val if x)
        except ValueError:
            return ()
    return ()


class HindsightModel(ExternalMemoryModel):
    memory_type = "hindsight"
    sources = ("conversation/*", "media/recording.*")
    config_model = HindsightOptions
    rewrite_replaces = True
    search_timeout = 25.0

    def __init__(self, secret: Callable[[str], str | None] = os.environ.get,
                 http_client: httpx.Client | None = None):
        super().__init__()
        self._secret = secret
        self._injected_http = http_client
        self._client: FrameworkHttpClient | None = None
        self._lock = threading.Lock()

    def configure(self, options) -> None:
        super().configure(options)
        o: HindsightOptions = self.options  # type: ignore[assignment]
        if not o.base_url.strip():
            raise ValueError("memory_types.hindsight.options.base_url 不能为空")
        resolve_secret(o.api_key_env, self._secret, required=bool(o.api_key_env),
                       where="memory_types.hindsight.options")

    @property
    def client(self) -> FrameworkHttpClient:
        with self._lock:
            if self._client is None:
                o: HindsightOptions = self.options  # type: ignore[assignment]
                key = resolve_secret(o.api_key_env, self._secret, required=bool(o.api_key_env),
                                     where="memory_types.hindsight.options")
                ep = HttpServiceEndpoint(
                    base_url=o.base_url, api_key=key, auth_header=o.auth_header,
                    extra_headers=tuple(sorted(o.extra_headers.items())),
                    write_timeout_seconds=o.write_timeout_seconds,
                    search_timeout_seconds=o.search_timeout_seconds,
                    max_retries=o.max_retries, concurrency=o.concurrency)
                self._client = FrameworkHttpClient(ep, self._injected_http)
                step("hindsight", f"Hindsight HTTP 客户端已就绪：{o.base_url}", base_url=o.base_url, budget=o.budget)
            return self._client

    def close(self) -> None:
        with self._lock:
            cli, self._client = self._client, None
        if cli is not None:
            cli.close()

    def _bank_path(self, namespace: str, suffix: str = "") -> str:
        o: HindsightOptions = self.options  # type: ignore[assignment]
        tenant = quote(o.tenant, safe="")
        bank = quote(namespace, safe="")
        return f"/v1/{tenant}/banks/{bank}{suffix}"

    # ---------------- ExternalMemoryModel ----------------
    def apply(self, namespace: str, changes: Sequence[ExternalChange], ledger: Ledger) -> dict[str, list[str]]:
        o: HindsightOptions = self.options  # type: ignore[assignment]
        batches: dict[str, list[ExternalChange]] = {}
        for c in changes:
            batches.setdefault(c.new.segment_id, []).append(c)
        out: dict[str, list[str]] = {}
        for seg, cs in batches.items():
            cs = sorted(cs, key=lambda c: c.new.at)
            lines = [m["content"] for c in cs for m in self.to_messages(c.new)]
            doc_id = f"seg_{seg}"
            refs = [c.ref for c in cs]
            created = cs[0].new.at.isoformat()
            day = f"{timeutil.local(cs[0].new.at, cs[0].new.utc_offset):%Y-%m-%d (%A)}"
            default_ctx = (f"Conversation recorded on {day}. Resolve relative dates strictly against {day}; "
                           f"distinguish past reminiscences or old photos from newly occurring events; "
                           f"write facts in the exact same language as the input.")
            item = {
                "content": "\n".join(lines),
                "timestamp": created,
                "context": o.context_label or default_ctx,
                "document_id": doc_id,
                "metadata": {
                    "kristal_refs": json.dumps(refs, ensure_ascii=False),
                    "kristal_segment": seg,
                    "created_at": created,
                },
            }
            res = self.client.request(
                "POST", self._bank_path(namespace, "/memories"),
                json_body={"items": [item], "async": False},
                timeout=o.write_timeout_seconds, what="hindsight 写入")
            step("hindsight 写入", f"段 {seg} 的 {len(cs)} 个单元写进 Hindsight（{namespace}，doc={doc_id}）",
                 namespace=namespace, segment_id=seg, document_id=doc_id, units=refs, response=res)
            for c in cs:
                out[c.ref] = [doc_id]
        return out

    def search(self, namespace: str, query: str, limit: int, *, time_range=(None, None)) -> list[ExternalHit]:
        o: HindsightOptions = self.options  # type: ignore[assignment]
        lo, hi = time_range
        body: dict[str, Any] = {
            "query": query,
            "budget": o.budget,
            "max_tokens": o.max_tokens,
            "types": list(o.types),
            "prefer_observations": o.prefer_observations,
            "include": {"source_facts": {"max_tokens": 2048}},
        }
        if lo is not None or hi is not None:
            win: dict[str, str] = {}
            if lo is not None:
                win["start"] = lo.isoformat()
            if hi is not None:
                win["end"] = hi.isoformat()
            body["temporal_window"] = win
        res = self.client.request(
            "POST", self._bank_path(namespace, "/memories/recall"),
            json_body=body, timeout=o.search_timeout_seconds, allow_404=True, what="hindsight 检索")
        if not res:
            return []
        src_facts = {sf.get("id"): sf for sf in (res.get("source_facts") or {}).values() if isinstance(sf, dict)} \
            if isinstance(res.get("source_facts"), dict) else {}
        hits: list[ExternalHit] = []
        for idx, r in enumerate((res.get("results") or [])[:limit]):
            meta = r.get("metadata") or {}
            refs = list(_parse_refs(meta.get("kristal_refs")))
            doc_ids: list[str] = []
            if r.get("document_id"):
                doc_ids.append(str(r["document_id"]))
            for fid in (r.get("source_fact_ids") or r.get("source_memory_ids") or ()):
                sf = src_facts.get(fid) or {}
                refs.extend(_parse_refs((sf.get("metadata") or {}).get("kristal_refs")))
                if sf.get("document_id"):
                    doc_ids.append(str(sf["document_id"]))
            raw_score = r.get("score")
            score = float(raw_score) if raw_score is not None else round(1.0 / (idx + 1), 6)
            when = r.get("occurred_start") or meta.get("created_at") or r.get("mentioned_at")
            hits.append(ExternalHit(
                text=str(r.get("text") or ""),
                score=score,
                refs=tuple(dict.fromkeys(refs)),
                id=str(r.get("id") or ""),
                data={"created_at": when, "fact_type": r.get("type"), "entities": r.get("entities") or []},
                source_ids=tuple(dict.fromkeys(doc_ids)),
            ))
        return hits

    def delete_ids(self, namespace: str, ids: Sequence[str]) -> bool:
        o: HindsightOptions = self.options  # type: ignore[assignment]
        for doc_id in dict.fromkeys(ids):
            if not doc_id:
                continue
            try:
                self.client.request(
                    "DELETE", self._bank_path(namespace, f"/documents/{quote(str(doc_id), safe='')}"),
                    timeout=o.write_timeout_seconds, allow_404=True, what="hindsight 删除文档")
            except Exception as e:  # noqa: BLE001
                step("hindsight 删除", f"删除文档 {doc_id} 失败，退回重建命名空间", _level="WARNING", error=str(e))
                return False
        return True

    def drop(self, namespace: str) -> None:
        o: HindsightOptions = self.options  # type: ignore[assignment]
        self.client.request(
            "DELETE", self._bank_path(namespace), timeout=o.write_timeout_seconds,
            allow_404=True, what="hindsight 清空存储库")
