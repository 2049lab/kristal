"""`memory.index`：把一条记忆写进向量索引（proposal 2026-11-12 §6.4）。

任务只带 (账号域, 用户, 记忆类型, memory_id)，执行时读最新的记录一次追平：记录在 → 切块、向量化、整体替换这条记忆的块；
记录不在（素材全部作废后被 T4 删掉）→ 删掉它的块。同一个 ID 可能先删后又生成回来，任务先后顺序不定，
按最新状态做，最后一次执行的结果总是对的；重复执行结果不变。
向量里不放人名（index_renderer）：名字只在读取时按最新的人物表渲染。写向量失败只重试这一步，不重跑叙事生成。
"""

from __future__ import annotations

from kristal.domain.ports import Task, VectorDoc
from kristal.infrastructure.telemetry.logs import step

from ..pipeline.tasks import TaskHandler, TaskName
from .read import index_renderer


class IndexMemory(TaskHandler):
    name = TaskName.INDEX

    def __init__(self, rt):
        self.rt = rt

    def lock_key(self, task: Task) -> str | None:
        return f"index:{task.args['memory_id']}"  # 同一条记忆的替换串行：先写后删两步之间不被另一次插进来

    def fingerprint(self, task: Task) -> str | None:
        """向量要和记忆的这一版一致：版本号、配料表；删了就是 deleted。"""
        a = task.args
        found = self.rt.memories.get_many(a["account_domain"], a["user_id"], [a["memory_id"]])
        return f"v{found[0].version}:{found[0].label_id}" if found else "deleted"

    def run(self, task: Task) -> None:
        a, rt = task.args, self.rt
        d, u, mt, mid = a["account_domain"], a["user_id"], a["memory_type"], a["memory_id"]
        r = rt.ctx.retrieval
        if r is None or not r.vectors.enabled or r.embedder is None:
            step("跳过", "没有配置向量索引，结束", memory_id=mid)
            return
        found = rt.memories.get_many(d, u, [mid])
        model = rt.models.get(mt)
        if not found or model is None:
            r.vectors.delete(d, u, mt, mid)
            step("删除", f"记忆 {mid} 已不存在（或类型未注册），删掉它在向量索引里的块", memory_id=mid, memory_type=mt,
                 registered=model is not None)
            return
        m = found[0]
        texts = model.chunks(m, index_renderer(rt.models, m))
        vectors = r.embedder.embed(texts) if texts else []
        doc = VectorDoc(d, u, mt, mid, m.level[:32], str(m.data.get("period", m.unit))[:64],
                        int(m.start_at.timestamp() * 1000), int(m.end_at.timestamp() * 1000), m.label_id, m.version)
        r.vectors.replace(doc, vectors)
        step("写入", f"记忆 {mid} 第 {m.version} 版切成 {len(texts)} 块、共 {sum(len(t) for t in texts)} 字，整体替换向量索引里的块",
             memory_id=mid, version=m.version, chunks=texts, doc=doc)
