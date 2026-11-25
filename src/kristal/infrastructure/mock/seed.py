"""从 mock_data/ 加载初始数据，经仓储写入：内存模式启动时加载；共享存储模式由 scripts/seed_mock.py 写入一次。

只依赖仓储接口，内存和 MySQL 共用；重复执行结果相同（按 ID 覆盖写）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from kristal.domain.capture.threads import default_thread_id
from kristal.domain.graph.persons import AttributionRecord, PersonRecord, RelationRecord, SampleRecord
from kristal.domain.models import (App, AppStatus, BlobRecord, ItemRecord, KeyRecord, PermissionRecord, Stage,
                                      StageStatus, Trust, VisibilitySource)


def _load(directory: Path, name: str) -> dict[str, Any]:
    path = directory / name
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass
class SeedSummary:
    apps: int = 0
    items: int = 0
    persons: int = 0
    permissions: int = 0


def load_seed(ctx: Any, directory: Path, ts: str = "2026-11-01T08:00:00+08:00") -> SeedSummary:
    """ctx 是 application 的 AppContext（只用它的仓储属性）。mock 数据缺失时也能启动，只是没有初始数据。"""
    out = SeedSummary()
    if not directory.exists():
        logger.warning("mock 数据目录不存在，以空数据启动 dir={}", directory)
        return out
    for a in _load(directory, "apps.json").get("apps", []):
        ctx.apps.save(App(a["app_id"], a["name"], a["owner"], a["account_domain"], a.get("read_scopes", []),
                          a.get("trust", Trust.THIRD_PARTY), a.get("status", AppStatus.ACTIVE)))
        for k in a.get("keys", []):
            ctx.apps.save_key(KeyRecord(k["ak"], k["sk"], a["app_id"], "active", ts))
        out.apps += 1
    for t in _load(directory, "types.json").get("types", []):
        ctx.types.put(f"{t['kind']}/{t['subtype']}", t)
    for o in _load(directory, "origins.json").get("origins", []):
        ctx.origins.put(o["origin"], o)
    for app_id, profile in _load(directory, "profiles.json").get("profiles", {}).items():
        ctx.profiles.put(app_id, profile)

    seed = _load(directory, "items.json")
    domain, user = seed.get("account_domain", "demo"), seed.get("user_id", "")
    for b in _load(directory, "blobs.json").get("blobs", []):
        blob = BlobRecord(b["blob_id"], b["account_domain"], b["user_id"], b["owner_app_id"], b["sha256"], b["size"],
                          b["mime_type"], b.get("status", "ready"), b.get("name"), ts)
        ctx.blobs.save(blob)
        ctx.blob_storage.write(blob, b.get("content_text", "").encode())
    if hasattr(ctx.blob_storage, "external"):   # 内存 mock：几个“调用方自己的 OSS 对象”，本地演示登记外部对象
        ctx.blob_storage.external["wearable/audio/demo/rec-001.m4a"] = b"mock audio of wearable"
        for v in ("v1", "v2"):                  # 本人声纹的两个版本（Wearable 联调台：登记 → 注册 → 查询 → 更换）
            ctx.blob_storage.external[f"wearable/voiceprint/demo/{v}.m4a"] = f"mock voiceprint {v} of wearable".encode()
        for v in ("laoyou", "boss"):            # 周围固定角色的声纹（Wearable 联调台：注册角色 → 批量取声纹 → 带 person_id 写转写）
            ctx.blob_storage.external[f"wearable/voiceprint/demo/{v}.m4a"] = f"mock voiceprint of {v}".encode()
    for i in seed.get("items", []):
        vis_src = VisibilitySource(i.get("visibility_source", VisibilitySource.DECLARED))
        rec = ItemRecord(
            item_id=i["item_id"], account_domain=i["account_domain"], user_id=i["user_id"],
            owner_app_id=i["owner_app_id"], kind=i["kind"], subtype=i["subtype"], external_id=i["external_id"],
            schema_version=i["schema_version"], kind_version=i["kind_version"], payload=i["payload"],
            visibility=i["visibility"], visibility_source=vis_src,
            created_at=i["occurred_at"], updated_at=i["occurred_at"], occurred_at=i["occurred_at"],
            source=i.get("source"), context=i.get("context"), metadata=i.get("metadata"),
            thread_id=i.get("thread_id") or default_thread_id(i["kind"], i["subtype"], i["external_id"], i["payload"]),
            # 预置数据不进入观察层：叙事的故事由写入的新数据现场生成（mock_data/README.md）
            processing={Stage.SEGMENTING: StageStatus.SKIPPED})
        existing = ctx.items.get(rec.account_domain, rec.user_id, rec.item_id)
        if existing is None:
            ctx.items.insert(rec)
        else:
            ctx.items.update(rec, existing.version)
        out.items += 1
    for p in _load(directory, "permissions.json").get("permissions", []):
        ctx.permissions.save(PermissionRecord(
            p["permission_id"], p.get("account_domain", domain), p.get("user_id", user), p["owner_app_id"],
            p["grantee_app_id"], p["level"], p["set_by"], p["updated_at"], p.get("scope"), p.get("item_ids"),
            p.get("session_id")))
        out.permissions += 1
    out.persons = load_graph_seed(ctx.people.repo, directory, domain)
    logger.info("mock 数据已加载 apps={} items={} persons={} permissions={}", out.apps, out.items, out.persons,
                out.permissions)
    return out


def load_graph_seed(repo: Any, directory: Path, domain: str = "demo") -> int:
    """社交图谱的 mock 数据，写进人物仓储（内存模式每个进程启动时加载；MySQL 由 scripts/seed_mock.py 写一次）。
    样本、归属没写用户的，取它所属人物的用户。"""
    n = 0
    owner: dict[str, tuple[str, str]] = {}
    for p in _load(directory, "persons.json").get("persons", []):
        rec = PersonRecord(p["person_id"], p.get("account_domain", domain), p["user_id"], p["person_type"], p["source"],
                           p["created_at"], p.get("updated_at", p["created_at"]), p.get("name"),
                           list(p.get("aliases", [])), p.get("description"), p.get("relation_to_user"),
                           p.get("confidence"))
        owner[rec.person_id] = (rec.account_domain, rec.user_id)
        n += repo.insert(rec)
    samples = []
    for x in _load(directory, "samples.json").get("samples", []):
        d, u = owner.get(x["person_id"], (domain, ""))
        samples.append(SampleRecord(x["sample_id"], x["person_id"], x["modality"], x["quality"], x["created_at"],
                                    x.get("ref"), x.get("from"), d, u, x.get("kind", "anchor"),
                                    "image" if x["modality"] in ("face", "body") else "audio"))
    repo.add_samples(samples)
    for r in _load(directory, "relations.json").get("relations", []):
        repo.put_relation(RelationRecord(
            r["relation_id"], r.get("account_domain", domain), r["user_id"], r["from_person_id"], r["to_person_id"],
            r["type"], r["source"], r["created_at"], r.get("description"), r.get("confidence")))
    rows = []
    for a in _load(directory, "attributions.json").get("attributions", []):
        d, u = owner.get(a["person_id"], (domain, ""))
        rows.append(AttributionRecord(a["attribution_id"], a["item_id"], a["locator"], a["role"], a["person_id"],
                                      a["source"], a.get("cluster_id"), a.get("confidence"), d, u, 1,
                                      a.get("updated_at", "")))
    repo.upsert_attributions(rows)
    return n
