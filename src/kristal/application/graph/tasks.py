"""社交图谱的异步任务（都调模型，走 heavy 池；concepts §8.4、§8.7）。

- person.identify：一张比对单。锁 identify:{账号域}:{用户}——同一用户的比对串行，避免同一个陌生人被两次比对各建一个；
- person.describe：一个人的外貌、声音特点。锁 describe:{人物}；
- person.profile：一个人的画像（用某一天的材料更新 / 只用已有的信号重新蒸馏）。锁 profile:{账号域}:{用户}:{人物}——同一人的画像串行，快照链不乱；
- person.interpret：一个人画像的第二层（解读）。和画像同一把锁：同一人的两层写入串行；
任务体只有 ID，执行时读最新状态；重复执行结果不变（比对单已完成就直接结束）。
"""

from __future__ import annotations

from kristal.domain.models import Pool
from kristal.domain.ports import Task

from ..pipeline.tasks import TaskHandler, TaskName


class IdentifyPersons(TaskHandler):
    name = TaskName.IDENTIFY
    pool = Pool.HEAVY

    def __init__(self, ctx):
        self.ctx = ctx

    def lock_key(self, task: Task) -> str | None:
        return f"identify:{task.args['account_domain']}:{task.args['user_id']}"

    def run(self, task: Task) -> None:
        a = task.args
        if self.ctx.recognition is not None:   # 可选能力：关掉之后，队列里剩下的任务直接确认掉
            self.ctx.recognition.run(a["account_domain"], a["user_id"], a["identification_id"], task.trace)

    def on_poison(self, task: Task, error: BaseException) -> None:
        """反复失败：比对单标成 failed，调用方可以重提。"""
        a, rec = task.args, self.ctx.recognition
        if rec is None:
            return
        x = rec.ids_repo.get(a["account_domain"], a["user_id"], a["identification_id"])
        if x is not None and x.status == "pending":
            from kristal.domain import timeutil
            from .recognition import IDENTIFY_TTL
            x.status, x.error, x.updated_at = "failed", "比对反复失败，请稍后重提", timeutil.iso(timeutil.now())
            rec.ids_repo.save(x, IDENTIFY_TTL)


class DescribePerson(TaskHandler):
    name = TaskName.DESCRIBE
    pool = Pool.HEAVY

    def __init__(self, ctx):
        self.ctx = ctx

    def lock_key(self, task: Task) -> str | None:
        return f"describe:{task.args['person_id']}"

    def fingerprint(self, task: Task) -> str | None:
        """描述的输入：这个人（含合并进来的）的样本、名字和关系、描述；不含它自己写的外貌、声音特点。"""
        a, people = task.args, self.ctx.people
        d, u, pid = a["account_domain"], a["user_id"], a["person_id"]
        p = people.lookup(d, u, [pid]).get(pid)
        if p is None:
            return None
        ids = people.with_merged(d, u, [p.person_id])[p.person_id]
        smp = sorted(f"{s.sample_id}:{int(s.usable)}" for s in people.repo.samples_of(d, u, ids))
        return f"{p.person_id}|{p.name}|{p.relation_to_user}|{p.description}|{','.join(smp)}"

    def run(self, task: Task) -> None:
        a = task.args
        if self.ctx.recognition is not None:
            self.ctx.recognition.describe(a["account_domain"], a["user_id"], a["person_id"], task.trace)


class RefreshProfile(TaskHandler):
    name = TaskName.PROFILE
    pool = Pool.HEAVY

    def __init__(self, ctx):
        self.ctx = ctx

    def lock_key(self, task: Task) -> str | None:
        a = task.args
        return f"profile:{a['account_domain']}:{a['user_id']}:{a['person_id']}"

    def fingerprint(self, task: Task) -> str | None:
        """这一天用的材料：那一天这种记忆（日叙事）的 ID、生成依据的 revision、版本。素材、改口、订正、补传让叙事重写时都会变；
        只重新蒸馏（合并后，没有单元）不查。"""
        a, pp = task.args, self.ctx.person_profiles
        if pp is None or not a.get("source") or not a.get("unit"):
            return None
        return pp.input_fingerprint(a["account_domain"], a["user_id"], a["source"], a["unit"])

    def run(self, task: Task) -> None:
        a = task.args
        if self.ctx.person_profiles is None:
            return
        source, unit = a.get("source", ""), a.get("unit", "")
        if "unit" not in a and a.get("mode") == "daily":  # 升级前投的旧任务（按人生叙事的某一天）：换成新的写法
            source, unit = "life_timeline", f"day:{a['day']}"
        self.ctx.person_profiles.run(a["account_domain"], a["user_id"], a["person_id"], source, unit, task.trace)


class InterpretPerson(TaskHandler):
    """画像的第二层（解读）：读最新一份快照，各项自己判断要不要重写（指纹、最短间隔），所以不用任务级的指纹。"""
    name = TaskName.INTERPRET
    pool = Pool.HEAVY

    def __init__(self, ctx):
        self.ctx = ctx

    def lock_key(self, task: Task) -> str | None:
        a = task.args
        return f"profile:{a['account_domain']}:{a['user_id']}:{a['person_id']}"

    def run(self, task: Task) -> None:
        a = task.args
        if self.ctx.person_interpretations is not None:
            self.ctx.person_interpretations.run(a["account_domain"], a["user_id"], a["person_id"], task.trace)
