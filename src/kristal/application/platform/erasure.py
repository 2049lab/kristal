"""用户注销擦除与延迟复查（docs/api.md §6 `POST /v1/users:delete`、§13 `POST /admin/v1/users:delete`）。

平台管理端和开通了委托注销的账号服务共用 erase_user：
- 先通过回调删除外部对象存储文件（样本音频/图片、Blob 文件），全部成功后再删数据库元数据与原文，防止存储瞬时故障导致孤儿文件泄漏；
- 注销瞬间仍在执行的异步任务（T1–T4、社交图谱提取、画像蒸馏）可能会把派生数据写回数据库，且任务与注销之间无全局大锁，
  因此注销后延迟投递一张复查任务（user.erase_recheck）再清理一遍；若期间调用方又主动写入了新数据，则视为新注册用户跳过。
"""

from __future__ import annotations

from kristal.domain.models import Lane
from kristal.domain.ports import Task
from kristal.infrastructure.telemetry import trace
from kristal.infrastructure.telemetry.logs import step

from ..pipeline.tasks import TaskHandler, TaskName
from ..support import AppContext


def erase_user(ctx: AppContext, domain: str, user: str) -> tuple[list[str], list]:
    """删除账号域内该用户的全部数据（原文证据、文件、观察、全部记忆切面、社交图谱、人物与画像、授权）；审计与变更流保留。"""
    def remove_sample(sample):
        if sample.ref and sample.ref.get("key"):
            ctx.recognition.media.delete(sample.ref)

    samples = ctx.people.delete_user(domain, user, remove_sample if ctx.recognition is not None else None)
    ctx.blobs.delete_user(domain, user, ctx.blob_storage.remove)
    item_ids = ctx.items.delete_user(domain, user)
    if ctx.recognition is not None:
        ctx.recognition.ids_repo.delete_user(domain, user)
    ctx.permissions.delete_user(domain, user)
    ctx.tickets.delete_user(domain, user)
    ctx.tokens.delete_user(domain, user)
    if ctx.pipeline is not None:
        ctx.pipeline.delete_user(domain, user)
    else:
        for repo in ctx.derived:
            repo.delete_user(domain, user)
        if ctx.retrieval is not None:
            ctx.retrieval.vectors.delete_user(domain, user)
    return item_ids, samples


def schedule_recheck(ctx: AppContext, domain: str, user: str, deletion_id: str) -> None:
    """注销后延迟投递异步复查；未挂载生产链路时无在途任务，跳过。"""
    rt = ctx.pipeline
    if rt is None:
        return
    rt.dispatcher.submit(
        Task(TaskName.ERASE_RECHECK, {"account_domain": domain, "user_id": user, "deletion_id": deletion_id},
             f"erase:{deletion_id}", Lane.BULK, trace.trace_id()),
        rt.config.erase_recheck_seconds,
    )


def reused(ctx: AppContext, domain: str, user: str) -> bool:
    """判断注销后调用方是否又主动为该用户写入了新数据（原文、手动注册人物或 anchor 锚点样本）。
    在途异步任务只会写回派生数据、自动建 me / memory 角色或 observed 样本，不会产生上述主动数据。"""
    if ctx.items.of_user(domain, user):
        return True
    persons = ctx.people.repo.list(domain, user, include_hidden=True)
    if any(p.source == "user" and p.person_type != "user" for p in persons):
        return True
    return any(s.kind == "anchor" for s in ctx.people.repo.samples_of(domain, user, [p.person_id for p in persons]))


class EraseRecheck(TaskHandler):
    name = TaskName.ERASE_RECHECK

    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    def lock_key(self, task: Task) -> str | None:
        return f"erase:{task.args['account_domain']}:{task.args['user_id']}"

    def run(self, task: Task) -> None:
        a = task.args
        d, u = a["account_domain"], a["user_id"]
        if reused(self.ctx, d, u):
            step("注销复查", f"用户 {d}:{u} 注销后又有新主动写入，视为新用户，跳过清理", deletion_id=a["deletion_id"])
            return
        item_ids, samples = erase_user(self.ctx, d, u)
        step("注销复查", f"用户 {d}:{u} 注销延迟复查完成：清理在途任务写回的数据", deletion_id=a["deletion_id"],
             item_ids=item_ids, samples=[s.sample_id for s in samples])


def task_handlers(ctx: AppContext) -> list[TaskHandler]:
    return [EraseRecheck(ctx)]
