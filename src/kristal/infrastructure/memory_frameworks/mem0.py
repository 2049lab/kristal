"""mem0 适配器（docs/internals/external-memory.md §7）：mem0 2.x 作为 Kristal 的一种外部记忆类型 `mem0`。

- 命名空间就是 mem0 的 user_id；同一个段里新增的单元合成一次 add（mem0 看得到上下文），产生的记忆 ID 记在这一批的每个单元上；
- mem0 2.x 只新增、不修改：改写时基类先按 ID 删掉旧版（rewrite_replaces），同批没变的单元由基类补写；撤出按 ID 删；
- 开源版不支持 timestamp：时间写进消息文本，同时写进 metadata 的 created_at（mem0 会用它作为记忆的创建时间）；
  mem0 抽取时按“今天”换算相对时间，所以每次写入都附一条说明：这批消息发生在哪天，“下周三”这类说法按那天换算成具体日期；
- 模型和向量默认走 Kristal 的（use_kristal_models）：替换 mem0 内部的 llm、embedding_model，抽取走模型阶段 mem0.extract，
  请求头、重试、日志、langfuse 和别的阶段一致。依赖 mem0 的内部属性，所以钉死版本（pyproject 的 kristal[mem0]）；
- 存储默认在本地：qdrant 本地文件 + SQLite 历史库，都在 {data_dir}/mem0/；多实例部署要配共享的向量库；
- mem0 默认经 posthog 上报使用数据：本模块导入时关掉（MEM0_TELEMETRY=False），并把它的配置目录挪到 Kristal 的数据目录下。
"""

from __future__ import annotations

import importlib.util
import json
import os
import threading
from pathlib import Path
from typing import Any, Callable, Literal, Sequence
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field

from kristal.domain import timeutil
from kristal.domain.memory.external import ExternalChange, ExternalHit, ExternalMemoryModel, ExternalUnit, Ledger
from kristal.domain.ports import Embedder, GenerationError, Generator, PromptSpec
from kristal.infrastructure.telemetry.logs import step

from .http import FrameworkHttpClient, HttpServiceEndpoint, resolve_secret

STAGE = "mem0.extract"
VERSION = "2.2.1"

# mem0 在导入时读这两个环境变量：关掉 posthog 上报（否则还会在本地另开一个向量库记迁移数据）；
# 它自己的配置目录（匿名 ID 等）放到 Kristal 的数据目录下，不写用户主目录的 ~/.mem0
os.environ.setdefault("MEM0_TELEMETRY", "False")
os.environ.setdefault("MEM0_DIR", str(Path(os.environ.get("KRISTAL_DATA_DIR") or "~/.kristal").expanduser() / "mem0" / "home"))


class Mem0Options(BaseModel):
    """[memory_types.mem0.options]。支持进程内本地库（local，默认）和远端 HTTP 服务（http）两种形态。"""

    model_config = ConfigDict(extra="forbid")
    mode: Literal["local", "http"] = "local"
    infer: bool = True                    # False：不调模型、每条消息原样存成一条记忆（测试、对照实验用）
    top_k: int = 20
    search_threshold: float = 0.1
    use_kristal_models: bool = True       # False：用 mem0 自己的模型配置（llm、embedder 原样交给 mem0）
    llm: dict[str, Any] | None = None
    embedder: dict[str, Any] | None = None
    vector_store: dict[str, Any] | None = None   # 不配：本地 qdrant 文件（只能一个进程用）
    history_db_path: str = ""             # 不配：{data_dir}/mem0/history.db
    custom_instructions: str = ""         # 交给 mem0 的抽取说明（附加在 Kristal 默认的说明之后）
    same_language: bool = True            # 要求按消息的语言记录（mem0 默认用英文记）
    # HTTP 远端服务模式参数（mode = "http" 时生效）
    base_url: str = ""
    api_style: Literal["oss", "platform"] = "oss"
    api_key_env: str = ""
    auth_header: str = "bearer"
    extra_headers: dict[str, str] = Field(default_factory=dict)
    write_timeout_seconds: float = 120.0
    search_timeout_seconds: float = 15.0
    max_retries: int = 2
    concurrency: int = 4


def _new_messages(prompt: str) -> list[str]:
    """mem0 抽取提示词里 “## New Messages” 一节的每一行（mock 用它产出确定性的抽取结果）。"""
    part = prompt.split("## New Messages", 1)[-1].split("\n## ", 1)[0]
    return [line.split(": ", 1)[-1].strip() for line in part.strip().splitlines() if line.strip()]


