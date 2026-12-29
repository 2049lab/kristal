"""认证：AK/SK 签名、短期令牌、平台管理凭证，产出 api 层的 Caller。"""

from __future__ import annotations

import time

from fastapi import Depends, Request, Security
from fastapi.security import APIKeyHeader, HTTPBearer

from kristal.api.common import Caller
from kristal.application.container import Services
from kristal.domain.errors import forbidden, invalid_request, unauthorized
from kristal.infrastructure import signing
from kristal.infrastructure.telemetry import trace

from ..config import Settings


# 只用于在 /docs 生成 Authorize 按钮；真正的校验在下面按请求头完成
APP_KEY = APIKeyHeader(name="X-App-Key", scheme_name="AK", auto_error=False,
                       description="AK/SK 调用：AK")
USER_ID = APIKeyHeader(name="X-User-Id", scheme_name="UserId", auto_error=False,
                       description="AK/SK 调用时操作哪个用户的数据；令牌调用不用填")
BEARER = HTTPBearer(scheme_name="Token", auto_error=False, description="短期令牌：POST /v1/tokens 换取")
ADMIN_TOKEN = APIKeyHeader(name="X-Admin-Token", scheme_name="Admin", auto_error=False,
                           description="管理接口凭证")


def services(request: Request) -> Services:
    return request.app.state.services


def settings(request: Request) -> Settings:
    return request.app.state.settings


async def _aksk(request: Request, svc: Services, cfg: Settings) -> Caller:
    ctx = svc.ctx
    ak = request.headers.get("X-App-Key", "")
    key = ctx.apps.get_key(ak)
    if key is None or key.status != "active":
        raise unauthorized("invalid_signature", "AK 不存在或已停用")
    user_id = request.headers.get("X-User-Id") or None
    if cfg.auth_mode == "strict":
        ts = request.headers.get("X-Timestamp", "")
        nonce = request.headers.get("X-Nonce", "")
        sig = request.headers.get("X-Signature", "")
        if not ts.isdigit() or abs(time.time() - int(ts)) > cfg.timestamp_skew_seconds:
            raise unauthorized("timestamp_out_of_range", "X-Timestamp 与服务器时间相差过大")
        body = await request.body()
        canon = signing.canonical_string(request.method, request.url.path,
                                         list(request.query_params.multi_items()), user_id or "", ts, nonce, body)
        if not signing.verify(key.sk, canon, sig):
            raise unauthorized("invalid_signature", "签名校验失败")
        # 验签通过后再占用 nonce：多副本共享（Redis SET NX），时间窗内重复即重放
        if not nonce or not ctx.nonces.claim(f"{ak}:{nonce}", cfg.timestamp_skew_seconds):
            raise unauthorized("nonce_reused", "X-Nonce 为空或在时间窗内重复")
    app = ctx.app(key.app_id)
    return Caller(key.app_id, app.account_domain if app else "", user_id, None, "aksk")


async def caller(request: Request, svc: Services = Depends(services), cfg: Settings = Depends(settings),
                 _ak: str | None = Security(APP_KEY), _user: str | None = Security(USER_ID),
                 _bearer=Security(BEARER)) -> Caller:
    ctx = svc.ctx
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        rec = ctx.tokens.get(auth.removeprefix("Bearer ").strip())
        if rec is None:
            raise unauthorized("invalid_token", "令牌无效")
        if rec.expires_at < time.time():
            raise unauthorized("token_expired", "令牌已过期，请向后端重新申请")
        app = ctx.app(rec.app_id)
        c = Caller(rec.app_id, app.account_domain if app else "", rec.user_id, frozenset(rec.scopes), "token")
    elif request.headers.get("X-App-Key"):
        c = await _aksk(request, svc, cfg)
    else:
        raise unauthorized("invalid_signature", "缺少认证信息：AK/SK 签名或 Bearer 令牌")
    app = ctx.app(c.app_id)
    if app is None or app.status != "active":
        raise forbidden("app 已停用")
    request.state.app_id, request.state.user_id = c.app_id, c.user_id or "-"
    trace.annotate(user=f"{c.account_domain}:{c.user_id}" if c.user_id else "")  # 之后的日志、模型调用都带上用户
    if c.user_id:  # 用户第一次出现时自动建好他的 user 人物（concepts §8.1）
        svc.ctx.people.touch_me(c.account_domain, c.user_id)
    return c


