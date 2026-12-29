"""字段级信封加密、历史明文兼容、跨用户防篡改、注销密码学擦除及日志/Langfuse 隐私脱敏守护单测。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import time
from typing import Any

import fakeredis
from fastapi.testclient import TestClient
from loguru import logger
import pytest

from kristal.domain.graph.identify import Identification
from kristal.infrastructure.clients.redis import Redis
from kristal.infrastructure.clients.sqlite import SQLite
from kristal.infrastructure.storage.cipher import (
    ENC_PREFIX,
    CipherError,
    EnvelopeFieldCipher,
    LocalMasterKey,
    MemoryUserKeyRepo,
    MySQLUserKeyRepo,
    is_encrypted_value,
)
from kristal.infrastructure.storage.redis_kv import RedisIdentificationRepo
from kristal.infrastructure.storage.schema import ensure_schema, mysql_schema
from kristal.infrastructure.telemetry import langfuse, logs
from kristal.starter.config import Settings
from kristal.starter.web.app import create_app

# ==================== 1. 全表全列分类契约清单（新增任何表或列未登记直接失败） ====================

ENCRYPTED_SCHEMA_COLS: dict[str, set[str]] = {
    "kristal_items": {"payload", "source", "context", "metadata"},
    "kristal_blobs": {"name"},
    "kristal_observations": {"state"},
    "kristal_segments": {"entries", "text", "data", "title", "summary", "tags", "attachments", "persons", "understanding"},
    "kristal_memories": {"content_template", "data"},
    "kristal_memory_versions": {"content_template", "data"},
    "kristal_persons": {
        "name", "aliases", "spoken_names", "description", "relation_to_user",
        "appearance", "voice_traits", "profile",
    },
    "kristal_person_profiles": {"profile", "note"},
    "kristal_person_interpretations": {"interpretation"},
    "kristal_person_relations": {"type", "description"},
    "kristal_life_events": {"title"},
    "kristal_life_event_entries": {"fact"},
    "kristal_life_event_links": {"reason", "history"},
    "kristal_life_event_loose": {"what"},
    "kristal_social_clues": {"summary", "detail"},
}

PLAINTEXT_SCHEMA_COLS: dict[str, set[str]] = {
    "kristal_apps": {"app_id", "name", "owner", "account_domain", "read_scopes", "trust", "status", "updated_ms"},
    "kristal_app_keys": {"ak", "sk", "app_id", "status", "created_at"},
    "kristal_app_profiles": {"app_id", "profile", "updated_ms"},
    "kristal_definitions": {"def_type", "def_key", "value", "updated_ms"},
    "kristal_changes": {"seq", "account_domain", "app_id", "user_id", "scope", "type", "body", "at"},
    "kristal_audits": {"seq", "account_domain", "user_id", "body", "owners", "at"},
    "kristal_items": {
        "item_id", "account_domain", "user_id", "owner_app_id", "kind", "subtype", "external_id", "thread_id",
        "schema_version", "kind_version", "type_version", "visibility", "visibility_source", "occurred_at",
        "created_at", "updated_at", "version", "segmenting_status", "observation_id", "received_version",
        "deleted_ms", "shard", "touched_ms",
    },
    "kristal_item_blobs": {"account_domain", "user_id", "blob_id", "item_id"},
    "kristal_blobs": {
        "blob_id", "account_domain", "user_id", "owner_app_id", "sha256", "size", "mime_type", "status",
        "created_at", "external_key",
    },
    "kristal_deletions": {"deletion_id", "body", "created_ms"},
    "kristal_permissions": {
        "permission_id", "account_domain", "user_id", "owner_app_id", "grantee_app_id", "level", "set_by",
        "scope", "item_ids", "session_id", "updated_at",
    },
    "kristal_observations": {
        "observation_id", "account_domain", "user_id", "owner_app_id", "kind", "subtype", "thread_id", "profile",
        "start_ms", "end_ms", "pending", "tail_days", "last_arrival_ms", "version", "shard", "created_ms", "updated_ms",
    },
    "kristal_segments": {
        "segment_id", "segment_key", "account_domain", "user_id", "observation_id", "owner_app_id", "kind", "subtype",
        "start_ms", "end_ms", "utc_offset", "sources", "unit_refs", "label_id", "visibility", "revision",
        "supersedes", "superseded", "created_at", "local_day",
    },
    "kristal_segment_sources": {"segment_id", "item_id", "account_domain", "user_id", "item_version"},
    "kristal_segment_log": {
        "account_domain", "user_id", "revision", "segment_id", "op", "start_ms", "utc_offset", "kind",
        "subtype", "owner_app_id", "label_id",
    },
    "kristal_user_revisions": {"account_domain", "user_id", "revision", "shard"},
    "kristal_consumer_cursors": {"account_domain", "user_id", "consumer", "revision"},
    "kristal_segment_attention": {
        "account_domain", "user_id", "memory_type", "segment_id", "level", "aspects", "spec_hash", "degraded",
        "created_ms",
    },
    "kristal_permission_labels": {"account_domain", "user_id", "label_id", "groups"},
    "kristal_memories": {
        "memory_id", "account_domain", "user_id", "memory_type", "unit", "level", "start_ms", "end_ms",
        "label_id", "visibility", "sources_total", "built_revision", "version", "created_at", "updated_at",
    },
    "kristal_memory_sources": {"memory_id", "segment_id", "account_domain", "user_id", "weight"},
    "kristal_memory_dirty": {
        "unit_key", "account_domain", "user_id", "memory_type", "unit", "revision", "shard", "updated_ms",
    },
    "kristal_memory_versions": {
        "memory_id", "version", "account_domain", "user_id", "memory_type", "unit", "reason", "built_revision",
        "created_at",
    },
    "kristal_persons": {
        "person_id", "account_domain", "user_id", "person_type", "me_key", "appearance_source", "voice_traits_source",
        "profile_version", "profile_since", "source", "confidence", "merged_into", "deleted", "last_seen_ms",
        "created_at", "updated_at",
    },
    "kristal_person_profiles": {"person_id", "as_of", "account_domain", "user_id", "mode", "created_at"},
    "kristal_person_interpretations": {"person_id", "as_of", "account_domain", "user_id", "created_at", "updated_at"},
    "kristal_person_samples": {
        "sample_id", "person_id", "account_domain", "user_id", "modality", "kind", "media", "ref", "from_item_id",
        "from_locator", "duration_ms", "quality", "reason", "origin", "created_at",
    },
    "kristal_person_relations": {
        "relation_id", "pair_key", "account_domain", "user_id", "from_person_id", "to_person_id", "source",
        "confidence", "deleted", "created_at",
    },
    "kristal_attributions": {
        "attribution_id", "where_key", "account_domain", "user_id", "item_id", "item_version", "locator", "role",
        "cluster_id", "person_id", "source", "confidence", "updated_at",
    },
    "kristal_segment_persons": {"segment_id", "person_id", "account_domain", "user_id", "start_ms", "superseded"},
    "kristal_speaker_bindings": {
        "binding_key", "account_domain", "user_id", "owner_app_id", "thread_id", "cluster", "person_id", "declared",
        "item_id", "version", "created_ms", "updated_ms", "declared_ms", "written_ms",
    },
    "kristal_life_events": {
        "event_id", "account_domain", "user_id", "nature", "category", "status", "outcome", "status_log",
        "first_ms", "last_ms", "days", "attention", "merged_into", "deleted", "origin", "version", "created_ms",
        "updated_ms",
    },
    "kristal_life_event_entries": {
        "segment_id", "event_id", "account_domain", "user_id", "local_day", "start_ms", "mode", "weight",
        "milestone", "span", "topics", "label_id", "from_event_id", "created_ms",
    },
    "kristal_life_event_links": {
        "link_key", "account_domain", "user_id", "from_event_id", "to_event_id", "kind", "evidence", "origin",
        "since_day", "created_ms", "status", "until_day", "updated_ms",
    },
    "kristal_life_event_loose": {
        "segment_id", "topic_idx", "account_domain", "user_id", "local_day", "whose", "reason", "consumed",
        "created_ms",
    },
    "kristal_life_event_chapters": {"memory_id", "event_id", "account_domain", "user_id", "unit", "role", "start_ms"},
    "kristal_life_event_state": {"account_domain", "user_id", "tidied_ms", "tidy_batch", "updated_ms"},
    "kristal_social_clues": {
        "segment_id", "person_id", "account_domain", "user_id", "local_day", "start_ms", "mode", "weight",
        "milestone", "label_id", "from_person_id", "created_ms",
    },
    "kristal_social_graph_state": {"account_domain", "user_id", "extracted_rev", "tidied_ms", "tidy_batch", "updated_ms"},
    "kristal_user_keys": {"account_domain", "user_id", "wrapped_dek", "key_version", "created_ms"},
    "kristal_tokens": {"token", "account_domain", "user_id", "body", "expires_ms"},
    "kristal_tickets": {"ticket_id", "read_id", "account_domain", "user_id", "body", "expires_ms"},
    "kristal_nonces": {"nonce_key", "expires_ms"},
    "kristal_leases": {"name", "holder", "expires_ms"},
    "kristal_vectors": {
        "chunk_id", "account_domain", "user_id", "memory_type", "memory_id", "chunk", "level", "period",
        "start_ms", "end_ms", "label_id", "version", "vector",
    },
}

_TABLE_RE = re.compile(r"CREATE TABLE `(\w+)` \((.*?)\n\)[^;]*;", re.S)


@pytest.fixture(autouse=True)
def _reset_privacy_telemetry():
    yield
    logs.configure_privacy("off", ())
    langfuse._client = None


def _parse_schema_columns() -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for table, body in _TABLE_RE.findall(mysql_schema()):
        cols = set()
        for raw in body.split("\n"):
            line = raw.strip()
            if line.startswith("`"):
                cols.add(line.split("`")[1])
        out[table] = cols
    return out


class _FakeLangfuseObs:
    def __init__(self, store: list[dict[str, Any]], record: dict[str, Any]):
        self._store = store
        self._rec = record
        self.id = f"obs_{len(store)}"

    def update(self, **kw: Any) -> None:
        self._rec["updates"].append(kw)

    def update_trace(self, **kw: Any) -> None:
        self._rec["trace_attrs"].update(kw)

    def end(self) -> None:
        return None


class _FakeLangfuseClient:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def start_observation(self, **kw: Any) -> _FakeLangfuseObs:
        rec = {**kw, "updates": [], "trace_attrs": {}}
        self.records.append(rec)
        return _FakeLangfuseObs(self.records, rec)

    def flush(self) -> None:
        return None


def test_schema_every_column_explicitly_classified():
    """防止未来新增表或列忘记评估是否需要加密：schema.sql 每一列必须精确落入明文元数据或加密正文清单之一。"""
    actual = _parse_schema_columns()
    declared_tables = set(ENCRYPTED_SCHEMA_COLS) | set(PLAINTEXT_SCHEMA_COLS)
    assert set(actual) == declared_tables, (
        f"未登记的表：{set(actual) - declared_tables}；已删除的表：{declared_tables - set(actual)}"
    )
    for table, cols in actual.items():
        enc = ENCRYPTED_SCHEMA_COLS.get(table, set())
        plain = PLAINTEXT_SCHEMA_COLS.get(table, set())
        overlap = enc & plain
        assert not overlap, f"{table} 的列同时出现在加密与明文清单：{overlap}"
        missing = cols - (enc | plain)
        extra = (enc | plain) - cols
        assert not missing, f"{table} 存在未分类的新增列（请确认是否需加密）：{missing}"
        assert not extra, f"{table} 清单中存在已不存在的列：{extra}"


def test_canary_end_to_end_zero_plaintext_at_rest_and_zero_ciphertext_in_outputs(tmp_path):
    """金丝雀毒丸词双向全扫描：
    1. 底层 SQLite 全部 44 张表、Redis 比对单、业务日志与 Langfuse 中 CANARY 出现次数严格为 0；
    2. 所有对外业务 API 与白名单外读路径返回 JSON 中 `$kenc$v1$` 密文头出现次数严格为 0，且明文精准还原；
    3. 内部调试白名单用户的日志与 Langfuse 正常保留明文，而数据库内依然严格加密。
    """
    master_hex = "0123456789abcdef" * 4
    sqlite_file = tmp_path / "enc_e2e.db"
    log_dir = tmp_path / "logs"

    settings = Settings(
        _env_file=None,
        auth_mode="relaxed",
        admin_token="adm-secret",
        storage="sqlite",
        sqlite_path=str(sqlite_file),
        data_dir=tmp_path / "data",
        log_dir=log_dir,
        log_level="INFO",
        pipeline="local",
        pipeline_silence_seconds=1,
        pipeline_debounce_seconds=1,
        llm_provider="mock",
        interpretation_enabled=True,
        privacy_mode="redact",
        debug_allowlist_users=["demo:u_dogfood"],
        encryption_key=master_hex,
    )

    fake_lf = _FakeLangfuseClient()
    captured_logs: list[str] = []

    app = create_app(settings)
    langfuse.configure(public_key="pk", secret_key="sk", host="", environment="test", client=fake_lf)
    sink_id = logger.add(lambda msg: captured_logs.append(str(msg)), level="INFO")
    try:
        with TestClient(app) as c:
            reg = c.post(
                "/admin/v1/apps",
                headers={"X-Admin-Token": "adm-secret"},
                json={"app_id": "wearable", "name": "Wearable", "owner": "team", "account_domain": "demo",
                      "trust": "first_party", "read_scopes": ["*/*"]},
            )
            assert reg.status_code == 200, reg.text
            ak = reg.json()["data"]["ak"]
            hdr = {"X-App-Key": ak, "X-User-Id": "u_secret"}

            # 1) 文件元数据加密（blobs.name）
            up = c.post(
                "/v1/blobs",
                headers=hdr,
                json={"sha256": "a" * 64, "size": 12, "mime_type": "audio/mp4",
                      "name": "CANARY_BLOB_瑞金复查录音.m4a"},
            )
            assert up.status_code == 200, up.text
            assert up.json()["data"]["blob_id"]

            # 2) 人物与关系加密（persons + person_relations）
            me_upd = c.patch(
                "/v1/person/me",
                headers=hdr,
                json={"name": "CANARY_ME_林晓东", "description": "CANARY_ME_DESC_芯片架构师"},
            )
            assert me_upd.status_code == 200, me_upd.text

            p_resp = c.post(
                "/v1/person",
                headers=hdr,
                json={
                    "name": "CANARY_FRIEND_周建国",
                    "aliases": ["CANARY_ALIAS_老周"],
                    "spoken_names": ["CANARY_SPOKEN_建国"],
                    "description": "CANARY_PDESC_瑞金消化科主任",
                    "relation_to_user": "CANARY_REL_主治医生兼老友",
                },
            )
            assert p_resp.status_code == 200, p_resp.text
            p_data = p_resp.json()["data"]
            friend_id = (p_data.get("person") or p_data)["person_id"]

            rel_resp = c.post(
                "/v1/person/relations",
                headers=hdr,
                json={
                    "from_person_id": "me",
                    "to_person_id": friend_id,
                    "type": "CANARY_RTYPE_私人医生",
                    "description": "CANARY_RDESC_每年帮我做胃镜复查",
                },
            )
            assert rel_resp.status_code == 200, rel_resp.text

            # 3) 写入对话原文并覆盖一次（触发 items.insert + items.update + 后续全链路生产）
            batch1 = c.post(
                "/v1/items:batch",
                headers=hdr,
                json={
                    "items": [{
                        "schema_version": "1.0",
                        "kind_version": "1.0",
                        "kind": "conversation",
                        "subtype": "transcript.ambient",
                        "external_id": "ext_rec_1",
                        "occurred_at": "2026-12-28T10:00:00+08:00",
                        "source": {"origin": "glasses", "device_id": "CANARY_DEV_hash01"},
                        "context": {"description": "CANARY_CTX_上海瑞金医院门诊楼"},
                        "metadata": {"note": "CANARY_META_高敏私人病历讨论"},
                        "payload": {
                            "messages": [
                                {"id": "m1", "at": "2026-12-28T10:00:05+08:00", "role": "user",
                                 "sender": {"id": "spk_me", "name": "CANARY_SENDER_晓东"},
                                 "content": [{"type": "text", "text": "CANARY_MSG1_下周三我要来复查胃镜，麻烦老周安排一下。"}]},
                                {"id": "m2", "at": "2026-12-28T10:01:10+08:00", "role": "participant",
                                 "sender": {"id": "spk_zhou", "person_id": friend_id, "name": "CANARY_SENDER_老周"},
                                 "content": [{"type": "text", "text": "CANARY_MSG2_没问题，周三早上八点空腹直接来内镜中心找我。"}]},
                            ]
                        },
                    }]
                },
            )
            assert batch1.status_code == 200, batch1.text
            res1 = batch1.json()["data"]["results"][0]
            assert res1["status"] == "accepted", res1
            item_id = res1["item_id"]

            # 追加更新一次触发 MySQLItemRepo.update 路径
            batch2 = c.post(
                "/v1/items:batch",
                headers=hdr,
                json={
                    "items": [{
                        "schema_version": "1.0",
                        "kind_version": "1.0",
                        "kind": "conversation",
                        "subtype": "transcript.ambient",
                        "external_id": "ext_rec_1",
                        "occurred_at": "2026-12-28T10:00:00+08:00",
                        "context": {"description": "CANARY_CTX_上海瑞金医院门诊楼"},
                        "metadata": {"note": "CANARY_META_高敏私人病历讨论_v2"},
                        "payload": {
                            "messages": [
                                {"id": "m3", "at": "2026-12-28T10:02:00+08:00", "role": "user",
                                 "sender": {"id": "spk_me", "name": "CANARY_SENDER_晓东"},
                                 "content": [{"type": "text", "text": "CANARY_MSG3_好的，我把医保卡和上次病理报告都带上。"}]},
                            ]
                        },
                    }]
                },
            )
            assert batch2.status_code == 200, batch2.text
            assert batch2.json()["data"]["results"][0]["status"] == "updated"

            # 4) 强制同步刷新流水线（切段 -> 理解 -> 归事件 -> 日叙事 -> 社交线索与角色记忆 -> 向量索引）
            fls = c.post("/v1/memories:flush", headers=hdr, json={})
            assert fls.status_code in (200, 202), fls.text
            fid = fls.json()["data"]["flush_id"]
            for _ in range(50):
                st = c.get(f"/v1/memories/flushes/{fid}", headers=hdr).json()["data"]
                if st["status"] == "done":
                    break
                time.sleep(0.05)
            assert st["status"] == "done", st

            # 驱动本我画像与第二层解读（覆盖 person_profiles + person_interpretations + latest_interpretation_items）
            ctx = app.state.services.ctx
            me_rec = ctx.people.ensure_me("demo", "u_secret")
            ctx.person_profiles.run("demo", "u_secret", me_rec.person_id, "life_timeline", "day:2026-12-28", "tr-prof")
            ctx.person_interpretations.run("demo", "u_secret", me_rec.person_id, "tr-interp")

            # 5) 写入内部白名单自测用户的数据（验证白名单日志不打码，但数据库依然加密）
            dogfood_hdr = {"X-App-Key": ak, "X-User-Id": "u_dogfood"}
            df_res = c.post(
                "/v1/items:batch",
                headers=dogfood_hdr,
                json={
                    "items": [{
                        "schema_version": "1.0",
                        "kind_version": "1.0",
                        "kind": "document",
                        "subtype": "note",
                        "external_id": "df_note_1",
                        "occurred_at": "2026-12-28T12:00:00+08:00",
                        "payload": {
                            "title": "DOGFOOD_TITLE_内部评测笔记",
                            "content": [{"type": "text", "text": "DOGFOOD_BODY_自测长周期记忆召回质量"}],
                        },
                    }]
                },
            )
            assert df_res.status_code == 200, df_res.text
            assert df_res.json()["data"]["results"][0]["status"] == "accepted"

            # 6) 验证全部对外读取 API 100% 解密还原，绝不泄漏 `$kenc$v1$` 密文头
            api_responses = [
                c.get(f"/v1/items/{item_id}", headers=hdr).json(),
                c.post("/v1/segments:list", headers=hdr, json={"page": 1, "page_size": 20}).json(),
                c.post("/v1/context:query", headers=hdr, json={"query": "胃镜", "include_segments": True}).json(),
                c.post("/v1/memories/life_timeline:list", headers=hdr, json={"levels": ["day"], "limit": 10}).json(),
                c.post("/v1/memories/life_timeline/events:list", headers=hdr, json={"limit": 10}).json(),
                c.post("/v1/memories/social_graph:list", headers=hdr, json={"limit": 10}).json(),
                c.get("/v1/person/list", headers=hdr).json(),
                c.get("/v1/person/me", headers=hdr).json(),
                c.get("/v1/person/graph", headers=hdr).json(),
                c.get("/v1/workbench/memories", headers={"X-Admin-Token": "adm-secret"},
                      params={"account_domain": "demo", "user_id": "u_secret", "memory_type": "life_timeline"}).json(),
                c.get("/v1/workbench/segments", headers={"X-Admin-Token": "adm-secret"},
                      params={"account_domain": "demo", "user_id": "u_secret"}).json(),
                c.get("/v1/workbench/persons", headers={"X-Admin-Token": "adm-secret"},
                      params={"account_domain": "demo", "user_id": "u_secret"}).json(),
            ]
            dumped_apis = json.dumps(api_responses, ensure_ascii=False)
            assert ENC_PREFIX not in dumped_apis, f"发现未解密密文泄漏到 API 响应：{dumped_apis}"
            for expected_plain in (
                "CANARY_MSG1_下周三我要来复查胃镜",
                "CANARY_MSG3_好的，我把医保卡",
                "CANARY_FRIEND_周建国",
                "CANARY_RTYPE_私人医生",
                "CANARY_CTX_上海瑞金医院门诊楼",
            ):
                assert expected_plain in dumped_apis, f"API 未还原预期明文：{expected_plain}"
    finally:
        logger.remove(sink_id)

    # 7) 直接用裸 SQL 扫描底层 SQLite 全部 44 张表：任何一列都不允许出现 CANARY_ 或 DOGFOOD_ 明文！
    raw_db = SQLite(path=sqlite_file)
    try:
        tables = [
            r["name"]
            for r in raw_db.fetch_all("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'kristal_%'")
        ]
        assert len(tables) >= 39
        encrypted_hits = 0
        for tbl in tables:
            rows = raw_db.fetch_all(f"SELECT * FROM `{tbl}`")
            for row in rows:
                for col, val in row.items():
                    if val is None:
                        continue
                    sval = str(val)
                    assert "CANARY_" not in sval, f"漏加密！表 {tbl}.{col} 出现明文：{sval}"
                    assert "DOGFOOD_" not in sval, f"白名单用户在数据库层也必须加密！表 {tbl}.{col} 出现明文：{sval}"
                    if sval.startswith(ENC_PREFIX):
                        encrypted_hits += 1
        assert encrypted_hits >= 25, f"实际加密落库的字段数异常偏少：{encrypted_hits}"

        uk_rows = raw_db.fetch_all("SELECT * FROM `kristal_user_keys`")
        users_with_keys = {(r["account_domain"], r["user_id"]) for r in uk_rows}
        assert ("demo", "u_secret") in users_with_keys
        assert ("demo", "u_dogfood") in users_with_keys
    finally:
        raw_db.close()

    # 8) 扫描全部业务日志（含磁盘日志文件）与 Langfuse 记录：普通用户 CANARY_ 严格 0 出现，白名单 DOGFOOD_ 正常保留！
    file_logs = (log_dir / "kristal.log").read_text(encoding="utf-8") if (log_dir / "kristal.log").exists() else ""
    all_logs_text = "\n".join(captured_logs) + "\n" + file_logs
    assert "CANARY_" not in all_logs_text, "日志脱敏漏网：普通用户 CANARY_ 明文出现在日志中！"
    assert "[REDACTED len=" in all_logs_text
    assert "DOGFOOD_TITLE_内部评测笔记" in all_logs_text, "调试白名单用户的日志应保留明文以便评测排查"

    lf_dump = json.dumps(fake_lf.records, ensure_ascii=False, default=str)
    assert "CANARY_" not in lf_dump, f"Langfuse 脱敏漏网：普通用户 CANARY_ 明文被上报！{lf_dump}"


def test_redis_identification_repo_encrypts_and_isolates_users():
    """Redis 24h 身份比对单同样加密存储，且跨用户读取无法解密。"""
    fake_r = Redis.__new__(Redis)
    fake_r.prefix = "kristal"
    fake_r._client = fakeredis.FakeRedis()
    cipher = EnvelopeFieldCipher(LocalMasterKey(os.urandom(32)), MemoryUserKeyRepo())
    repo = RedisIdentificationRepo(fake_r, cipher)

    ident = Identification(
        identification_id="idn_001",
        account_domain="demo",
        user_id="u_1",
        app_id="wearable",
        request={"subjects": [{"key": "spk1", "hint_name": "CANARY_REDIS_王总"}],
                 "material": {"transcript": "CANARY_REDIS_保密并购会议"}},
        status="done",
        results=[{"key": "spk1", "status": "matched", "person_id": "p_1"}],
    )
    repo.save(ident, ttl_seconds=600)

    raw_redis_val = fake_r.client.get(fake_r.key("identify", "idn_001")).decode("utf-8")
    assert is_encrypted_value(raw_redis_val)
    assert "CANARY_REDIS_" not in raw_redis_val

    loaded = repo.get("demo", "u_1", "idn_001")
    assert loaded is not None
    assert loaded.request["material"]["transcript"] == "CANARY_REDIS_保密并购会议"
    # 跨用户尝试读取同一 identification_id：AAD 不匹配直接返回 None
    assert repo.get("demo", "u_other", "idn_001") is None


def test_historical_plaintext_coexists_with_new_encrypted_data(tmp_path):
    """内测期存量明文老数据免刷库兼容：开启加密后旧明文原样正常读出，绝不误解密成乱码；新数据与更新自动加密。"""
    sqlite_file = tmp_path / "compat.db"

    # 阶段 A：未开启加密，写入历史明文原文、人物与记忆
    s_plain = Settings(
        _env_file=None, auth_mode="relaxed", admin_token="adm", storage="sqlite",
        sqlite_path=str(sqlite_file), data_dir=tmp_path / "d1", log_dir=tmp_path / "l1",
        pipeline="local", llm_provider="mock",
    )
    with TestClient(create_app(s_plain)) as c1:
        reg = c1.post("/admin/v1/apps", headers={"X-Admin-Token": "adm"},
                      json={"app_id": "wearable", "name": "Wearable", "owner": "t", "account_domain": "demo", "trust": "first_party"})
        ak = reg.json()["data"]["ak"]
        hdr = {"X-App-Key": ak, "X-User-Id": "u_legacy"}
        p_res = c1.post("/v1/person", headers=hdr, json={"name": "历史老友张明", "relation_to_user": "大学同学"})
        assert p_res.status_code == 200, p_res.text
        r = c1.post("/v1/items:batch", headers=hdr, json={
            "items": [{
                "schema_version": "1.0", "kind_version": "1.0",
                "kind": "document", "subtype": "note", "external_id": "legacy_1",
                "occurred_at": "2026-12-20T09:00:00+08:00",
                "payload": {"title": "历史内测明文标题", "content": [{"type": "text", "text": "这是一条未加密的历史明文记录。"}]},
            }]
        })
        legacy_item_id = r.json()["data"]["results"][0]["item_id"]
        fls = c1.post("/v1/memories:flush", headers=hdr, json={}).json()["data"]["flush_id"]
        for _ in range(40):
            if c1.get(f"/v1/memories/flushes/{fls}", headers=hdr).json()["data"]["status"] == "done":
                break
            time.sleep(0.05)

    # 阶段 B：在同一数据库上开启字段加密，不刷老数据直接读取 + 写入新数据
    s_enc = Settings(
        _env_file=None, auth_mode="relaxed", admin_token="adm", storage="sqlite",
        sqlite_path=str(sqlite_file), data_dir=tmp_path / "d1", log_dir=tmp_path / "l2",
        pipeline="local", llm_provider="mock", encryption_key="abcdef0123456789" * 4,
    )
    with TestClient(create_app(s_enc)) as c2:
        hdr = {"X-App-Key": ak, "X-User-Id": "u_legacy"}
        # 老数据直接可读且无乱码
        old_item = c2.get(f"/v1/items/{legacy_item_id}", headers=hdr).json()["data"]["item"]
        assert old_item["payload"]["title"] == "历史内测明文标题"
        persons = c2.get("/v1/person/list", headers=hdr).json()["data"]["persons"]
        assert any(p.get("name") == "历史老友张明" for p in persons)

        # 新写入的数据自动加密，与老数据同库共存
        r_new = c2.post("/v1/items:batch", headers=hdr, json={
            "items": [{
                "schema_version": "1.0", "kind_version": "1.0",
                "kind": "document", "subtype": "note", "external_id": "new_enc_1",
                "occurred_at": "2026-12-21T09:00:00+08:00",
                "payload": {"title": "新加密标题", "content": [{"type": "text", "text": "连带特殊头 $kenc$v1$fake 也能安全往返"}]},
            }]
        })
        new_item_id = r_new.json()["data"]["results"][0]["item_id"]
        got_new = c2.get(f"/v1/items/{new_item_id}", headers=hdr).json()["data"]["item"]
        assert got_new["payload"]["content"][0]["text"] == "连带特殊头 $kenc$v1$fake 也能安全往返"

    raw_db = SQLite(path=sqlite_file)
    try:
        old_raw = raw_db.fetch_one("SELECT payload FROM `kristal_items` WHERE item_id=%s", (legacy_item_id,))["payload"]
        new_raw = raw_db.fetch_one("SELECT payload FROM `kristal_items` WHERE item_id=%s", (new_item_id,))["payload"]
        assert not old_raw.startswith(ENC_PREFIX) and "历史内测明文标题" in old_raw
        assert new_raw.startswith(ENC_PREFIX) and "新加密标题" not in new_raw
    finally:
        raw_db.close()


def test_aad_isolation_and_crypto_shredding_and_concurrency(tmp_path):
    """验证跨用户/跨表密文篡改拦截、注销秒删密钥（密码学擦除）以及多线程首次并发建密钥收敛性与性能。"""
    db = SQLite(path=tmp_path / "unit_cipher.db")
    ensure_schema(db)
    try:
        mk = LocalMasterKey(os.urandom(32))
        repo = MySQLUserKeyRepo(db)
        cipher = EnvelopeFieldCipher(mk, repo)

        # 1) 16 线程并发为同一新用户加密，收敛到同一把 DEK 且全部可解
        def worker(i: int) -> str:
            return cipher.encrypt("demo", "u_race", "memories", f"并发记忆片段-{i}") or ""

        with ThreadPoolExecutor(max_workers=16) as pool:
            cts = list(pool.map(worker, range(32)))
        for i, ct in enumerate(cts):
            assert is_encrypted_value(ct)
            assert cipher.decrypt("demo", "u_race", "memories", ct) == f"并发记忆片段-{i}"

        # 2) 跨用户或跨表替换密文：AAD 校验立即拦截抛 CipherError
        alice_ct = cipher.encrypt("demo", "u_alice", "memories", "Alice 的私密日记")
        with pytest.raises(CipherError):
            cipher.decrypt("demo", "u_bob", "memories", alice_ct)
        with pytest.raises(CipherError):
            cipher.decrypt("demo", "u_alice", "segments", alice_ct)

        # 3) 多副本缓存自动失效：另一实例重建了 u_alice 密钥后，当前实例遇到新密文能自动驱逐旧缓存解开
        cipher_replica2 = EnvelopeFieldCipher(mk, repo)
        cipher_replica2.erase_user("demo", "u_alice")
        fresh_ct = cipher_replica2.encrypt("demo", "u_alice", "memories", "注销后重新注册的新内容")
        assert cipher.decrypt("demo", "u_alice", "memories", fresh_ct) == "注销后重新注册的新内容"

        # 4) 密码学擦除（Crypto-Shredding）：删除用户密钥后，保存下来的旧密文快照永久不可解
        cipher.erase_user("demo", "u_alice")
        assert repo.get("demo", "u_alice") is None
        with pytest.raises(CipherError):
            cipher.decrypt("demo", "u_alice", "memories", fresh_ct)

        # 5) 性能微基准：200 次 2KB JSON 加解密应在百毫秒内完成
        sample = json.dumps({"summary": "全天候录音记忆性能压测" * 60, "tags": ["工作", "健康"]}, ensure_ascii=False)
        t0 = time.perf_counter()
        for _ in range(200):
            c = cipher.encrypt("demo", "u_perf", "memories", sample)
            p = cipher.decrypt("demo", "u_perf", "memories", c)
            assert p == sample
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert elapsed_ms < 250, f"200 次 2KB AES-GCM 加解密耗时偏慢：{elapsed_ms:.1f}ms"
    finally:
        db.close()


def test_erase_recheck_cleans_inflight_encrypted_residue_after_key_shredded(tmp_path):
    """回归：多副本下在途任务持旧缓存 DEK 在 erase_user 删掉 user_keys 后又写回加密人物/文件时，EraseRecheck 不因缺密钥报错并彻底清零。"""
    from kristal.application.container import build_services
    from kristal.application.platform.erasure import EraseRecheck, erase_user
    from kristal.domain.graph.persons import PersonRecord
    from kristal.domain.models import BlobRecord, Lane
    from kristal.domain.ports import Task

    db = SQLite(path=tmp_path / "recheck.db")
    ensure_schema(db)
    try:
        mk = LocalMasterKey(os.urandom(32))
        cipher_a = EnvelopeFieldCipher(mk, MySQLUserKeyRepo(db))
        cipher_b = EnvelopeFieldCipher(mk, MySQLUserKeyRepo(db))
        svc = build_services(None, "http://127.0.0.1:8000", pipeline=True, db=db, cipher=cipher_a)

        # 副本 B 提前缓存了 u_bye2 的 DEK
        _ = cipher_b.encrypt("demo", "u_bye2", "persons", "预热缓存")
        # 副本 A 执行用户注销（擦除了数据库里的 user_keys）
        erase_user(svc.ctx, "demo", "u_bye2")
        assert MySQLUserKeyRepo(db).get("demo", "u_bye2") is None

        # 模拟副本 B 上的在途异步任务用本地尚未过期的旧 DEK 写回了 memory 角色与派生文件
        from kristal.infrastructure.storage.mysql.capture import MySQLBlobRepo
        from kristal.infrastructure.storage.mysql.graph import MySQLPersonRepo
        MySQLPersonRepo(db, cipher_b).insert(PersonRecord(
            person_id="p_zombie", account_domain="demo", user_id="u_bye2", person_type="human",
            source="memory", created_at="2026-12-29T00:00:00+00:00", updated_at="2026-12-29T00:00:00+00:00",
            name="在途任务残留角色", aliases=["老张"],
        ))
        MySQLBlobRepo(db, cipher_b).save(BlobRecord(
            blob_id="blob_zombie", account_domain="demo", user_id="u_bye2", owner_app_id="wearable",
            sha256="b" * 64, size=10, mime_type="audio/wav", status="ready", name="残留文件名.wav",
            created_at="2026-12-29T00:00:00+00:00",
        ))

        # 副本 A（无缓存且库里已无 user_keys）执行 EraseRecheck：必须零异常将残留全部清零
        EraseRecheck(svc.ctx).run(Task("user.erase_recheck", {
            "account_domain": "demo", "user_id": "u_bye2", "deletion_id": "del_z1",
        }, "erase:del_z1", Lane.BULK))

        assert db.fetch_all("SELECT * FROM `kristal_persons` WHERE user_id='u_bye2'") == []
        assert db.fetch_all("SELECT * FROM `kristal_blobs` WHERE user_id='u_bye2'") == []
        assert db.fetch_all("SELECT * FROM `kristal_user_keys` WHERE user_id='u_bye2'") == []
    finally:
        db.close()
