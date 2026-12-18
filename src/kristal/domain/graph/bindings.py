"""说话人标签 → 人物（concepts §8.3）：写入方在一条素材线里对某个说话人标签（sender.id）声明的最新身份。

约定：同一个写入方、同一个 thread_id 里，同一个 sender.id 永远是同一个人。以**时间线上最新的文件**里声明的身份为准
（比文件的 occurred_at，同一时间再比写入时间）：多个 worker 处理顺序不定、补传旧文件，结果都一样。
- 带了 person_id，且这个文件不早于记下的那次声明：这次声明的身份；和记下的不一样 → 变了，同一条素材线里这个标签的句子回填成新身份；
- 带了 person_id，但这个文件比记下的那次声明更早：不改映射，这个文件里的句子也按记下的身份；
- 显式 person_id: null：认不出（其他人）；和记下的不一样 → 变了，之前的句子改回“其他人”；
- 没带 person_id：没有新判断，沿用记下的身份（这次的句子也归给它）；第一次出现时记成“还没有身份”。
只在有 sender.id 的数据上生效（对话消息、转写分段）；没有说话人标签的数据不进这里。存储：mem_speaker_bindings。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from typing import Mapping

ABSENT = object()   # 这次写入没有带 person_id（和显式 null 区分）


@dataclass
class SpeakerBinding:
    binding_key: str
    account_domain: str
    user_id: str
    owner_app_id: str
    thread_id: str
    cluster: str
    person_id: str | None
    declared: bool
    item_id: str
    version: int
    created_ms: int
    updated_ms: int
    declared_ms: int = 0   # 最近一次声明所在文件的时间（occurred_at，毫秒）：比它早的文件的声明不生效
    written_ms: int = 0    # 那个文件的写入时间（毫秒）：同一时间的文件再比它


def binding_key(d: str, u: str, app: str, thread: str, cluster: str) -> str:
    return hashlib.sha1("\x1f".join([d, u, app, thread, cluster]).encode()).hexdigest()


@dataclass(frozen=True)
class Decision:
    """一条原文比对完的结果：resolved 每个标签这次归给谁（None = 其他人）；upserts 要写回的映射；changed 身份变了的标签。"""
    resolved: dict[str, str | None]
    upserts: list[SpeakerBinding]
    changed: set[str]


def decide(d: str, u: str, app: str, thread: str, item_id: str, existing: Mapping[str, SpeakerBinding],
           declared: Mapping[str, object], now_ms: int, file_ms: int = 0, written_ms: int = 0) -> Decision:
    """declared：这条原文里每个说话人标签声明的身份（person_id / None 显式认不出 / ABSENT 没带）；
    file_ms / written_ms：这条原文的发生时间、写入时间，决定它的声明是不是最新的。"""
    resolved: dict[str, str | None] = {}
    upserts: list[SpeakerBinding] = []
    changed: set[str] = set()
    for cluster, value in declared.items():
        old = existing.get(cluster)
        if value is ABSENT:
            if old is None:  # 第一次出现、没有身份：记下来，之后有了身份才认得出“变了”
                upserts.append(SpeakerBinding(binding_key(d, u, app, thread, cluster), d, u, app, thread, cluster, None,
                                              False, item_id, 1, now_ms, now_ms))
                resolved[cluster] = None
            else:
                resolved[cluster] = old.person_id
            continue
        pid = value if isinstance(value, str) and value else None
        if old is None:
            resolved[cluster] = pid
            upserts.append(SpeakerBinding(binding_key(d, u, app, thread, cluster), d, u, app, thread, cluster, pid, True,
                                          item_id, 1, now_ms, now_ms, file_ms, written_ms))
        elif old.declared and (file_ms, written_ms) < (old.declared_ms, old.written_ms):
            resolved[cluster] = old.person_id   # 更早的文件：声明不生效，句子按记下的（最新文件的）身份
        else:
            resolved[cluster] = pid
            if old.person_id != pid or not old.declared or (old.declared_ms, old.written_ms) != (file_ms, written_ms):
                upserts.append(replace(old, person_id=pid, declared=True, item_id=item_id,
                                       version=old.version + (old.person_id != pid or not old.declared),
                                       updated_ms=now_ms, declared_ms=file_ms, written_ms=written_ms))
            if old.person_id != pid:
                changed.add(cluster)
    return Decision(resolved, upserts, changed)


def declared_speakers(kind: str, payload: dict) -> dict[str, object]:
    """一条原文里每个说话人标签（role 为 participant、带 sender.id 的）声明的身份：person_id / None（显式 null）/ ABSENT。
    同一条原文里同一个标签出现多次时，显式声明优先于没带，多次显式声明取最后一次。没有说话人标签的原文返回空。"""
    out: dict[str, object] = {}

    def note(sender: dict, role: str) -> None:
        sid = sender.get("id")
        if role != "participant" or sid is None or str(sid) == "":
            return
        c = str(sid)
        if "person_id" in sender:
            out[c] = sender["person_id"] if sender["person_id"] else None
        else:
            out.setdefault(c, ABSENT)

    if kind == "conversation":
        # participants 是这个文件的声明表；消息上的 sender.person_id 和它冲突时以消息为准（显式写的优先，多次取最后一次）
        table = {str(pt["id"]): pt for pt in payload.get("participants", []) or [] if isinstance(pt, dict) and pt.get("id")}
        used = {str((m.get("sender") or {}).get("id")) for m in payload.get("messages", []) or []
                if isinstance(m, dict) and m.get("role") == "participant" and (m.get("sender") or {}).get("id")}
        for c in used:
            pt = table.get(c)
            if pt is not None and "person_id" in pt:
                out[c] = pt["person_id"] if pt["person_id"] else None
        for m in payload.get("messages", []) or []:
            if isinstance(m, dict):
                note(m.get("sender") or {}, m.get("role", ""))
    elif kind == "media":
        parts = {p.get("id"): p for p in payload.get("participants", []) or [] if isinstance(p, dict)}
        all_transcripts = [payload.get("transcript")] + [
            f.get("transcript") for f in (payload.get("files") or []) if isinstance(f, dict)
        ]
        for tr in all_transcripts:
            for seg in (tr or {}).get("segments", []) or []:
                s = seg.get("sender") or {}
                info = {**parts.get(s.get("id"), {}), **s}
                note(info, seg.get("role") or parts.get(s.get("id"), {}).get("role") or "participant")
    return out
