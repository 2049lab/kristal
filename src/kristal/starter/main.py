"""启动入口：`kristal` 命令或 `python -m kristal.starter.main`。"""

from __future__ import annotations

import uvicorn

from .config import Settings
from .infra import export_platform_env


def run() -> None:
    export_platform_env()  # 本地开发：把 .env 里的 XHS_* / EDS_* 交给公司 SDK；线上由平台注入
    s = Settings()
    uvicorn.run("kristal.starter.web.app:create_app", factory=True, host=s.host, port=s.port, log_level="warning",
                workers=max(1, s.web_workers))


if __name__ == "__main__":
    run()
