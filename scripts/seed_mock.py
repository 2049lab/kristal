"""共享存储（MEM_SERVER_STORAGE=mysql）下维护 mock 数据：只动 mock_data 里的 demo 账号域和两个 mock app。

    python scripts/seed_mock.py           # 写入（按 ID 覆盖写，可重复执行）
    python scripts/seed_mock.py --clean   # 删除 demo 账号域的全部数据和两个 mock app

内存存储下服务启动时自动加载 mock 数据，不需要这个脚本。社交图谱暂留在每个进程的内存里，各自启动时加载。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from mem_server.api.platform.admin import UserDeleteRequest  # noqa: E402
from mem_server.infrastructure.mock.seed import load_seed  # noqa: E402
from mem_server.starter.config import Settings  # noqa: E402
from mem_server.starter.infra import build_infra  # noqa: E402
from mem_server.starter.runtime import build_runtime  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clean", action="store_true")
    args = ap.parse_args()
    os.environ["MEM_SERVER_STORAGE"] = "mysql"
    os.environ["MEM_SERVER_PIPELINE"] = "off"  # mock 原文不进入观察层（mock_data/README.md）
    s = Settings(mock_data_dir=None)
    infra = build_infra(s)
    rt = build_runtime(s, infra, s.public_base_url.rstrip("/") + s.base_path)
    ctx = rt.services.ctx
    mock = ROOT / "mock_data"
    apps = [a["app_id"] for a in json.loads((mock / "apps.json").read_text(encoding="utf-8"))["apps"]]
    users = {json.loads((mock / "items.json").read_text(encoding="utf-8")).get("user_id"), "u_bob"}
    if args.clean:
        for u in users:
            rt.services.admin.delete_user(UserDeleteRequest(account_domain="demo", user_id=u))
        db = infra.mysql
        with db.transaction() as tx:
            for t in ("changes", "audits"):
                tx.execute(f"DELETE FROM {db.table(t)} WHERE account_domain=%s", ("demo",))
            for t in ("apps", "app_keys", "app_profiles"):
                tx.execute(f"DELETE FROM {db.table(t)} WHERE app_id IN ({','.join(['%s'] * len(apps))})", tuple(apps))
        print(f"已清理 demo 账号域：用户 {sorted(users)}，app {apps}（类型和 origin 是平台配置，保留）")
    else:
        summary = load_seed(ctx, mock)
        print(f"已写入 mock 数据：{summary}")
    infra.close()


if __name__ == "__main__":
    main()