def _spec(system: str, messages: list[dict[str, Any]]) -> PromptSpec:
    return PromptSpec(
        name=STAGE, stage=STAGE, system=system,
        render=lambda p: p["user"],
        parse=lambda out, p: out if isinstance(out, dict) else {"memory": []},
        mock=lambda p: {"memory": [{"text": t} for t in _new_messages(p["user"])]},
        temperature=0.1, max_tokens=4096)


class _KristalLlm:
    """mem0 的 llm 接口 → Kristal 的生成模型（阶段 mem0.extract）。mem0 只用它做抽取，要求返回 JSON 字符串。"""

    def __init__(self, generator: Generator):
        self.generator = generator

    def generate_response(self, messages, response_format=None, tools=None, tool_choice="auto", **kw) -> str:
        system = "\n\n".join(m["content"] for m in messages if m.get("role") == "system")
        user = "\n\n".join(m["content"] for m in messages if m.get("role") != "system")
        out = self.generator.run(_spec(system, messages), {"user": user})
        return json.dumps(out, ensure_ascii=False)


class _KristalEmbedder:
    """mem0 的 embedding_model 接口 → Kristal 配置的向量模型。

    检索问题的向量化用 Kristal 的“问题”模式：超时短（query_timeout_seconds，默认 2 秒）、不重试，因为 Kristal 自己的
    语义检索失败时能退回按时间读。mem0 没有退路：这一次失败整个命名空间就查不到，所以失败时再试一次
    （两次都在基类 search_timeout 的总预算之内）。"""

    SEARCH_ATTEMPTS = 2

    def __init__(self, embedder: Embedder):
        self.embedder = embedder

    def embed(self, text, memory_action=None):
        if memory_action != "search":
            return self.embedder.embed([text])[0]
        for attempt in range(self.SEARCH_ATTEMPTS):
            try:
                return self.embedder.embed([text], query=True)[0]
            except GenerationError as e:
                if attempt + 1 >= self.SEARCH_ATTEMPTS:
                    raise
                step("mem0 检索", f"问题向量化失败（{e}），再试一次", _level="WARNING", error=str(e))

    def embed_batch(self, texts, memory_action="add"):
        return self.embedder.embed(list(texts), query=memory_action == "search")


