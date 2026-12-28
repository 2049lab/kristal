"""核心包（pip install kristal，不带任何可选依赖）就能当库用：把可选依赖全部挡掉，在子进程里跑一遍写入 → 生成 → 读取。"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

OPTIONAL = ["fastapi", "starlette", "uvicorn", "sqlalchemy", "pymysql", "redis", "boto3", "botocore", "pymilvus",
            "langfuse", "openai", "pypinyin", "lunar_python", "numpy", "mem0", "qdrant_client", "posthog",
            "graphiti_core", "falkordb", "neo4j", "timem"]


def test_core_install_runs_the_library_without_optional_dependencies(tmp_path):
    script = textwrap.dedent(f"""
        import importlib.abc, sys
        class Block(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                if name.split(".")[0] in {OPTIONAL!r}:
                    raise ImportError("blocked: " + name)
        sys.meta_path.insert(0, Block())
        from kristal import Kristal
        with Kristal(data_dir={str(tmp_path)!r}, storage="auto", pipeline="auto", llm_provider="mock",
                     pipeline_story_debounce_seconds=2) as k:
            k.add([{{"role": "user", "content": "今天定了发布计划。", "at": "2026-11-20T09:00:00+08:00"}}], user_id="u")
            assert k.flush(120)
            assert k.memories("u")["memories"]
            assert k.context("u", "发布")["sections"][0]["memories"]
        leaked = sorted(m for m in sys.modules if m.split(".")[0] in {OPTIONAL!r})
        assert not leaked, leaked
        print("OK")
    """)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "KRISTAL_CONFIG": str(Path(tmp_path) / "none.toml")}
    (tmp_path / "none.toml").write_text("", encoding="utf-8")
    r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=300, env=env,
                       cwd=tmp_path)
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr[-3000:]