async def admin(request: Request, cfg: Settings = Depends(settings), _t: str | None = Security(ADMIN_TOKEN)) -> None:
    token = request.headers.get("X-Admin-Token", "")
    if cfg.admin_token:
        if token != cfg.admin_token:
            raise unauthorized("invalid_token", "平台管理凭证无效")
    elif cfg.auth_mode == "strict" or not token:
        raise unauthorized("invalid_token", "缺少平台管理凭证 X-Admin-Token")
    request.state.app_id = "admin"


async def workbench_auth(request: Request, svc: Services = Depends(services), cfg: Settings = Depends(settings),
                         _ak: str | None = Security(APP_KEY), _t: str | None = Security(ADMIN_TOKEN)
                         ) -> tuple[str | None, str | None]:
    """记忆工作台（docs/api.md §14）：支持第一方 AK/SK 签名（锁定自身账号域）或 X-Admin-Token（按参数切换账号域）。
    不接受客户端 Bearer 令牌，也不触发 touch_me 写库。返回 (锁定的 account_domain 或 None, caller app_id 或 None)。"""
    if request.headers.get("X-Admin-Token"):
        await admin(request, cfg)
        uid = request.query_params.get("user_id") or ""
        dom = request.query_params.get("account_domain") or ""
        request.state.user_id = uid or "-"
        if uid:
            trace.annotate(user=f"{dom}:{uid}" if dom else uid)
        return None, None
    if request.headers.get("X-App-Key"):
        c = await _aksk(request, svc, cfg)
        app = svc.ctx.app(c.app_id)
        if app is None or app.status != "active":
            raise forbidden("app 已停用")
        if not app.first_party:
            raise forbidden("记忆工作台只给第一方 app（trust=first_party）")
        uid = request.query_params.get("user_id") or ""
        request.state.app_id, request.state.user_id = c.app_id, uid or "-"
        if uid:
            trace.annotate(user=f"{c.account_domain}:{uid}" if c.account_domain else uid)
        return c.account_domain, c.app_id
    raise unauthorized("invalid_signature", "记忆工作台需要第一方 AK/SK 签名或 X-Admin-Token")


async def user_deleter(request: Request, svc: Services = Depends(services), cfg: Settings = Depends(settings),
                       _ak: str | None = Security(APP_KEY), _user: str | None = Security(USER_ID)) -> Caller:
    """用户注销（docs/api.md `POST /v1/users:delete`）：只认完整签名的 AK/SK，只给配置里开通了注销的 app；
    relaxed 模式下 X-User-Id 不受签名保护，不开放。不走 caller()：不能顺手给要注销的用户建 me 人物。"""
    if cfg.auth_mode != "strict":
        raise forbidden("用户注销只在 strict 签名模式下开放")
    if not request.headers.get("X-App-Key"):
        raise unauthorized("invalid_signature", "用户注销只认 AK/SK 签名")
    c = await _aksk(request, svc, cfg)
    app = svc.ctx.app(c.app_id)
    if app is None or app.status != "active":
        raise forbidden("app 已停用")
    if c.app_id not in cfg.user_deletion_apps:
        raise forbidden("这个 app 没有开通用户注销")
    if not c.user_id:
        raise invalid_request("要注销哪个用户：请带 X-User-Id")
    request.state.app_id, request.state.user_id = c.app_id, c.user_id
    trace.annotate(user=f"{c.account_domain}:{c.user_id}")
    return c
