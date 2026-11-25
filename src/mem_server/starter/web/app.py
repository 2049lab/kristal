"""应用工厂：组装配置、日志、切面、服务和路由。"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from loguru import logger


from mem_server.domain.errors import DomainError
from mem_server.infrastructure.telemetry import langfuse, trace

from ..config import Settings
from ..infra import build_infra
from ..log_setup import setup_telemetry
from ..runtime import build_runtime
from . import middleware
from .controllers.access import authorization, tokens
from .controllers.capture import blobs, items
from .controllers.graph import identity, persons
from .controllers.memory import context
from .controllers.memory.types import life_timeline
from .controllers.platform import admin, config, observe, workbench


DESCRIPTION = """v1 接口协议的 **mock 实现**：数据在内存里，重启即恢复成 `mock_data/`。字段和规则以仓库里的 `docs/api.md` 为准。

**根路径**：全部接口都在 `__BASE_PATH__` 之下，签名的 PATH 也包含它。

**响应结构**：所有响应都是 `{code, msg, data, xrayTraceId}`，`code` 为 0 表示成功；下面每个接口的响应模型描述的是 `data`。

**链路 ID**：可传请求头 `xrayTraceId`，服务沿用；不传由服务生成。响应头和响应体里都有，排查问题时提供它。

**怎么调**：点右上角 **Authorize**，填 `AK` = `ak_mock_assistant`、`UserId` = `u_alice`（默认 relaxed 模式只校验 AK）；
管理接口填 `Admin`。之后每个接口点 **Try it out** 直接发请求。按流程点的试用台在 `__BASE_PATH__/playground`。

