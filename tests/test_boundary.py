"""分层守护：domain 不依赖其他层；api 不依赖实现；application 不依赖 starter。"""

import ast
import re
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "src" / "kristal"
RULES = {
    "domain": {"api", "application", "infrastructure", "starter"},
    "api": {"application", "infrastructure", "starter"},
    "infrastructure": {"api", "application", "starter"},
    "application": {"starter"},
}


def _imports(path: Path) -> set[str]:
    """返回被导入的层名。相对导入按文件所在包解析成绝对路径，子包嵌套多深都能判断。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    pkg = list(path.relative_to(PKG).parent.parts)
    out = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.level:
            base = pkg[: len(pkg) - node.level + 1]
            parts = base + (node.module.split(".") if node.module else [])
        elif node.module and node.module.startswith("kristal."):
            parts = node.module.split(".")[1:]
        else:
            continue
        if parts:
            out.add(parts[0])
    return out


def test_layer_dependencies():
    bad = []
    for layer, forbidden in RULES.items():
        for f in (PKG / layer).rglob("*.py"):
            hit = _imports(f) & forbidden
            if hit:
                bad.append(f"{f.relative_to(PKG)} -> {sorted(hit)}")
    assert not bad, bad


def _modules(path: Path) -> set[str]:
    """返回被导入的完整模块路径（去掉 kristal. 前缀），相对导入同样解析。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    pkg = list(path.relative_to(PKG).parent.parts)
    out = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.level:
            parts = pkg[: len(pkg) - node.level + 1] + (node.module.split(".") if node.module else [])
        elif node.module and node.module.startswith("kristal."):
            parts = node.module.split(".")[1:]
        else:
            continue
        out.add(".".join(parts))
    return out


def test_subdomains_talk_through_services():
    """子域之间只经对方的服务（docs/internals/architecture.md）：
    - 生产链路（pipeline）和记忆层（memory）不导入人物子域的应用代码，也不直接碰人物仓储（ctx.people.repo），只调 PersonService；
    - 画像服务不认识具体的记忆类型（材料、触发都由记忆类型提供）；
    - 画像的第一层不认识第二层（解读）；解读不认识具体的记忆类型，也不读段（只经 Sources 取画像和记忆类型供的材料）；
    - 记忆类型的领域代码不依赖观察层的具体规则包，只依赖观察层的模型。"""
    bad = []
    for sub in ("pipeline", "memory"):
        for f in (PKG / "application" / sub).rglob("*.py"):
            text = f.read_text(encoding="utf-8")
            if any(m.startswith("application.graph") for m in _modules(f)):
                bad.append(f"{f.relative_to(PKG)} 导入了 application.graph")
            if "people.repo" in text:
                bad.append(f"{f.relative_to(PKG)} 直接用了人物仓储")
    prof = (PKG / "application" / "graph" / "profiles.py").read_text(encoding="utf-8")
    bad += [f"profiles.py 提到了 {w}" for w in ("life_timeline", "LifeLevel", "rt.segments", "rt.memories") if w in prof]
    # 画像的两层（concepts §8.8）：第一层不认识第二层；第二层不认识具体的记忆类型，也不读段和原文
    bad += [f"profiles.py 提到了 {w}" for w in ("interpret", "Interpret") if w in prof]
    bad += [f"{f.name} 导入了解读" for f in (PKG / "domain" / "graph").glob("profile*.py")
            if any("interpretation" in m for m in _modules(f))]
    for f in [*(PKG / "application" / "graph" / "interpretation").rglob("*.py"),
              *(PKG / "domain" / "graph" / "interpretation").rglob("*.py")]:
        text = f.read_text(encoding="utf-8")
        # 画像里记忆类型负责的节（life_timeline_experience 这类键）是第一层的产物，可以读；记忆类型本身不认识
        text = re.sub(r"life_timeline_(experience|ongoing|shared)", "", text)
        bad += [f"{f.relative_to(PKG)} 提到了 {w}" for w in ("life_timeline", "LifeLevel", "rt.segments", "rt.memories",
                                                         "segments_on_day", "person_segments") if w in text]
    for f in (PKG / "domain" / "memory").rglob("*.py"):
        if any(m.startswith("domain.observation.kinds") for m in _modules(f)):
            bad.append(f"{f.relative_to(PKG)} 依赖了观察层的具体规则包")
    assert not bad, bad


def test_memory_consumers_never_bypass_cognitive_lens_watermark():
    """认知透镜水线守护（decisions/0002）：
    1. MemoryReader 与 RepoMemoryReader 不得暴露裸读日志方法 segment_changes（唯一日志入口为 projected_changes）；
    2. 在 domain/memory 与 application/memory 下，除前哨评估器 assess.py 与公共切面 reader.py 外，
       任何记忆消费/提取/构建代码严禁直接调用 .log_after( 或绕过 reader 直接查 .segments.on_day( / .segments.before(。"""
    from kristal.application.memory.reader import RepoMemoryReader, ScopedMemoryReader
    from kristal.domain.memory.base import MemoryReader

    assert not hasattr(MemoryReader, "segment_changes"), "MemoryReader 不得暴露裸 segment_changes"
    assert not hasattr(RepoMemoryReader, "segment_changes"), "RepoMemoryReader 不得暴露裸 segment_changes"
    assert not hasattr(ScopedMemoryReader, "segment_changes"), "ScopedMemoryReader 不得暴露裸 segment_changes"

    allowed = {
        Path("application/memory/assess.py"),
        Path("application/memory/reader.py"),
    }
    bad: list[str] = []
    for root in (PKG / "domain" / "memory", PKG / "application" / "memory"):
        for f in root.rglob("*.py"):
            rel = f.relative_to(PKG)
            if rel in allowed:
                continue
            text = f.read_text(encoding="utf-8")
            for forbidden in (".log_after(", "segments.on_day(", "segments.before("):
                if forbidden in text:
                    bad.append(f"{rel} 越过认知切面直接调用了 {forbidden}")
    assert not bad, bad


# 第三方导入只能是 pyproject.toml 里声明过的依赖（核心或可选依赖），numpy 是装了就用的加速
DECLARED = {"pydantic", "pydantic_settings", "loguru", "dotenv", "httpx", "fastapi", "starlette", "uvicorn",
            "sqlalchemy", "pymysql", "redis", "boto3", "botocore", "pymilvus", "langfuse", "openai", "pypinyin",
            "lunar_python", "cryptography", "numpy", "mem0", "graphiti_core", "falkordb", "timem", "xberg", "kristal"}


def test_only_declared_dependencies():
    """只用公网能装到、并且在 pyproject.toml 里声明了的依赖：多导入一个包就会在干净环境里装不上或跑不起来。"""
    import sys
    bad = []
    for f in PKG.rglob("*.py"):
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module] if isinstance(node, ast.ImportFrom) and node.module and not node.level else []
            hit = {n.split(".")[0] for n in names} - DECLARED - set(sys.stdlib_module_names) - {"__future__"}
            if hit:
                bad.append(f"{f.relative_to(PKG)} -> {sorted(hit)}")
    assert not bad, bad
