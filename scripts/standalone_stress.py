"""单机部署的并发压测：多个线程同时给多个用户写对话，后台多线程处理，核对每条原文都处理完、每个用户都有叙事、日志里没有错误。

    python scripts/standalone_stress.py [--users 8] [--convs 6] [--threads 8] [--llm mock]

数据写到一个临时目录（SQLite），用 mock 模型（不调外部）；--llm config 时用配置里的真实模型。
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from kristal import Kristal  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=8)
    ap.add_argument("--convs", type=int, default=6, help="每个用户几段对话（分在不同的日子）")
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--llm", default="mock")
    ap.add_argument("--timeout", type=float, default=600)
    args = ap.parse_args()
    data = Path(tempfile.mkdtemp(prefix="kristal-stress-"))
    errors: list[str] = []
    lock = threading.Lock()
    with Kristal(data_dir=data, storage="auto", pipeline="auto", llm_provider=args.llm,
                 pipeline_story_debounce_seconds=3) as k:
        from loguru import logger
        logger.add(lambda m: errors.append(m) if m.record["level"].no >= 40 else None, level="ERROR")

        def write(u: int, c: int) -> str:
            day = f"2026-11-{10 + c:02d}"
            msgs = [{"role": "user", "content": f"用户{u}第{c}天：今天把第{c}件事定下来了。", "at": f"{day}T09:00:00+08:00"},
                    {"role": "assistant", "content": "进展怎么样？", "at": f"{day}T09:01:00+08:00"},
                    {"role": "user", "content": f"还行，第{c}件事下周继续推进。", "at": f"{day}T09:02:00+08:00"}]
            r = k.add(msgs, user_id=f"u{u}", external_id=f"u{u}-c{c}")[0]
            with lock:
                pass
            return r["status"]

        t0 = time.time()
        with ThreadPoolExecutor(args.threads) as ex:
            statuses = list(ex.map(lambda x: write(*x), [(u, c) for u in range(args.users) for c in range(args.convs)]))
        t_write = time.time() - t0
        done = k.flush(args.timeout)
        t_all = time.time() - t0
        db = k.runtime.db
        left = db.fetch_one(f"SELECT COUNT(*) n FROM {db.table('items')} WHERE segmenting_status IN ('pending','running')")["n"]
        per_user = [len(k.memories(f"u{u}", limit=100)["memories"]) for u in range(args.users)]
    n = args.users * args.convs
    ok = (statuses.count("accepted") == n and done and left == 0 and all(x == args.convs for x in per_user)
          and not errors)
    print(f"写入 {n} 段对话（{args.threads} 线程）用时 {t_write:.1f}s，全部处理完用时 {t_all:.1f}s，flush={done}")
    print(f"accepted={statuses.count('accepted')} 未处理完的原文={left} 每个用户的日叙事数={per_user} 错误日志={len(errors)}")
    for e in errors[:5]:
        print("  ", str(e)[:300])
    print("通过" if ok else "失败", data)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
