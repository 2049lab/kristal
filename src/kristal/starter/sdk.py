"""库形态的入口（README · Quickstart）：`from kristal import Kristal`。

和 HTTP 服务是同一套运行时（starter/runtime.build_runtime）、同一套应用服务，只是不经过网络：
- 方法直接返回数据（HTTP 的 data 部分），出错抛 KristalError（错误码和 HTTP 一致）；
- 默认单机部署：数据在 ~/.kristal（SQLite + 本地文件），后台线程处理，重启后从数据库补回没做完的活；
- 调用方身份是一个默认 app（第一次用时自动注册成第一方 app）；多个 app 共用一个用户时用 app() 换身份。
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from kristal.api.common import Access, Caller
from kristal.domain.errors import DomainError

from .config import settings_from

KristalError = DomainError

# 库形态默认不加载演示 mock 数据；生产流水线的静默期（默认 10 分钟）与记忆级防抖（默认 30 分钟）与服务端完全一致
LIBRARY_DEFAULTS = dict(mock_data_dir=None)


def _req(cls, **values: Any):
    """请求模型的校验失败和 HTTP 一样算 400 invalid_request（KristalError），不把 pydantic 的异常漏给调用方。"""
    from pydantic import ValidationError

    from kristal.domain.errors import invalid_request
    try:
        return cls(**values)
    except ValidationError as e:
        first = e.errors()[0]
        raise invalid_request(f"{'.'.join(str(x) for x in first['loc'])}：{first['msg']}",
                              errors=[{"loc": list(x["loc"]), "msg": x["msg"]} for x in e.errors()]) from None


_AGENT_ROLES = ("assistant", "system", "tool")
_ESSENTIAL = {"item.process", "observation.segment", "memory.consume", "memory.index",
              "life_timeline.assign", "social_graph.extract"}
_MAINTENANCE_TASKS = {"pipeline.sweep", "user.erase_recheck"}


def _essential(task) -> bool:
    """flush 默认等的任务：到写进去的内容能被读到为止（当天的叙事写好、社交图谱记忆写好、外部记忆框架同步完）。"""
    if task.name == "memory.build":
        return str(task.args.get("unit", "")).startswith(("day:", "ns:", "person:"))
    return task.name in _ESSENTIAL


def _now_local() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Kristal:
    """一个 Kristal 实例。用完调 close()，或者用 with。"""

    def __init__(self, config: str | Path | Mapping[str, Any] | None = None, *, app: str = "default",
                 account_domain: str = "default", **settings: Any):
        from .infra import build_infra
        from .log_setup import setup_library_logging
        from .runtime import build_runtime
        values = {**(dict(config) if isinstance(config, Mapping) else {}), **settings}
        if isinstance(config, Mapping) and any(k in config for k in ("models", "stages", "embedding", "rerank")):
            values["models_config"] = {k: config[k] for k in ("models", "stages", "embedding", "rerank") if k in config}
            for k in ("models", "stages", "embedding", "rerank"):
                values.pop(k, None)
        self.settings = settings_from(None if isinstance(config, Mapping) else config, **values)
        # 库形态的默认项只替代内置默认值：参数、环境变量、配置文件里给了的照用（优先级和服务端一样）
        given = self.settings.model_fields_set
        update = {k: v for k, v in LIBRARY_DEFAULTS.items() if k not in given}
        if "log_dir" not in given:   # 没指定：日志和数据放在一起
            update["log_dir"] = self.settings.data_path / "logs"
        self.settings = self.settings.model_copy(update=update)
        setup_library_logging(self.settings.log_dir, self.settings.log_level,
                              line_max_chars=self.settings.log_line_max_chars)
        self._users_lock = threading.Lock()
        self._known_users: set[str] = set()
        self.infra = build_infra(self.settings)
        self.runtime = build_runtime(self.settings, self.infra, self.settings.public_base_url.rstrip("/"))
        self.services = self.runtime.services
        self.runtime.start(self.settings, self.infra)
        self.account_domain = account_domain
        self.app_id = self._ensure_app(app)
        self._closed = False

    # ---------------- 身份 ----------------

    def _ensure_app(self, app_id: str) -> str:
        from kristal.api.objects import AppIn
        if self.services.ctx.app(app_id) is None:
            # 库里注册的 app 都是第一方、有读全部类型的资格：别的 app 写的数据能不能读，仍按它的密级和授权判断
            self.services.admin.register_app(AppIn(app_id=app_id, name=app_id, owner="library",
                                                   account_domain=self.account_domain, trust="first_party",
                                                   read_scopes=["*/*"]))
        return app_id

    def app(self, app_id: str) -> "_AppView":
        """同一个实例里换一个 app 的身份（同一个账号域）：多个 app 的数据汇到同一个用户，各自的密级和授权照常生效。"""
        return _AppView(self, self._ensure_app(app_id))

    def _caller(self, user_id: str, app_id: str | None = None) -> Caller:
        if user_id and not user_id.startswith("_"):
            with self._users_lock:
                self._known_users.add(user_id)
        return Caller(app_id or self.app_id, self.account_domain, user_id, None, "aksk")

    # ---------------- 写入 ----------------

    def add(self, messages: Iterable[Mapping[str, Any]] | None = None, *, user_id: str,
            items: Iterable[Mapping[str, Any]] | None = None, external_id: str | None = None,
            thread_id: str | None = None, subtype: str = "transcript.ambient", visibility: str | None = None,
            _app: str | None = None) -> list[dict[str, Any]]:
        """写入一段对话（messages）或协议格式的原文（items，见 docs/data-model.md Item），返回每条的写入结果。

        messages 的每一条：{"role": "user" | 其他, "content": 文字, "at": 发生时间（可选，带时区偏移）, "name": 说话人（可选）}；
        role 是 user 的是用户本人说的。subtype 选素材类型：transcript.*（默认 transcript.ambient，录音转写）、
        chat.im（即时聊天）、agent.session（和 AI 助手的会话）；聊天和助手会话里 role 为 assistant / system / tool 的
        原样保留（助手归到这个 app 的 agent 人物），其余都算别人。同一个 external_id 再写一次是续写 / 覆盖。"""
        from kristal.api.capture.items import ItemsBatchRequest
        batch = [dict(x) for x in items or []]
        if messages is not None:
            batch.append(self._conversation(list(messages), external_id, thread_id, subtype, visibility))
        if not batch:
            raise ValueError("messages 和 items 至少给一个")
        out = self.services.items.write_batch(self._caller(user_id, _app), _req(ItemsBatchRequest, items=batch))
        return out["results"]

    @staticmethod
    def _conversation(messages: list[Mapping[str, Any]], external_id: str | None, thread_id: str | None,
                      subtype: str, visibility: str | None) -> dict[str, Any]:
        if not messages:
            raise ValueError("messages 不能为空")
        now = _now_local()
        keep = () if subtype.startswith("transcript.") else _AGENT_ROLES   # 转写里没有助手：其余都算别人
        msgs = []
        for i, m in enumerate(messages):
            role = m.get("role")
            role = role if role == "user" or role in keep else "participant"
            msg: dict[str, Any] = {"id": str(m.get("id") or f"m{i}"), "role": role, "at": m.get("at") or now,
                                   "content": [{"type": "text", "text": str(m["content"])}]}
            if role in ("user", "participant"):
                sender: dict[str, Any] = {"id": "user" if role == "user" else str(m.get("name") or m.get("role") or "other")}
                if m.get("name"):
                    sender["name"] = str(m["name"])
                if m.get("person_id"):
                    sender["person_id"] = m["person_id"]
                msg["sender"] = sender
            msgs.append(msg)
        item: dict[str, Any] = {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": subtype,
                                "external_id": external_id or f"conv-{uuid.uuid4().hex[:12]}",
                                "occurred_at": msgs[0]["at"], "payload": {"messages": msgs}}
        if thread_id:
            item["thread_id"] = thread_id
        if visibility:
            item["visibility"] = visibility
        return item

    def _target_users(self, user_id: str | None) -> list[str]:
        if user_id:
            return [user_id]
        with self._users_lock:
            users = set(self._known_users)
        q = self.runtime.queue
        if q is not None and hasattr(q, "active_users"):
            users |= q.active_users(self.account_domain)
        return sorted(users)

    def flush(self, timeout: float = 600, *, full: bool = False, horizon: float = 120,
              user_id: str | None = None, memory_types: list[str] | None = None) -> bool:
        """主动追平后台记忆生产（与 HTTP 的 POST /v1/memories:flush 同源）：
        强制闭合未收尾的素材线、追平各记忆类型的消费与前置提取游标、重建全部脏单元并刷新向量索引。
        平时后台维持 30 分钟级防抖合并节奏；调 flush 时无视静默与防抖窗口立即追平。
        full=True 时额外催熟并等待人物画像、画像解读、事件整理等长尾后台任务全部完成，适合测试和一次性导入。
        返回是不是在超时前做完了。"""
        from kristal.api.memory.flush import MemoryFlushRequest

        if self.runtime.pipeline is None:
            return True
        q = self.runtime.queue
        end = time.time() + timeout
        mf = self.services.memory_flush
        if mf is not None:
            req = _req(MemoryFlushRequest, memory_types=memory_types)
            while True:
                if time.time() >= end:
                    return False
                targets = self._target_users(user_id)
                running: list[tuple[str, str]] = []
                for uid in targets:
                    out = mf.flush(self._caller(uid), req)
                    if out["status"] == "failed":
                        return False
                    if out["status"] == "running":
                        running.append((uid, out["flush_id"]))
                if not running:
                    if set(self._target_users(user_id)) <= set(targets):
                        break
                    continue
                while running:
                    if time.time() >= end:
                        return False
                    still: list[tuple[str, str]] = []
                    for uid, fid in running:
                        st = mf.get_flush(self._caller(uid), fid)
                        if st["status"] == "failed":
                            return False
                        if st["status"] == "running":
                            still.append((uid, fid))
                    if still:
                        time.sleep(0.05)
                    running = still

        if q is None or not hasattr(q, "quiet"):
            return True

        if not full:
            check_horizon = 0.0 if mf is not None else horizon
            while time.time() < end:
                if q.quiet(check_horizon, _essential):
                    return True
                time.sleep(0.05)
            return False

        def _full_wanted(task) -> bool:
            if task.name in _MAINTENANCE_TASKS:
                return False
            if user_id and task.args.get("user_id") and task.args.get("user_id") != user_id:
                return False
            return True

        full_horizon = max(horizon, 365 * 86400.0)
        quiet_since: float | None = None
        while time.time() < end:
            if hasattr(q, "promote_due"):
                q.promote_due(_full_wanted)
            if q.quiet(full_horizon, _full_wanted):
                quiet_since = quiet_since or time.time()
                if time.time() - quiet_since >= 0.2:
                    return True
            else:
                quiet_since = None
            time.sleep(0.05)
        return False

    # ---------------- 读取 ----------------

    def context(self, user_id: str, query: str | None = None, *, conversation: Iterable[Mapping[str, str]] | None = None,
                recipe: str | None = None, memory_types: list[str] | None = None,
                time_range: Mapping[str, str] | None = None, include_segments: bool | None = None,
                purpose: str | None = None, _app: str | None = None) -> dict[str, Any]:
        """统一消费：按问题（可选）跨记忆类型组装上下文包（docs/api.md §7）。"""
        from kristal.api.memory.context import ContextQueryRequest
        req = _req(ContextQueryRequest, query=query, recipe=recipe, memory_types=memory_types, time_range=time_range,
                   include_segments=include_segments,
                   conversation=[dict(t) for t in conversation] if conversation else None,
                   access=Access(purpose=purpose) if purpose else None)
        return self.services.context.query(self._caller(user_id, _app), req)

    def memories(self, user_id: str, *, levels: list[str] | None = None, time_range: Mapping[str, str] | None = None,
                 limit: int | None = None, cursor: str | None = None, include_segments: bool = False,
                 _app: str | None = None) -> dict[str, Any]:
        """人生叙事按时间列出（日 / 月 / 年，docs/api.md §9）。"""
        from kristal.api.memory.types.life_timeline import LifeTimelineListRequest
        req = _req(LifeTimelineListRequest, levels=levels, time_range=time_range, limit=limit, cursor=cursor,
                   include_segments=include_segments or None)
        return self.services.life_timeline.list(self._caller(user_id, _app), req)

    def social_graph(self, user_id: str, *, tie_strengths: list[str] | None = None,
                     _app: str | None = None) -> dict[str, Any]:
        """社交图谱记忆的属性图视图 {nodes, edges}（docs/api.md §9.5）。"""
        from kristal.api.memory.types.social_graph import SocialGraphViewRequest
        req = _req(SocialGraphViewRequest, tie_strengths=tie_strengths)
        return self.services.social_graph.graph(self._caller(user_id, _app), req)

    def social_memories(self, user_id: str, *, tie_strengths: list[str] | None = None,
                        relation_query: str | None = None, limit: int | None = None, cursor: str | None = None,
                        include_segments: bool = False, _app: str | None = None) -> dict[str, Any]:
        """社交图谱角色记忆列表（docs/api.md §9.5）。"""
        from kristal.api.memory.types.social_graph import SocialGraphListRequest
        req = _req(SocialGraphListRequest, tie_strengths=tie_strengths, relation_query=relation_query, limit=limit,
                   cursor=cursor, include_segments=include_segments or None)
        return self.services.social_graph.list(self._caller(user_id, _app), req)

    def trace(self, user_id: str, memory_id: str, _app: str | None = None) -> dict[str, Any]:
        """溯源：任意记忆类型的 memory_id → 它的段 → 段的原文。"""
        from kristal.api.capture.items import ItemsGetRequest
        from kristal.api.memory.types.life_timeline import LifeTimelineGetRequest
        from kristal.api.memory.types.social_graph import SocialGraphGetRequest
        caller = self._caller(user_id, _app)
        got = self.services.life_timeline.get(caller, _req(LifeTimelineGetRequest, memory_ids=[memory_id],
                                                           include_segments=True))
        if not got.get("memories") and not got.get("withheld"):
            got = self.services.social_graph.get(caller, _req(SocialGraphGetRequest, memory_ids=[memory_id],
                                                              include_segments=True))
        ids = sorted({i["item_id"] for m in got.get("memories", []) for s in m.get("sources", [])
                      for i in s.get("items", [])})
        items = self.services.items.get_many(caller, ItemsGetRequest(item_ids=ids))["items"] if ids else []
        return {**got, "items": items}

    def persons(self, user_id: str, _app: str | None = None) -> dict[str, Any]:
        """这个用户的社交图谱里的人物。"""
        return self.services.persons.list(self._caller(user_id, _app), None, None, None, 100, None)

    def person(self, user_id: str, person_id: str = "me", _app: str | None = None) -> dict[str, Any]:
        """一个人物（含画像）；me 是用户本人。"""
        return self.services.persons.get(self._caller(user_id, _app), person_id)

    def audit(self, user_id: str, *, limit: int = 50, cursor: str | None = None, _app: str | None = None
              ) -> dict[str, Any]:
        """谁在什么时候读写了这个用户的哪些数据。"""
        return self.services.observe.audit(self._caller(user_id, _app), None, None, None, None, None, limit, cursor)

    def delete_user(self, user_id: str) -> dict[str, Any]:
        """注销：删除这个用户的全部原文、观察、记忆、人物。"""
        from kristal.api.platform.admin import UserDeleteRequest
        with self._users_lock:
            self._known_users.discard(user_id)
        return self.services.admin.delete_user(UserDeleteRequest(account_domain=self.account_domain, user_id=user_id))

    # ---------------- 生命周期 ----------------

    def close(self) -> None:
        if getattr(self, "_closed", True):
            return
        self._closed = True
        self.runtime.stop()
        self.infra.close()

    def __enter__(self) -> "Kristal":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __del__(self) -> None:  # 忘了 close：至少把租约放掉
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass


class _AppView:
    """Kristal.app(...) 返回的视图：同一个实例，换一个 app 的身份调用。"""

    def __init__(self, k: Kristal, app_id: str):
        self._k, self.app_id = k, app_id

    def add(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return self._k.add(*a, _app=self.app_id, **kw)

    def flush(self, *a: Any, **kw: Any) -> bool:
        return self._k.flush(*a, **kw)

    def context(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.context(*a, _app=self.app_id, **kw)

    def memories(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.memories(*a, _app=self.app_id, **kw)

    def social_graph(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.social_graph(*a, _app=self.app_id, **kw)

    def social_memories(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.social_memories(*a, _app=self.app_id, **kw)

    def trace(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.trace(*a, _app=self.app_id, **kw)

    def persons(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.persons(*a, _app=self.app_id, **kw)

    def audit(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return self._k.audit(*a, _app=self.app_id, **kw)
