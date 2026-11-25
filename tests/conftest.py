"""测试和运行环境隔离：不管 shell 里、.env 里配了什么，测试一律用内存存储、mock 模型，不连任何外部服务。
需要别的模式的用例自己用 monkeypatch 设置。"""

import os
import tempfile

for _k in [k for k in os.environ if k.startswith("KRISTAL_LLM_") or k in ("KRISTAL_STORAGE", "KRISTAL_PIPELINE")]:
    del os.environ[_k]
os.environ["KRISTAL_LLM_PROVIDER"] = "mock"
os.environ["KRISTAL_STORAGE"] = "memory"
os.environ["KRISTAL_PIPELINE"] = "off"
# 不往 langfuse 上报：.env 里的凭证不能让单测真连平台
for _k in ("KRISTAL_LANGFUSE_PUBLIC_KEY", "KRISTAL_LANGFUSE_SECRET_KEY"):
    os.environ[_k] = ""
# 主配置文件指向一个空文件：当前目录、.env 里的 kristal.toml 不影响测试；OPENAI_API_KEY 不让测试真连
_EMPTY_CONFIG = os.path.join(tempfile.mkdtemp(prefix="kristal-test-"), "kristal.toml")
open(_EMPTY_CONFIG, "w").close()
os.environ["KRISTAL_CONFIG"] = _EMPTY_CONFIG
os.environ.pop("OPENAI_API_KEY", None)
os.environ.pop("OPENAI_BASE_URL", None)
# 两项可选能力（默认关）在测试里都开着，覆盖它们的用例照常跑；关掉时的行为有专门的用例
os.environ["KRISTAL_RECOGNITION_ENABLED"] = "true"
os.environ["KRISTAL_INTERPRETATION_ENABLED"] = "true"


def sqlite_db():
    """一个建好表的临时 SQLite 库：仓储契约用例里和内存、MySQL 实现跑同一套。"""
    from kristal.infrastructure.clients.sqlite import SQLite
    from kristal.infrastructure.storage.schema import ensure_schema
    db = SQLite(path=os.path.join(tempfile.mkdtemp(prefix="kristal-sqlite-"), "kristal.db"))
    ensure_schema(db)
    return db
