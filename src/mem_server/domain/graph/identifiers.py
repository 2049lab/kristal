"""身份比对的两种策略（concepts §8.4），都实现 Identifier：

- HintIdentifier：只用调用方给的线索（role=user → 本人；名字和已认识的人同名或同别名 → 他），不调模型。
  单测、本地 mock 用；模型不可用时兜底——宁可新建未知人物，也不认错。
- ModelIdentifier：多模态模型（omni）。人物表、样本、整段素材、代表片段一起交给模型；模型只看短代号。
  以后换声纹、人脸向量：再写一个 Identifier，PersonService 不用改。
"""

from __future__ import annotations

import contextvars
import hashlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from typing import Sequence

from ..ports import Generator
from .directory import PersonCodec, real_name
from .phonetic import sounds_like
from .identify import Candidate, Identifier, Material, Subject, Verdict
from .identify_prompts import IDENTIFY, MARGIN, VERIFY, lines_of, person_blocks
from .persons import MID_CONFIDENCE

VERIFY_PARALLEL = 4  # 复核最多几路并行（受模型并发配额约束）【初值】
VERIFY_RIVALS = 4   # 复核时一起打分的其他候选人（有同模态样本的）最多几个【初值】


class HintIdentifier(Identifier):
    def identify(self, subjects: Sequence[Subject], material: Material | None, candidates: Sequence[Candidate],
                 trace: str = "-") -> list[Verdict]:
        me = next((c for c in candidates if c.card.is_user), None)
        out, used = [], set()
        for s in subjects:
            if s.hint_role == "user" and me is not None:
                out.append(Verdict(s.key, me.card.code, 0.99, "调用方标明是用户本人"))
                used.add(me.card.code)
                continue
            name = real_name(s.hint_name)
            pool = [c for c in candidates if name and not c.card.is_user and c.card.code not in used]
            names = {c.card.code: [c.card.name, *c.card.aliases, *c.card.spoken_names] for c in pool}
            hit = next((c for c in pool if name in names[c.card.code]), None)
            if hit is None and name:   # 按读音（ASR 把名字写错）：只有一个人对得上才算
                heard = [c for c in pool if sounds_like(name, names[c.card.code])]
                hit = heard[0] if len(heard) == 1 else None
            if hit is not None:
                used.add(hit.card.code)
                out.append(Verdict(s.key, hit.card.code, 0.86, "名字线索和已认识的人一致"))
            else:
                out.append(Verdict(s.key, None, 0.0, "没有可用的线索"))
        return out