class Mem0Model(ExternalMemoryModel):
    memory_type = "mem0"
    sources = ("conversation/chat.*", "conversation/agent.session")
    config_model = Mem0Options
    rewrite_replaces = True
    stages = (STAGE,)

    def __init__(self, data_dir: Path, generator: Generator | None = None, embedder: Embedder | None = None,
                 shared: bool = False, secret: Callable[[str], str | None] = os.environ.get,
                 http_client: httpx.Client | None = None):
        super().__init__()
        self.data_dir = Path(data_dir)
        self.generator, self.embedder, self.shared = generator, embedder, shared
        self._secret = secret
        self._injected_http = http_client
        self._memory: Any = None
        self._http: FrameworkHttpClient | None = None
        self._lock = threading.Lock()

    def configure(self, options) -> None:
        super().configure(options)
        o: Mem0Options = self.options  # type: ignore[assignment]
        if o.mode == "http":
            if not o.base_url.strip():
                raise ValueError('mem0 配置为 mode="http" 时必须提供非空的 base_url')
            resolve_secret(o.api_key_env, self._secret, required=bool(o.api_key_env),
                           where="memory_types.mem0.options")
            self.stages = ()
            return
        self.stages = (STAGE,) if o.use_kristal_models else ()
        if importlib.util.find_spec("mem0") is None:
            raise ValueError(f'启用了记忆类型 mem0，但没有安装 mem0：pip install "kristal[mem0]"（mem0ai=={VERSION}）')
        if self.shared and o.vector_store is None:
            raise ValueError("多实例部署下 mem0 要配共享的向量库（[memory_types.mem0.options] vector_store）："
                             "本地 qdrant 文件只能一个进程用")
        if o.use_kristal_models and self.embedder is None and self.generator is not None:
            raise ValueError("mem0 用 Kristal 的模型时要配置 embedding（docs/internals/llm.md §2.4）")

    # ---------------- mem0 实例 / HTTP 客户端 ----------------
    @property
    def http(self) -> FrameworkHttpClient:
        with self._lock:
            if self._http is None:
                o: Mem0Options = self.options  # type: ignore[assignment]
                key = resolve_secret(o.api_key_env, self._secret, required=bool(o.api_key_env),
                                     where="memory_types.mem0.options")
                ep = HttpServiceEndpoint(
                    base_url=o.base_url, api_key=key, auth_header=o.auth_header,
                    extra_headers=tuple(sorted(o.extra_headers.items())),
                    write_timeout_seconds=o.write_timeout_seconds,
                    search_timeout_seconds=o.search_timeout_seconds,
                    max_retries=o.max_retries, concurrency=o.concurrency)
                self._http = FrameworkHttpClient(ep, self._injected_http)
            return self._http
    @property
    def memory(self) -> Any:
        with self._lock:
            if self._memory is None:
                self._memory = self._build()
            return self._memory

    def _build(self) -> Any:
        from mem0 import Memory
        o: Mem0Options = self.options  # type: ignore[assignment]
        base = self.data_dir
        base.mkdir(parents=True, exist_ok=True)
        dims = self.embedder.dim if (o.use_kristal_models and self.embedder is not None) else None
        store = o.vector_store or {"provider": "qdrant", "config": {
            "path": str(base / "qdrant"), "on_disk": True, "collection_name": "kristal_mem0",
            **({"embedding_model_dims": dims} if dims else {})}}
        bridge = {"provider": "openai", "config": {"api_key": "kristal-bridge", "model": "kristal-bridge"}}
        config: dict[str, Any] = {
            "vector_store": store,
            "llm": bridge if o.use_kristal_models else (o.llm or {}),
            "embedder": ({"provider": "openai", "config": {"api_key": "kristal-bridge", "embedding_dims": dims}}
                         if o.use_kristal_models else (o.embedder or {})),
            "history_db_path": o.history_db_path or str(base / "history.db")}
        m = Memory.from_config({k: v for k, v in config.items() if v})
        if o.use_kristal_models:   # 换成 Kristal 的模型和向量（mem0 的内部属性，版本钉死在 kristal[mem0]）
            m.llm = _KristalLlm(self.generator)
            m.embedding_model = _KristalEmbedder(self.embedder)
        step("mem0", f"mem0 {VERSION} 已就绪：向量库 {store.get('provider')}，"
             f"模型{'走 Kristal' if o.use_kristal_models else '用 mem0 自己的配置'}", vector_store=store.get("provider"))
        return m

    def close(self) -> None:
        """关掉 mem0 的向量库客户端（本地 qdrant 持有文件锁）、历史库或 HTTP 连接池。"""
        with self._lock:
            mem, self._memory = self._memory, None
            http_cli, self._http = self._http, None
        if http_cli is not None:
            http_cli.close()
        if mem is None:
            return
        client = getattr(mem.vector_store, "client", None)
        if client is not None and hasattr(client, "close"):
            client.close()
        mem.db.close()

    def _http_paths(self) -> tuple[str, str, str]:
        o: Mem0Options = self.options  # type: ignore[assignment]
        if o.api_style == "platform":
            return "/v1/memories/", "/v1/memories/search/", "/v1/memories"
        return "/memories", "/search", "/memories"

    # ---------------- ExternalMemoryModel ----------------
    def apply(self, namespace: str, changes: Sequence[ExternalChange], ledger: Ledger) -> dict[str, list[str]]:
        o: Mem0Options = self.options  # type: ignore[assignment]
        batches: dict[str, list[ExternalChange]] = {}
        for c in changes:
            batches.setdefault(c.new.segment_id, []).append(c)
        out: dict[str, list[str]] = {}
        add_path, _, _ = self._http_paths()
        for seg, cs in batches.items():
            cs = sorted(cs, key=lambda c: c.new.at)
            messages = [m for c in cs for m in self.to_messages(c.new)]
            meta = {"kristal_refs": [c.ref for c in cs], "kristal_segment": seg,
                    "created_at": cs[0].new.at.isoformat()}
            if o.mode == "http":
                body: dict[str, Any] = {"messages": messages, "user_id": namespace, "metadata": meta, "infer": o.infer}
                if o.infer:
                    body["custom_instructions"] = self.instructions(cs[0].new)
                res = self.http.request("POST", add_path, json_body=body,
                                        timeout=o.write_timeout_seconds, what="mem0 HTTP 写入")
            else:
                res = self.memory.add(messages, user_id=namespace, metadata=meta, infer=o.infer,
                                      prompt=self.instructions(cs[0].new) if o.infer else None)
            rows = res if isinstance(res, list) else (res or {}).get("results", [])
            ids = [str(r["id"]) for r in rows if isinstance(r, dict) and r.get("id")]
            step("mem0 写入", f"段 {seg} 的 {len(cs)} 个单元写进 mem0（{namespace}），产生 {len(ids)} 条记忆",
                 namespace=namespace, segment_id=seg, units=[c.ref for c in cs], messages=messages, result=res)
            for c in cs:
                out[c.ref] = ids
        return out

    def instructions(self, first: ExternalUnit) -> str:
        """每次写入交给 mem0 的抽取说明（mem0 的 add(prompt=…) 会替换掉配置里的说明，所以在这里合起来）。"""
        o: Mem0Options = self.options  # type: ignore[assignment]
        day = f"{timeutil.local(first.at, first.utc_offset):%Y-%m-%d (%A)}"
        parts = [f"These messages were sent on {day}. Resolve relative time expressions (e.g. \"yesterday\", "
                 f"\"last Friday\", \"next Wednesday\", \"two weekends ago\") strictly against {day}, not against today, "
                 f"and include both the calculated date and relative anchor when helpful. Distinguish recent events "
                 f"from past reminiscences or old photos (e.g. childhood, wedding years ago) — never assign {day} as "
                 f"the occurrence date of a past memory."]
        if o.same_language:
            parts.append("Write every memory in the same language as the messages.")
        if o.custom_instructions:
            parts.append(o.custom_instructions)
        return "\n".join(parts)

    def search(self, namespace, query, limit, *, time_range=(None, None)) -> list[ExternalHit]:
        o: Mem0Options = self.options  # type: ignore[assignment]
        cap = min(limit, o.top_k)
        if o.mode == "http":
            _, search_path, _ = self._http_paths()
            res = self.http.request(
                "POST", search_path,
                json_body={"query": query, "user_id": namespace, "filters": {"user_id": namespace},
                           "top_k": cap, "threshold": o.search_threshold},
                timeout=o.search_timeout_seconds, allow_404=True, what="mem0 HTTP 检索")
        else:
            res = self.memory.search(query, filters={"user_id": namespace}, top_k=cap,
                                     threshold=o.search_threshold)
        rows = res if isinstance(res, list) else (res or {}).get("results", [])
        hits = []
        for r in rows:
            meta = r.get("metadata") or {}
            hits.append(ExternalHit(r.get("memory", ""), float(r.get("score") or 0.0),
                                    tuple(meta.get("kristal_refs") or ()), str(r.get("id", "")),
                                    {"created_at": r.get("created_at") or meta.get("created_at")}))
        return hits

    def delete_ids(self, namespace: str, ids: Sequence[str]) -> bool:
        o: Mem0Options = self.options  # type: ignore[assignment]
        if o.mode == "http":
            _, _, item_base = self._http_paths()
            suffix = "/" if o.api_style == "platform" else ""
            for i in ids:
                try:
                    self.http.request("DELETE", f"{item_base}/{quote(str(i), safe='')}{suffix}",
                                      timeout=o.write_timeout_seconds, allow_404=True, what="mem0 HTTP 删除")
                except Exception as e:  # noqa: BLE001
                    step("mem0 删除", f"HTTP 删除 {i} 失败，退回重建命名空间", _level="WARNING", error=str(e))
                    return False
            return True
        for i in ids:
            try:
                self.memory.delete(i)
            except Exception as e:  # noqa: BLE001  已经不在了（重试时）不算失败；别的错误交给基类退回重建
                if "not found" not in str(e).lower():
                    step("mem0 删除", f"删除 {i} 失败，退回重建命名空间", _level="WARNING", error=str(e))
                    return False
        self._purge_history(ids)
        return True

    def drop(self, namespace: str) -> None:
        o: Mem0Options = self.options  # type: ignore[assignment]
        if o.mode == "http":
            add_path, _, _ = self._http_paths()
            self.http.request("DELETE", add_path, params={"user_id": namespace},
                              timeout=o.write_timeout_seconds, allow_404=True, what="mem0 HTTP 清空命名空间")
            return
        mem = self.memory
        ids = [r["id"] for r in (mem.get_all(filters={"user_id": namespace}, top_k=100_000) or {}).get("results", [])]
        mem.delete_all(user_id=namespace)
        self._purge_history(ids)
        with mem.db._lock:   # mem0 按 user_id 存的最近消息（抽取时的上下文）也要删掉
            mem.db.connection.execute("DELETE FROM messages WHERE session_scope=?", (f"user_id={namespace}",))
            mem.db.connection.commit()

    def _purge_history(self, ids: Sequence[str]) -> None:
        """mem0 的历史库会记下被删记忆的原文：撤出、注销时一并删掉，不留副本。"""
        if not ids:
            return
        db = self.memory.db
        with db._lock:
            db.connection.executemany("DELETE FROM history WHERE memory_id=?", [(i,) for i in ids])
            db.connection.commit()
