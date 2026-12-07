"""Graphiti 适配器（库形态 + 外部图数据库）：将双时态知识图谱框架 Graphiti 接成 Kristal 的 `graphiti` 记忆类型。

- 可选依赖 `pip install "kristal[graphiti]"`（`graphiti-core==0.32.1`），默认不安装、不导入，启用时按需加载；
- 连接部署方外部启动的 FalkorDB 或 Neo4j 图数据库，不在进程内启动数据库服务；
- 内部维护专用后台 asyncio 事件循环线程，把同步的 `ExternalMemoryModel` 契约桥接到 Graphiti 的异步方法；
- 默认（`use_kristal_models = True`）将 Graphiti 的 LLM、Embedder、CrossEncoder 桥接到 Kristal 的模型阶段
  `graphiti.extract`、向量模型和精排模型，复用统一的请求头、并发限流、重试与观测日志；
- 命名空间映射为 `group_id`；按段写入 `add_episode`（带真实 `reference_time` 以计算双时态有效窗口），账本记录 `episode.uuid`；
  改写与撤出调用 `remove_episode` 精确移除对应事件及无其他支撑的图边与节点；注销按 `group_id` 清空图数据。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import threading
from concurrent.futures import Future
from typing import Any, Callable, Literal, Sequence

from pydantic import BaseModel, ConfigDict

from kristal.domain.memory.external import ExternalChange, ExternalHit, ExternalMemoryModel, Ledger
from kristal.domain.ports import Embedder, GenerationError, Generator, PromptSpec, Reranker
from kristal.infrastructure.telemetry.logs import step

from .http import resolve_secret

STAGE = "graphiti.extract"
VERSION = "0.32.1"

os.environ.setdefault("GRAPHITI_TELEMETRY_ENABLED", "false")


class GraphitiOptions(BaseModel):
    """[memory_types.graphiti.options]。"""

    model_config = ConfigDict(extra="forbid")
    provider: Literal["falkordb", "neo4j"] = "falkordb"
    host: str = "127.0.0.1"               # falkordb 主机
    port: int = 6379                      # falkordb 端口
    database: str = "default_db"          # falkordb 默认库名
    uri: str = "bolt://127.0.0.1:7687"    # neo4j 连接地址
    username: str = ""
    password_env: str = ""                # 数据库密码所在的环境变量名（免密时留空）
    top_k: int = 20
    include_invalidated: bool = True      # 是否返回已失效的历史事实（附带失效时间标注，兼顾当前态与变迁类问题）
    max_coroutines: int = 2               # Graphiti 内部并发协程上限（适配 RPM / TPM 限流）
    use_kristal_models: bool = True
    custom_extraction_instructions: str = ""


def _empty_for_schema(schema: dict[str, Any], defs: dict[str, Any]) -> Any:
    """Mock 模式下按 Pydantic JSON Schema 递归构造最小合法对象，使契约单测无需真实大模型也能跑通。"""
    if "$ref" in schema:
        ref_name = schema["$ref"].rsplit("/", 1)[-1]
        return _empty_for_schema(defs.get(ref_name, {}), defs)
    if "anyOf" in schema:
        for branch in schema["anyOf"]:
            if branch.get("type") == "null":
                return None
        return _empty_for_schema(schema["anyOf"][0], defs)
    typ = schema.get("type")
    if typ == "object":
        props = schema.get("properties") or {}
        req = set(schema.get("required") or props.keys())
        return {k: _empty_for_schema(v, defs) for k, v in props.items() if k in req}
    if typ == "array":
        return []
    if typ == "string":
        enum = schema.get("enum")
        return enum[0] if enum else ""
    if typ == "integer":
        return 0
    if typ == "number":
        return 0.0
    if typ == "boolean":
        return False
    return None


def _mock_response(response_model: type[BaseModel] | None) -> dict[str, Any]:
    if response_model is None:
        return {}
    schema = response_model.model_json_schema()
    res = _empty_for_schema(schema, schema.get("$defs") or {})
    return res if isinstance(res, dict) else {}


def _format_edge_text(edge: Any) -> str:
    """为 Graphiti 事实边补充双时态时间窗口说明，让下游精排与作答清楚区分当前有效事实与已过时事实。"""
    fact = str(getattr(edge, "fact", "") or "").strip()
    valid_at = getattr(edge, "valid_at", None)
    invalid_at = getattr(edge, "invalid_at", None)
    v_str = valid_at.strftime("%Y-%m-%d") if hasattr(valid_at, "strftime") else (str(valid_at)[:10] if valid_at else "")
    inv_str = invalid_at.strftime("%Y-%m-%d") if hasattr(invalid_at, "strftime") else (
        str(invalid_at)[:10] if invalid_at else "")
    if invalid_at is not None:
        span = f"valid {v_str} to {inv_str}" if v_str else f"invalidated on {inv_str}"
        return f"{fact} [{span}, superseded]"
    if v_str:
        return f"{fact} [valid since {v_str}]"
    return fact


class _AsyncLoopRunner:
    """专用后台事件循环线程：把协程同步跑完返回结果，避免和调用线程已有的事件循环冲突。"""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._main, daemon=True, name="kristal-graphiti-loop")
        self._thread.start()
        self._ready.wait(timeout=10)

    def _main(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        self._loop.run_forever()

    def run(self, coro: Any, timeout: float = 300.0) -> Any:
        fut: Future[Any] = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=timeout)

    def close(self) -> None:
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=10)
        if not self._loop.is_closed():
            self._loop.close()


def _build_bridges(generator: Generator, embedder: Embedder, reranker: Reranker | None):
    """按需导入 graphiti_core 的抽象基类并构造 Kristal 桥接客户端。"""
    from graphiti_core.cross_encoder.client import CrossEncoderClient
    from graphiti_core.embedder.client import EmbedderClient
    from graphiti_core.llm_client.client import LLMClient
    from graphiti_core.llm_client.config import LLMConfig

    class _KristalGraphitiLlm(LLMClient):
        def __init__(self, gen: Generator):
            super().__init__(LLMConfig(api_key="kristal-bridge", model="kristal-bridge"), cache=False)
            self._gen = gen

        async def _generate_response(self, messages, response_model=None, max_tokens=8192, model_size=None, **kw):
            sys_parts = [m.content for m in messages if m.role == "system"]
            usr_parts = [m.content for m in messages if m.role != "system"]
            system = "\n\n".join(sys_parts) or "You are a helpful JSON extraction assistant."
            user = "\n\n".join(usr_parts)

            def parse(out: dict[str, Any], _: dict[str, Any]) -> dict[str, Any]:
                if not isinstance(out, dict):
                    raise ValueError("输出必须是 JSON 对象")
                if response_model is not None:
                    return response_model.model_validate(out).model_dump(mode="json")
                return out

            spec = PromptSpec(
                name=STAGE, stage=STAGE, system=system,
                render=lambda p: p["user"],
                parse=parse,
                mock=lambda _: _mock_response(response_model),
                temperature=0.0, max_tokens=max(1024, int(max_tokens or 8192)),
            )
            return await asyncio.to_thread(self._gen.run, spec, {"user": user})

    class _KristalGraphitiEmbedder(EmbedderClient):
        SEARCH_ATTEMPTS = 2

        def __init__(self, emb: Embedder):
            self._emb = emb

        async def create(self, input_data) -> list[float]:
            if isinstance(input_data, str):
                text = input_data
            else:
                items = list(input_data)
                text = str(items[0]) if items else " "
            for attempt in range(self.SEARCH_ATTEMPTS):
                try:
                    vecs = await asyncio.to_thread(self._emb.embed, [text or " "])
                    return vecs[0]
                except GenerationError:
                    if attempt + 1 >= self.SEARCH_ATTEMPTS:
                        raise

        async def create_batch(self, input_data_list: list[str]) -> list[list[float]]:
            if not input_data_list:
                return []
            clean = [t or " " for t in input_data_list]
            return await asyncio.to_thread(self._emb.embed, clean)

    class _KristalGraphitiCrossEncoder(CrossEncoderClient):
        def __init__(self, rk: Reranker | None):
            self._rk = rk

        async def rank(self, query: str, passages: list[str]) -> list[tuple[str, float]]:
            if not passages:
                return []
            if self._rk is None:
                n = len(passages)
                return [(p, round((n - i) / n, 6)) for i, p in enumerate(passages)]
            scores = await asyncio.to_thread(self._rk.score, query, [p[:800] or " " for p in passages])
            ranked = sorted(zip(passages, (float(s) for s in scores)), key=lambda kv: -kv[1])
            return list(ranked)

    return _KristalGraphitiLlm(generator), _KristalGraphitiEmbedder(embedder), _KristalGraphitiCrossEncoder(reranker)


class GraphitiModel(ExternalMemoryModel):
    memory_type = "graphiti"
    sources = ("conversation/*", "media/recording.*")
    config_model = GraphitiOptions
    rewrite_replaces = True
    search_timeout = 25.0
    stages = (STAGE,)

    def __init__(self, generator: Generator | None = None, embedder: Embedder | None = None,
                 reranker: Reranker | None = None, secret: Callable[[str], str | None] = os.environ.get,
                 graphiti_instance: Any = None):
        super().__init__()
        self.generator, self.embedder, self.reranker = generator, embedder, reranker
        self._secret = secret
        self._injected = graphiti_instance
        self._graphiti: Any = None
        self._runner: _AsyncLoopRunner | None = None
        self._indexed_groups: set[str] = set()
        self._lock = threading.Lock()

    def configure(self, options) -> None:
        super().configure(options)
        o: GraphitiOptions = self.options  # type: ignore[assignment]
        if self._injected is None:
            if importlib.util.find_spec("graphiti_core") is None:
                raise ValueError(f'启用了记忆类型 graphiti，但没有安装依赖：pip install "kristal[graphiti]"'
                                 f"（graphiti-core=={VERSION}）")
            if o.provider == "falkordb" and importlib.util.find_spec("falkordb") is None:
                raise ValueError('graphiti 配置了 provider="falkordb"，但没有安装 falkordb：'
                                 'pip install "kristal[graphiti]"')
        resolve_secret(o.password_env, self._secret, required=bool(o.password_env),
                       where="memory_types.graphiti.options")
        if o.use_kristal_models and self._injected is None and self.embedder is None and self.generator is not None:
            raise ValueError("graphiti 用 Kristal 的模型时要配置 embedding（docs/internals/llm.md §2.4）")

    def _ensure_ready(self) -> tuple[Any, _AsyncLoopRunner]:
        with self._lock:
            if self._runner is None:
                self._runner = _AsyncLoopRunner()
            if self._graphiti is None:
                self._graphiti = self._injected or self._runner.run(self._build_async())
            return self._graphiti, self._runner

    async def _build_async(self) -> Any:
        from graphiti_core import Graphiti
        o: GraphitiOptions = self.options  # type: ignore[assignment]
        pwd = resolve_secret(o.password_env, self._secret, required=bool(o.password_env),
                             where="memory_types.graphiti.options") or None
        user = o.username or None
        if o.provider == "falkordb":
            from graphiti_core.driver.falkordb_driver import FalkorDriver
            driver: Any = FalkorDriver(host=o.host, port=o.port, username=user, password=pwd, database=o.database)
        else:
            from graphiti_core.driver.neo4j_driver import Neo4jDriver
            driver = Neo4jDriver(uri=o.uri, user=user or "neo4j", password=pwd or "")
        kwargs: dict[str, Any] = {"graph_driver": driver, "max_coroutines": max(1, o.max_coroutines)}
        if o.use_kristal_models:
            llm, emb, ce = _build_bridges(self.generator, self.embedder, self.reranker)
            kwargs.update(llm_client=llm, embedder=emb, cross_encoder=ce)
        g = Graphiti(**kwargs)
        await g.build_indices_and_constraints()
        step("graphiti", f"Graphiti {VERSION} 已就绪：图数据库 {o.provider}", provider=o.provider)
        return g

    async def _ensure_group_indices(self, g: Any, namespace: str) -> None:
        if namespace in self._indexed_groups:
            return
        if hasattr(g, "_resolve_request_scope"):
            _, drv, _ = g._resolve_request_scope(namespace)
            init_task = getattr(drv, "_init_task", None)
            if init_task is not None:
                await init_task
            elif hasattr(drv, "build_indices_and_constraints"):
                await drv.build_indices_and_constraints()
        self._indexed_groups.add(namespace)

    def close(self) -> None:
        with self._lock:
            g, self._graphiti = self._graphiti, None
            runner, self._runner = self._runner, None
            self._indexed_groups.clear()
        if runner is not None:
            try:
                if g is not None and self._injected is None and hasattr(g, "close"):
                    runner.run(g.close(), timeout=15.0)
            finally:
                runner.close()

    # ---------------- ExternalMemoryModel ----------------
    def apply(self, namespace: str, changes: Sequence[ExternalChange], ledger: Ledger) -> dict[str, list[str]]:
        o: GraphitiOptions = self.options  # type: ignore[assignment]
        g, runner = self._ensure_ready()
        batches: dict[str, list[ExternalChange]] = {}
        for c in changes:
            batches.setdefault(c.new.segment_id, []).append(c)
        out: dict[str, list[str]] = {}

        async def write_seg(seg: str, cs: list[ExternalChange]) -> str:
            await self._ensure_group_indices(g, namespace)
            body = "\n".join(m["content"] for c in cs for m in self.to_messages(c.new))
            kw: dict[str, Any] = {
                "name": f"seg_{seg}",
                "episode_body": body,
                "source_description": json.dumps({"segment_id": seg, "refs": [c.ref for c in cs]}, ensure_ascii=False),
                "reference_time": cs[0].new.at,
                "group_id": namespace,
            }
            if o.custom_extraction_instructions:
                kw["custom_extraction_instructions"] = o.custom_extraction_instructions
            res = await g.add_episode(**kw)
            return str(res.episode.uuid)

        for seg, cs in batches.items():
            cs = sorted(cs, key=lambda c: c.new.at)
            ep_uuid = runner.run(write_seg(seg, cs), timeout=300.0)
            step("graphiti 写入", f"段 {seg} 的 {len(cs)} 个单元写进 Graphiti（{namespace}），episode={ep_uuid}",
                 namespace=namespace, segment_id=seg, episode_uuid=ep_uuid, units=[c.ref for c in cs])
            for c in cs:
                out[c.ref] = [ep_uuid]
        return out

    def search(self, namespace: str, query: str, limit: int, *, time_range=(None, None)) -> list[ExternalHit]:
        o: GraphitiOptions = self.options  # type: ignore[assignment]
        g, runner = self._ensure_ready()
        cap = min(limit, o.top_k)

        async def do_search():
            return await g.search(query=query, group_ids=[namespace], num_results=cap * 2)

        try:
            edges = runner.run(do_search(), timeout=self.search_timeout) or []
        except Exception as e:  # noqa: BLE001
            if "not exist" in str(e).lower() or "not found" in str(e).lower():
                return []
            raise
        hits: list[ExternalHit] = []
        for idx, edge in enumerate(edges):
            invalid_at = getattr(edge, "invalid_at", None)
            if not o.include_invalidated and invalid_at is not None:
                continue
            text = _format_edge_text(edge)
            if not text:
                continue
            valid_at = getattr(edge, "valid_at", None) or getattr(edge, "created_at", None)
            when = valid_at.isoformat() if hasattr(valid_at, "isoformat") else (str(valid_at) if valid_at else None)
            episodes = tuple(str(x) for x in (getattr(edge, "episodes", None) or ()) if x)
            hits.append(ExternalHit(
                text=text,
                score=round(1.0 / (idx + 1), 6),
                refs=(),
                id=str(getattr(edge, "uuid", "") or ""),
                data={
                    "created_at": when,
                    "relation": getattr(edge, "name", None),
                    "valid_at": valid_at.isoformat() if hasattr(valid_at, "isoformat") else None,
                    "invalid_at": invalid_at.isoformat() if hasattr(invalid_at, "isoformat") else None,
                },
                source_ids=episodes,
            ))
            if len(hits) >= cap:
                break
        return hits

    def delete_ids(self, namespace: str, ids: Sequence[str]) -> bool:
        g, runner = self._ensure_ready()

        async def do_del(ep_id: str) -> None:
            await g.remove_episode(ep_id, group_id=namespace)

        for ep_id in dict.fromkeys(ids):
            if not ep_id:
                continue
            try:
                runner.run(do_del(str(ep_id)), timeout=120.0)
            except Exception as e:  # noqa: BLE001
                if "not found" not in str(e).lower():
                    step("graphiti 删除", f"删除 episode {ep_id} 失败，退回重建命名空间", _level="WARNING", error=str(e))
                    return False
        return True

    def drop(self, namespace: str) -> None:
        g, runner = self._ensure_ready()

        async def do_drop() -> None:
            from contextlib import suppress
            drv = g.driver
            if hasattr(g, "_resolve_request_scope"):
                _, drv, _ = g._resolve_request_scope(namespace)
                init_task = getattr(drv, "_init_task", None)
                if init_task is not None:
                    if not init_task.done():
                        init_task.cancel()
                    with suppress(Exception, asyncio.CancelledError):
                        await init_task
            await drv.execute_query("MATCH (n {group_id: $group_id}) DETACH DELETE n", group_id=namespace)

        runner.run(do_drop(), timeout=120.0)
        self._indexed_groups.discard(namespace)