**试一遍授权流程**：`GET /v1/items/itm_103`（银行来电，密级 once）拿到 `withheld[0].ticket` →
`POST /v1/tickets:approve` 填 `{"level":"once","grants":[{"ticket":"tk_…","all":true}]}` →
`POST /v1/tickets/{ticket_id}:read` 取回。"""

TAGS = [{"name": n, "description": d} for n, d in [
    ("令牌", "后端用 AK/SK 换短期令牌给客户端"), ("文件", "申请上传 → PUT 到对象存储 → 通知完成；或登记已有对象"),
    ("写入", "批量写入、改密级、重新处理、用 external_id 换 item_id"), ("溯源", "按记忆的出处读原文"),
    ("删除", "进入观察层的原文（证据）不能删"), ("上下文包", "通用入口：按组合规则跨记忆类型组装上下文"),
    ("人生叙事", "人生叙事的专属接口：按时间和层级列出、逐级下钻、生产状态"), ("授权", "票据、数据目录、权限设置"),
    ("配置", "app 列表、Profile、类型、origin"), ("人物", "社交图谱：人物、样本、关系、订正归属；用户本人用 me"),
    ("观测", "变更流、审计"), ("管理", "平台用：X-Admin-Token"), ("记忆工作台", "内部排查用：第一方 app 的 AK/SK，只读"), ("mock OSS", "mock 的文件上传、下载地址"),
    ("运维", "健康检查")]]


def _start_worker(app: FastAPI) -> None:
    """PIPELINE=mq：在本进程里起消费线程和巡检（starter/worker.py），和接口共用同一个运行时。"""
    s = app.state.settings
    if s.pipeline == "mq" and s.worker_enabled:
        from ..worker import Worker
        app.state.worker = Worker(s, app.state.runtime, app.state.infra)
        app.state.worker.start()


def _shutdown(app: FastAPI) -> None:
    worker = getattr(app.state, "worker", None)
    if worker is not None:
        worker.stop()
        app.state.worker = None
    queue = getattr(app.state.runtime, "queue", None)
    if queue is not None and hasattr(queue, "close"):
        queue.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    """所有路径（接口、文档页、试用台、mock OSS、健康检查）都挂在 settings.base_path 下，网关按前缀整体转发。"""
    settings = settings or Settings()
    setup_telemetry(settings)
    base = settings.base_path
    app = FastAPI(
        title="mem0 plus（mock）", version="0.1.0", description=DESCRIPTION.replace("__BASE_PATH__", base or "/"), openapi_tags=TAGS,
        docs_url=f"{base}/docs", redoc_url=f"{base}/redoc", openapi_url=f"{base}/openapi.json",
        swagger_ui_parameters={"persistAuthorization": True, "displayRequestDuration": True,
                               "docExpansion": "none", "filter": True})
    app.state.settings = settings
    # mock OSS 的上传、下载地址同样在前缀下
    service_url = settings.public_base_url.rstrip("/") + base
    # 基础设施连接：懒加载，这里不触网；按 MEM_SERVER_STORAGE / PIPELINE / LLM_PROVIDER 组装运行时
    app.state.infra = build_infra(settings)
    app.state.runtime = build_runtime(settings, app.state.infra, service_url)
    app.state.services = app.state.runtime.services
    app.router.on_startup.append(lambda: _start_worker(app))
    app.router.on_shutdown.append(lambda: _shutdown(app))
    app.router.on_shutdown.append(app.state.infra.close)
    app.router.on_shutdown.append(langfuse.shutdown)
    middleware.install(app, base)
    # identity 要在 persons 之前：它的固定路径会被 /v1/person/{person_id} 吃掉
    for module in (tokens, blobs, items, context, life_timeline, identity, persons, authorization, config, observe,
                   admin, workbench):
        app.include_router(module.router, prefix=base)
    app.include_router(blobs.oss, prefix=base)

    @app.get(f"{base}/healthz", tags=["运维"], summary="健康检查")
    def healthz(request: Request):
        return {"code": 0, "msg": "ok", "data": {"status": "ok", "auth_mode": settings.auth_mode,
                                                 "storage": settings.storage, "pipeline": settings.pipeline},
                trace.HEADER: middleware.trace_id_of(request)}

    page = (Path(__file__).parent / "static" / "playground.html").read_text(encoding="utf-8")

    page = page.replace("__BASE_PATH__", base)

    @app.get(f"{base}/playground", include_in_schema=False)
    def playground():
        return HTMLResponse(page.replace("__MODE__", ""))

    bench = (Path(__file__).parent / "static" / "workbench.html").read_text(encoding="utf-8").replace("__BASE_PATH__", base)

    @app.get(f"{base}/workbench", include_in_schema=False)
    def workbench_page():
        """记忆工作台（api.md §13）：按用户查叙事、事件、人物画像、段，原始数据和自然语言阐述两种视图。"""
        return HTMLResponse(bench)

    @app.get(f"{base}/playground/sayver", include_in_schema=False)
    def playground_sayver():
        """接入方 Sayver 的联调页：同一个试用台，只留它的流程，身份用页面上填的 AK / SK / 用户 ID（浏览器里签名）。"""
        return HTMLResponse(page.replace("__MODE__", "sayver"))

    @app.post(f"{base}/mock/reset", tags=["运维"], summary="（mock）恢复成 mock_data 的初始数据（只在内存存储下可用）")
    def reset(request: Request):
        if settings.storage != "memory":
            raise DomainError(409, "conflict", "共享存储下不提供重置：用 scripts/seed_mock.py 维护 mock 数据")
        _shutdown(app)
        app.state.runtime = build_runtime(settings, app.state.infra, service_url)
        app.state.services = app.state.runtime.services
        logger.info("mock 数据已重置")
        return {"code": 0, "msg": "ok", "data": None, trace.HEADER: middleware.trace_id_of(request)}

    logger.info("mem-server 启动 auth_mode={} base_path={} mock_data={} infra={} xhs_env={} xhs_service={}",
                settings.auth_mode, base or "/", settings.mock_data_dir, app.state.infra.enabled(),
                os.environ.get("XHS_ENV", "-"), os.environ.get("XHS_SERVICE", "-"))
    return app
