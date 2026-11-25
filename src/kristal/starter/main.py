"""命令行入口：`kristal serve`（HTTP 服务；不带子命令也是它）、`kristal worker`、`kristal version`。

`kristal serve` 要装 kristal[server]。配置照常读 KRISTAL_* 环境变量、.env 和 kristal.toml；--config 指定主配置文件。
"""

from __future__ import annotations

import argparse
import os
import sys


def _serve(args: argparse.Namespace) -> None:
    try:
        import uvicorn
    except ImportError:
        sys.exit('kristal serve 需要 HTTP 服务的依赖：pip install "kristal[server]"')
    from .config import Settings
    s = Settings()
    uvicorn.run("kristal.starter.web.app:create_app", factory=True, host=args.host or s.host, port=args.port or s.port,
                log_level="warning", workers=max(1, args.workers or s.web_workers))


def _worker(args: argparse.Namespace) -> None:
    from .worker import run
    run()


def run(argv: list[str] | None = None) -> None:
    from kristal import __version__
    p = argparse.ArgumentParser(prog="kristal", description="Kristal: a multi-faceted memory framework for AI")
    p.add_argument("--config", help="主配置文件（kristal.toml），等同 KRISTAL_CONFIG")
    sub = p.add_subparsers(dest="cmd")
    serve = sub.add_parser("serve", help="启动 HTTP 服务（单机部署时也在这个进程里做后台处理）")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    serve.add_argument("--workers", type=int, help="web 进程数（多实例部署才能大于 1）")
    sub.add_parser("worker", help="只做后台处理、不对外提供接口（多实例部署单独扩容用）")
    sub.add_parser("version", help="打印版本")
    args = p.parse_args(argv)
    if args.config:
        os.environ["KRISTAL_CONFIG"] = args.config
    if args.cmd == "version":
        print(__version__)
    elif args.cmd == "worker":
        _worker(args)
    else:
        if args.cmd is None:
            args.host = args.port = args.workers = None
        _serve(args)


if __name__ == "__main__":
    run()
