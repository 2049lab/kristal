"""T4 `memory.build`（internals/pipeline.md §5.5 MemoryBuildService）：重建一个工作单元的记忆。

读脏标记 → 记忆模型收集全部输入 → 配料表 = 输入的组的并集 → 生成 → 条件写入（built_revision 只增不减）→
发 memory.* 变更 → 标脏上一级（只往上，不往后）。每次都用这个单元的**全部**输入从头写，结果和到达顺序无关。
"""

from __future__ import annotations

from datetime import datetime, timezone

from kristal.domain import timeutil
from kristal.domain.access.reading import qualified
from kristal.domain.memory.model import MemoryRecord, UserKey
from kristal.domain.models import Pool
from kristal.domain.ports import Task
from kristal.infrastructure.telemetry.logs import step

from ..pipeline.tasks import TaskHandler, TaskName



class BuildUnit(TaskHandler):
    name = TaskName.BUILD
    pool = Pool.HEAVY  # 一次要调几次模型、几分钟：整个任务进耗时池，锁持有到写完、做完才确认消息

    def __init__(self, rt):
        self.rt = rt

    def lock_key(self, task: Task) -> str | None:
        a = task.args
        return f"build:{a['account_domain']}:{a['user_id']}:{a['memory_type']}:{a['unit']}"

    def run(self, task: Task) -> None:
        a, rt = task.args, self.rt
        d, u, mt, unit = a["account_domain"], a["user_id"], a["memory_type"], a["unit"]
        model = rt.models.get(mt)
        regen = a.get("reason") == "regenerated"
        # 读脏标记时连戳一起记下：生成期间下级重写、又来标脏（revision 可能不变），清除时戳对不上就不删，留给下一次
        st = rt.dirty.stamped(d, u, mt, unit)
        rev, stamp = (st if st else (None, None))
        if model is None or (rev is None and not regen):
            # 类型未注册（如滚动发布时旧实例收到新类型的任务）不清脏标记：等新实例或巡检再来
            step("1 读脏标记", f"{mt} / {unit} 没有待重建的（已被别的实例处理，或类型未注册），结束", memory_type=mt, unit=unit,
                 registered=model is not None, dirty=st, args=a)
            return
        if rev is None:  # 重新生成不依赖脏标记：标记可能已被同一单元先执行的 T4 清掉
            rev = rt.segments.latest_revision(d, u)
        key = UserKey(d, u)
        existing = rt.memories.get(d, u, mt, unit)
        ready = model.ready(key, unit, rt.reader)
        step("1 读脏标记", f"{mt} / {unit}：脏标记 revision={rev}，" + ("重新生成，" if regen else "") +
             ("已有一版（v" + str(existing.version) + "，依据 revision " + str(existing.built_revision) + "）" if existing
              else "还没生成过") + f"，素材{'已收完' if ready else '还没收完'}", memory_type=mt, unit=unit, revision=rev,
             stamp=stamp, regenerate=regen, ready=ready, existing=existing, args=a)
        if not ready:  # 素材还没收完：保留脏标记，过一个防抖周期再来；等待有上限
            # 上限从“这一轮开始等”算（第一次发现没收完时记进任务的 _waiting_since，重投时带着），但不早于上一版写成的时间：
            # 写好很久后才来的变动（补传、订正归属）不会一来就被当成等满了；重投的过期任务带着上一轮的起点，也不会让新一轮提前收工。
            # 一直在录时，每轮从上一版写完后不久开始，最多每隔这么久更新一次
            now = rt.clock.now().timestamp()
            last = timeutil.parse(existing.updated_at).timestamp() if existing and existing.updated_at else 0.0
            since = max(float(a.get("_waiting_since", now)), last)
            why = model.wait_reason(key, unit, rt.reader)
            if now - since < rt.config.ready_max_wait_hours * 3600:
                rt.submit_build(d, u, mt, unit, task.lane, task.trace, delay=model.debounce(unit),
                                reason=a.get("reason"), extra={"_waiting_since": since})
                step("2 等素材", f"素材还没收完（{why or '未说明'}），保留脏标记，{model.debounce(unit):.0f} 秒后再来"
                     f"（这一轮已等 {now - since:.0f} 秒，上限 {rt.config.ready_max_wait_hours} 小时）", unit=unit, revision=rev,
                     waiting=why, waiting_since=timeutil.iso(datetime.fromtimestamp(since, timezone.utc)),
                     waited_seconds=round(now - since))
                return
            step("2 等素材", f"素材还没收完（{why or '未说明'}），但这一轮已等满 {rt.config.ready_max_wait_hours} 小时，照常生成一版中间版",
                 unit=unit, waiting=why, waited_seconds=round(now - since))
        # 先记下此刻的 revision 再读素材：这一版读到的素材至少新到这里，记作它的依据（避免之后的标脏再重写一遍）
        built = max(rev, rt.segments.latest_revision(d, u))
        if existing is not None and not regen and not model.reads_memories(unit) and existing.built_revision >= rev:
            # 直接读段的单元：已有的结果生成时读到的段已经不比这次标脏时旧（上一次生成时新段已经在了），不用再写一遍。
            # 读下一级记忆的单元（月、年）不按 revision 判断：下一级变了，素材的 revision 可能没变；重新生成也不跳过
            rt.dirty.clear(d, u, mt, unit, rev, stamp)
            step("3 判断是否最新", f"已有的一版依据 revision {existing.built_revision} ≥ 这次标脏的 {rev}，已是最新，清脏标记、不重写",
                 unit=unit, revision=rev, built_revision=existing.built_revision)
            return
        inp = model.gather(key, unit, rt.reader)   # 判断完“已是最新”再读素材：跳过的那次不白读一整天的段
        step("4 收集素材", f"{unit} 的输入：主素材 {len(inp.primary)}、上下文 {len(inp.context)}、下一级记忆 {len(inp.children)}，"
             f"配料表 {inp.label.label_id(d, u)}", unit=unit, input=inp)
        drafts = model.generate(inp, rt.generator, task.trace)
        step("5 生成", f"生成了 {len(drafts)} 条草稿" if drafts else "没有可写的内容（素材都作废或对认识用户没有增益）",
             unit=unit, drafts=drafts)
        change = None
        if not drafts:
            if existing is not None and rt.memories.delete(d, u, mt, unit, built):
                change = ("memory.deleted", existing)
        else:
            draft = drafts[0]
            label = inp.label
            label_id = label.label_id(d, u)
            rt.labels.ensure(d, u, [label])
            same = existing is not None and existing.same_content(draft, label_id)
            ts = timeutil.iso(rt.clock.now())  # 和“距上次生成”的判断用同一个时钟
            rec = MemoryRecord(MemoryRecord.id_of(key, mt, unit, draft.index), d, u, mt, unit, draft.level,
                               draft.content_template, draft.data, draft.start_at, draft.end_at, label_id, label,
                               list(draft.sources), built,
                               version=(existing.version if same else existing.version + 1) if existing else 1,
                               created_at=existing.created_at if existing else ts,
                               updated_at=existing.updated_at if same else ts)
            if existing is None:
                reason = "created"  # 首次生成
            elif regen:
                reason = "regenerated"  # 提示词、模型升级后重新生成
            elif task.args.get("reason") == "children_changed":
                reason = "children_changed"
            else:
                reason = "children_changed" if inp.children else "sources_changed"  # 下级变了 / 素材变了
            saved = rt.memories.save(rec, None if same else reason)
            if saved and not same:
                change = ("memory.updated" if existing else "memory.created", rec)
            step("6 写入", ("内容和已有的一版相同，不升版本" if same else f"写入第 {rec.version} 版（原因 {reason}）") +
                 ("" if saved else "；条件写入没成功（已有更新的结果，依据 revision 只增不减）"), unit=unit, same=same,
                 saved=saved, reason=reason, memory=rec)
        # 顺序很重要：先写变更、给父单元标脏，最后才清自己的脏标记。中途崩溃时自己的脏标记还在，重试或巡检会把
        # 整件事再做一遍（结果相同）；反过来的话，崩在两步之间父单元就永远不会重建
        if change is not None:
            typ, rec = change
            payload = model.change(rec, typ)
            if payload is not None:   # 有的类型（外部记忆框架的账本）不发变更
                rt.ctx.add_change(d, u, self._recipients(d, rec), payload, "memories")
            rt.submit_index(d, u, mt, [rec.memory_id], task.lane, task.trace)
            self._chapters(d, u, model, rec, typ)
        # 要用这条记忆更新谁的画像由记忆类型定（默认没有）。只在素材收完后的那一版触发：素材线一直开着、到了等待上限强制写的
        # 中间版不触发（internals/life-events.md）。收完后内容没变也要触发：中间版和最终版内容相同时，中间版没触发过画像；
        # 记忆被删除（这一天的素材全部作废）同样触发，让画像服务撤回这个单元以前记下的信号；同一天的多次请求由画像任务按天防抖合并
        deleted = change is not None and change[0] == "memory.deleted"
        if ready and (drafts or deleted):
            rec = change[1] if change is not None else rt.memories.get(d, u, mt, unit)
            if rec is not None:
                rt.request_profiles(d, u, mt, model.profile_requests(unit, rec), task.trace)
        parents = model.parents(unit) if (change is not None or existing is None) else set()
        if parents:
            rt.dirty.mark(d, u, mt, {p: built for p in parents})
        cleared = rt.dirty.clear(d, u, mt, unit, rev, stamp)
        step("7 下游", f"结果 {change[0] if change else '没有变化'}；标脏上一级 {sorted(parents)}；自己的脏标记"
             f"{'已清除' if cleared else '保留（生成期间又被标脏，留给下一次）'}", unit=unit, revision=rev,
             result=change[0] if change else "unchanged", parents=sorted(parents), cleared=cleared,
             notes=[x.notes for x in drafts])
        for p in parents:
            rt.submit_build(d, u, mt, p, task.lane, task.trace, delay=model.debounce(p), reason="children_changed")

    def _chapters(self, d: str, u: str, model, rec: MemoryRecord, typ: str) -> None:
        """叙事章节写到的事件（人生叙事）：章节重写时整体替换、删除时清掉；别的记忆类型、不是章节的返回 None，不碰。"""
        links = model.chapter_links(rec)
        if links is None or self.rt.life_events is None:
            return
        self.rt.life_events.replace_chapter(d, u, rec.memory_id, [] if typ == "memory.deleted" else links)

    def _recipients(self, domain: str, rec: MemoryRecord) -> set[str]:
        """变更只给 ID：发给对配料表里每一类都有资格的 app（能不能读到内容，读取时再按权限判断）。"""
        return {app.app_id for app in self.rt.ctx.domain_apps(domain)
                if all(qualified(app, g.owner_app_id, g.kind, g.subtype) for g in rec.label.groups)}
