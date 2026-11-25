"""读接口吞吐：N 个线程持续打几类读接口（上下文包、叙事列表、带问题检索、人物列表、溯源），统计每类的次数、错误、延迟。

    python scripts/read_bench.py --base http://127.0.0.1:8000 --ak ak_mock_assistant --user u_alice [--threads 16] [--seconds 30]

服务端用 relaxed 认证时只要 AK；strict 时加 --sk，用 KristalClient 签名。
"""

from __future__ import annotations

import argparse
import random
import statistics
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx  # noqa: E402

CALLS = [
    ("上下文包", "POST", "/v1/context:query", {}),
    ("带问题检索", "POST", "/v1/context:query", {"query": "最近在忙什么"}),
    ("叙事列表", "POST", "/v1/memories/life_timeline:list", {"levels": ["day", "month"], "limit": 20}),
    ("人物列表", "GET", "/v1/person/list", None),
    ("变更流", "GET", "/v1/changes", None),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True, help="可以给多个，逗号分隔：请求轮流打到各实例")
    ap.add_argument("--ak", required=True)
    ap.add_argument("--user", required=True)
    ap.add_argument("--threads", type=int, default=16)
    ap.add_argument("--seconds", type=float, default=30)
    args = ap.parse_args()
    bases = args.base.split(",")
    stats: dict[str, list[float]] = {c[0]: [] for c in CALLS}
    errors: dict[str, int] = {c[0]: 0 for c in CALLS}
    lock = threading.Lock()
    end = time.time() + args.seconds
    h = {"X-App-Key": args.ak, "X-User-Id": args.user}

    def worker(i: int) -> None:
        cli = httpx.Client(timeout=60)
        while time.time() < end:
            name, method, path, body = random.choice(CALLS)
            t0 = time.perf_counter()
            try:
                r = cli.request(method, bases[i % len(bases)] + path, headers=h, json=body)
                ok = r.status_code == 200 and r.json().get("code") == 0
            except httpx.HTTPError:
                ok = False
            dt = (time.perf_counter() - t0) * 1000
            with lock:
                (stats[name].append(dt) if ok else None)
                errors[name] += 0 if ok else 1
        cli.close()

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(args.threads)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    total = sum(len(v) for v in stats.values())
    print(f"{args.threads} 线程 × {args.seconds:.0f}s，{len(bases)} 个实例：成功 {total} 次，约 {total / args.seconds:.0f} 次/秒，"
          f"错误 {sum(errors.values())}")
    for name, v in stats.items():
        if v:
            q = statistics.quantiles(v, n=100)
            print(f"  {name:<6} n={len(v):<6} p50={q[49]:7.1f}ms p95={q[94]:7.1f}ms p99={q[98]:7.1f}ms 错误={errors[name]}")
    return 0 if not sum(errors.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
