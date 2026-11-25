"""令牌：后端用 AK/SK 换绑定 app 和用户的短期令牌。"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from mem_server.api.access.tokens import TokenRequest
from mem_server.api.common import SCOPES, Caller
from mem_server.domain import timeutil
from mem_server.domain.errors import forbidden, invalid_request
from mem_server.domain.models import TokenRecord

from ..support import AppContext, require_user


class TokenAppService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    def issue(self, caller: Caller, req: TokenRequest) -> dict:
        if not caller.is_aksk:
            raise forbidden("只接受 AK/SK 调用")
        domain, user = require_user(caller)
        bad = [s for s in req.scopes if s not in SCOPES]
        if bad or not req.scopes:
            raise invalid_request("scopes 里有不存在的取值", invalid=bad)
        token = self.ctx.ids.secret("tok")
        exp = time.time() + req.ttl_seconds
        exp_iso = timeutil.iso(datetime.fromtimestamp(exp, timezone.utc))
        scopes = list(dict.fromkeys(req.scopes))
        self.ctx.tokens.save(TokenRecord(token, caller.app_id, domain, user, scopes, exp, exp_iso))
        return {"token": token, "expires_at": exp_iso, "scopes": scopes}
