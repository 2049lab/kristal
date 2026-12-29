"""测试和运行环境隔离：不管 shell 里、.env 里配了什么，测试一律用内存存储、mock 模型，不连任何外部服务。
需要别的模式的用例自己用 monkeypatch 设置。"""

import os
import tempfile

for _k in [k for k in os.environ if k.startswith("KRISTAL_LLM_") or k in ("KRISTAL_STORAGE", "KRISTAL_PIPELINE")]:
    del os.environ[_k]
os.environ["KRISTAL_LLM_PROVIDER"] = "mock"
os.environ["KRISTAL_STORAGE"] = "memory"
os.environ["KRISTAL_PIPELINE"] = "off"
# 测试默认宽松认证（不验签），验签、管理凭证的行为有专门的用例（auth_mode="strict"）
os.environ["KRISTAL_AUTH_MODE"] = "relaxed"
# 不连外部基础设施：.env 里即使填了 MySQL / Redis / S3 / Milvus / Langfuse 也不影响单测
for _k in ("KRISTAL_LANGFUSE_PUBLIC_KEY", "KRISTAL_LANGFUSE_SECRET_KEY", "KRISTAL_MYSQL_HOST", "KRISTAL_REDIS_URL",
           "KRISTAL_S3_BUCKET", "KRISTAL_MILVUS_URI", "KRISTAL_ENCRYPTION_KEY"):
    os.environ[_k] = ""
os.environ.pop("KRISTAL_PRIVACY_MODE", None)
os.environ.pop("KRISTAL_DEBUG_ALLOWLIST_USERS", None)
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


# KRISTAL_TEST_STORAGE=sqlite：用 build_services 的用例（生产链路、人物、画像……）整套跑在 SQLite 上
if os.environ.get("KRISTAL_TEST_STORAGE") in ("sqlite", "mysql"):
    import kristal.application.container as _container
    _orig_build_services = _container.build_services

    def _sqlite_build_services(*args, **kw):
        kw.setdefault("db", sqlite_db() if os.environ["KRISTAL_TEST_STORAGE"] == "sqlite" else mysql_db())
        return _orig_build_services(*args, **kw)

    _container.build_services = _sqlite_build_services


# 这几条用例直接读写内存实现的内部结构（变更流从内存实现的初始序号起读、内存仓储的私有字段），换成 SQLite 没有意义
_MEMORY_ONLY = {
    "test_pipeline.py::test_recordings_to_life_timeline", "test_pipeline.py::test_t2_settles_items_left_running",
    "test_pipeline.py::test_memory_index_follows_memories", "test_pipeline.py::test_duplicate_t1_while_running_only_wakes_t2",
    "test_pipeline.py::test_backfill_of_old_segments_goes_to_bulk_lane",
    "test_life_events.py::test_tidy_merges_and_redirects", "test_life_events.py::test_segments_to_event_line_and_api",
    "test_life_events.py::test_overwrite_moves_entries_and_empty_event_is_deleted",
    "test_life_events.py::test_concurrent_assign_does_not_duplicate", "test_life_events.py::test_assign_is_idempotent",
    "test_speaker_bindings.py::test_no_sender_labels_skip_binding",
}


def pytest_collection_modifyitems(config, items):
    if os.environ.get("KRISTAL_TEST_STORAGE") not in ("sqlite", "mysql"):
        return
    import pytest
    for item in items:
        if item.nodeid.split("/")[-1].split("[")[0] in _MEMORY_ONLY:
            item.add_marker(pytest.mark.skip(reason="只对内存实现有意义"))


def mysql_db(prefix: str = "kt_"):
    """测试用的 MySQL：KRISTAL_TEST_MYSQL_URL=mysql://用户:密码@主机:端口/库（建好的空库）。表名加 prefix，建好表；
    每次调用先清空这批表（用例之间互不影响）。"""
    from urllib.parse import urlparse

    from kristal.infrastructure.clients.mysql import MySQL
    from kristal.infrastructure.storage.schema import ensure_schema
    u = urlparse(os.environ["KRISTAL_TEST_MYSQL_URL"])
    db = MySQL(host=u.hostname, port=u.port or 3306, user=u.username or "root", password=u.password or "",
               database=u.path.lstrip("/"), table_prefix=prefix, pool_size=4, max_overflow=4)
    ensure_schema(db)
    for r in db.fetch_all("SELECT table_name AS t FROM information_schema.tables WHERE table_schema=%s AND "
                          "table_name LIKE %s", (db.database, prefix.replace("_", "\\_") + "%")):
        db.execute(f"TRUNCATE TABLE `{r['t']}`")
    return db