class ModelIdentifier(Identifier):
    """先用线索定下本人（调用方明确标了 role=user 的不交给模型），其余交给多模态模型。"""

    def __init__(self, generator: Generator):
        self.generator = generator
        self.hints = HintIdentifier()

    def identify(self, subjects: Sequence[Subject], material: Material | None, candidates: Sequence[Candidate],
                 trace: str = "-") -> list[Verdict]:
        fixed = {v.key: v for v in self.hints.identify([s for s in subjects if s.hint_role == "user"], None, candidates)
                 if v.person_id}
        rest = [s for s in subjects if s.key not in fixed]
        if not rest:
            return [fixed[s.key] for s in subjects]
        pool = list(candidates)  # 线索定下的本人仍留在候选里：别的对象也可能是他（分离把一个人拆开了，decisions/0014）
        codec = PersonCodec([c.card.code for c in pool if not c.card.is_user],
                            directory={c.card.code: c.card for c in pool})
        payload = {
            "candidates": [{"code": codec.short(c.card.code), "name": c.card.name,
                            "clips": [asdict(m) for m in c.clips]} for c in pool if not c.card.is_user],
            "subjects": [{"key": s.key, "modality": s.modality, "hint_name": real_name(s.hint_name),
                          "clips": [asdict(m) for m in s.clips]} for s in rest],
        }
        me = next((c for c in pool if c.card.is_user), None)
        if me is not None and me.clips:
            payload["candidates"].insert(0, {"code": "me", "name": me.card.name, "clips": [asdict(m) for m in me.clips]})
        if material is not None:
            payload["material"] = {"media": asdict(material.media) if material.media else None,
                                   "transcript": material.transcript, "caption": material.caption}
        payload["text_codes"] = ["me"] if me is not None else []
        payload["persons"] = codec.table()
        out = self.generator.run(IDENTIFY, payload, trace=trace)
        # 复核用的人设：每个候选人在人物表里的那一段（身份、声音特点、画像），和比对时看到的一样
        blocks = person_blocks(payload["persons"])
        personas = {c.card.code: blocks.get("{{me}}" if c.card.is_user else f"{{{{{codec.short(c.card.code)}}}}}", "")
                    .split("：", 1)[-1] for c in pool}
        transcript = material.transcript if material is not None else ""
        got = {}
        for r in out["results"]:
            code = None if r["person"] == "new" else codec.long(r["person"])
            if code == "me" and me is not None:
                code = me.card.code
            got[r["key"]] = Verdict(r["key"], code, r["confidence"] if code else min(r["confidence"], 0.4), r["reason"])
        by_key = {s.key: s for s in rest}
        todo = [k for k, v in got.items() if v.person_id and v.confidence >= MID_CONFIDENCE]  # 中档也会给出代号，一样复核
        if todo:
            # 各对象的复核互不依赖：并行做，总耗时约等于最慢的一次，而不是逐个相加
            with ThreadPoolExecutor(max_workers=min(VERIFY_PARALLEL, len(todo))) as ex:
                # 每个任务带一份调用方的上下文（链路 ID 等），模型调用的日志才能串到这次比对上
                futs = [ex.submit(contextvars.copy_context().run, self._verify, by_key[k], got[k], pool, personas,
                                  transcript, trace) for k in todo]
                got.update(zip(todo, [f.result() for f in futs]))
        return [fixed.get(s.key) or got[s.key] for s in subjects]

    def _verify(self, subject: Subject, v: Verdict, pool: Sequence[Candidate], personas: dict[str, str],
                transcript: str, trace: str) -> Verdict:
        """复核一个给了代号的判断：只看这一个对象，和几个最可能的人逐个打分（干扰少、专注比较）。
        证据和比对时一样是三类：声音（长相）和样本、人设（他说的话对不对得上这个人）、素材的上下文。
        - 判给的人领先第二名至少 MARGIN：保持原判断（高档还是高档，中档还是中档）；
        - 领先不够或被反超：不给代号（宁可新建，也不把代号给可能错的人）。"""
        claimed = next((c for c in pool if c.card.code == v.person_id), None)
        if claimed is None or not claimed.clips or not subject.clips:
            return v  # 没有样本可比（只靠上下文认出的）：保持原判断
        rivals = [c for c in pool if c.card.code != v.person_id and c.clips][:VERIFY_RIVALS]
        if not rivals:
            return v
        # 按（对象, 代号）的哈希排顺序再编字母：判给的人不总在 A 位，避免模型的位置偏好；同样的输入顺序不变
        order = sorted([claimed, *rivals], key=lambda c: hashlib.sha1(f"{subject.key}:{c.card.code}".encode()).hexdigest())
        letters = {c.card.code: chr(ord("A") + i) for i, c in enumerate(order)}
        payload = {"subject": {"clips": [asdict(m) for m in subject.clips], "said": lines_of(transcript, subject.key)},
                   "context": transcript,
                   "candidates": [{"code": letters[c.card.code], "clips": [asdict(m) for m in c.clips],
                                   "persona": personas.get(c.card.code, ""), "claimed": c is claimed} for c in order]}
        try:
            out = self.generator.run(VERIFY, payload, trace=trace)
        except Exception:  # noqa: BLE001  复核失败：保守起见不给代号
            return Verdict(v.key, None, 0.3, v.reason + "（复核失败）")
        scores = out["scores"]
        mine = scores.get(letters[claimed.card.code], 0.0)
        best_rival = max((scores.get(letters[c.card.code], 0.0) for c in rivals), default=0.0)
        if mine >= best_rival + MARGIN:
            return v
        # 分不开（判给的人只是略高）或被反超：都不给代号。中档的代号调用方照样会写进转写，给错了一样是认错；
        # 中档只留给“明显最像、但整体证据不够硬”的情况（复核领先够了、第一遍的置信度在中档）
        return Verdict(v.key, None, 0.3, f"{v.reason}（复核分不开：{mine:.2f} vs {best_rival:.2f}）")
