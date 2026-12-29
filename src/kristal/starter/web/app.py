"""应用工厂：组装配置、日志、切面、服务和路由。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from loguru import logger


from kristal import __version__
from kristal.infrastructure.telemetry import langfuse, trace

from ..config import Settings
from ..infra import build_infra
from ..log_setup import setup_telemetry
from ..runtime import build_runtime
from . import middleware
from .controllers.access import authorization, tokens
from .controllers.capture import blobs, items
from .controllers.graph import identity, persons
from .controllers.memory import context, flush
from .controllers.memory.types import life_timeline, social_graph
from .controllers.observation import segments
from .controllers.platform import admin, config, observe, users, workbench


DESCRIPTION = """Kristal 的 HTTP 接口。字段和规则以仓库里的 `docs/api.md` 为准。

**根路径**：全部接口都在 `__BASE_PATH__` 之下，签名的 PATH 也包含它。

**响应结构**：所有响应都是 `{code, msg, data, __TRACE_FIELD__}`，`code` 为 0 表示成功；下面每个接口的响应模型描述的是 `data`。

**认证**：默认 strict，每个请求用 app 的 AK/SK 签名（docs/api.md §1.1，`KristalClient` 会代为签名）；管理接口用
`X-Admin-Token`（服务端配置 `KRISTAL_ADMIN_TOKEN`）。可视化只读记忆工作台位于 `__BASE_PATH__/workbench`。

**链路 ID**：可传请求头 `__TRACE_HEADER__`，服务沿用；不传由服务生成。响应头和响应体里都有，排查问题时提供它。"""

TAGS = [{"name": n, "description": d} for n, d in [
    ("令牌", "后端用 AK/SK 换短期令牌给客户端"), ("文件", "申请上传 → PUT 到对象存储 → 通知完成；或登记已有对象"),
    ("写入", "批量写入、改密级、重新处理、用 external_id 换 item_id"), ("溯源", "按条件分页查询或按记忆出处读原文"),
    ("观察段", "按类型、人物、素材线与时间范围查询成段观察信息"),
    ("删除", "进入观察层的原文（证据）不能删"), ("上下文包", "通用入口：按组合规则跨记忆类型组装上下文"),
    ("人生叙事", "人生叙事的专属接口：按时间和层级列出、逐级下钻、生产状态"),
    ("社交图谱记忆", "社交图谱记忆的专属接口：按亲疏与活跃度列出角色记忆、按人物或 ID 读取、属性图视图"),
    ("授权", "票据、数据目录、权限设置"),
    ("配置", "app 列表、Profile、类型、origin"), ("人物", "社交图谱：人物、样本、关系、订正归属；用户本人用 me"),
    ("观测", "变更流、审计"), ("管理", "平台用：X-Admin-Token"),
    ("记忆工作台", "只读浏览与排查：支持第一方 app 的 AK/SK 或 X-Admin-Token"),
    ("文件存储", "没配 S3 时文件内容的上传、下载地址"),
    ("运维", "健康检查")]]


def _start_worker(app: FastAPI) -> None:
    """后台部分（starter/runtime.Runtime.start）：单机的巡检；多实例的消费线程和巡检，和接口共用同一个运行时。"""
    app.state.runtime.start(app.state.settings, app.state.infra)


def _shutdown(app: FastAPI) -> None:
    app.state.runtime.stop()


def create_app(settings: Settings | None = None, *, infra=None, task_queue=None,
               master_key=None, field_cipher=None) -> FastAPI:
    """所有路径（接口、文档页、工作台、文件存储、健康检查）都挂在 settings.base_path 下，网关按前缀整体转发。
    infra / task_queue / master_key / field_cipher：供外部发行版注入自定义连接池、外部消息队列与 KMS 主密钥。"""
    settings = settings or Settings()
    setup_telemetry(settings)
    base = settings.base_path
    desc = (DESCRIPTION.replace("__BASE_PATH__", base or "/")
            .replace("__TRACE_HEADER__", trace.HEADER)
            .replace("__TRACE_FIELD__", trace.FIELD))
    app = FastAPI(
        title="Kristal", version=__version__, description=desc, openapi_tags=TAGS,
        docs_url=f"{base}/docs", redoc_url=f"{base}/redoc", openapi_url=f"{base}/openapi.json",
        swagger_ui_parameters={"persistAuthorization": True, "displayRequestDuration": True,
                               "docExpansion": "none", "filter": True})
    app.state.settings = settings
    if settings.auth_mode == "relaxed":
        logger.warning("认证是宽松模式（KRISTAL_AUTH_MODE=relaxed）：不验签，只能用于本地开发和测试")
    elif not settings.admin_token:
        logger.warning("没有配置 KRISTAL_ADMIN_TOKEN：管理接口（注册 app、注销用户等）不可用")
    # 本地文件存储的上传、下载地址同样在前缀下
    service_url = settings.public_base_url.rstrip("/") + base
    # 基础设施连接：懒加载，这里不触网；按 KRISTAL_STORAGE / PIPELINE / LLM_PROVIDER 组装运行时
    app.state.infra = infra if infra is not None else build_infra(settings)
    app.state.runtime = build_runtime(
        settings, app.state.infra, service_url, task_queue=task_queue,
        master_key=master_key, field_cipher=field_cipher,
    )
    app.state.services = app.state.runtime.services
    app.router.on_startup.append(lambda: _start_worker(app))
    app.router.on_shutdown.append(lambda: _shutdown(app))
    app.router.on_shutdown.append(app.state.infra.close)
    app.router.on_shutdown.append(langfuse.shutdown)
    middleware.install(app, base)
    # identity 要在 persons 之前：它的固定路径会被 /v1/person/{person_id} 吃掉
    for module in (tokens, blobs, items, segments, context, flush, life_timeline, social_graph, identity, persons,
                   authorization, config, observe, users, admin, workbench):
        app.include_router(module.router, prefix=base)
    app.include_router(blobs.oss, prefix=base)

    bench_html = ((Path(__file__).parent / "static" / "workbench.html").read_text(encoding="utf-8")
                  .replace("__BASE_PATH__", base)
                  .replace("__TRACE_HEADER__", trace.HEADER)
                  .replace("__TRACE_FIELD__", trace.FIELD))

    @app.get(f"{base}/", include_in_schema=False)
    def root_redirect():
        return RedirectResponse(url=f"{base}/workbench", status_code=307)

    @app.get(f"{base}/workbench", include_in_schema=False)
    def workbench_page():
        """记忆工作台（docs/api.md §14）：可视化只读浏览各记忆类型、社交图谱、人生事件、本我画像与观察层素材段。"""
        return HTMLResponse(bench_html)

    @app.get(f"{base}/healthz", tags=["运维"], summary="健康检查")
    def healthz(request: Request):
        plan = app.state.runtime.plan
        return {"code": 0, "msg": "ok", "data": {"status": "ok", "auth_mode": settings.auth_mode,
                                                 "storage": plan.storage, "pipeline": plan.pipeline,
                                                 "deployment": plan.deployment},
                trace.FIELD: middleware.trace_id_of(request)}


    logger.info("kristal 启动 auth_mode={} base_path={} mock_data={} infra={}",
                settings.auth_mode, base or "/", settings.mock_data_dir, app.state.infra.enabled())
    return app
