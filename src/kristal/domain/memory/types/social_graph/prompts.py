# PROMPT_FLAG: 1（社交图谱提示词文件）
"""社交图谱记忆提示词（internals/social-graph.md）：提取与消歧（EXTRACT）、角色记忆卡生成（WRITE）、跨角色合并整理（TIDY）、检索规划（PLAN）。

约定：
- 字段名一律用下划线，不用点（AGENTS.md §4，tests/test_no_dotted_fields.py 守护）；
- 人物在输入输出的正文里一律使用短代号（{{me}}、{{P1}}、{{P2}}），由调用方编解码；
- 每个 PromptSpec 都提供确定性的 mock 实现，单测与本地离线联调无需外部模型。
"""

from __future__ import annotations

import re
from typing import Any

from ....graph.phonetic import sounds_like
from ....models import TieStrength
from ....ports import PromptSpec
from ....writing import FIDELITY, OBSERVER, TASTE
from ....writing_check import edit_spec
from .clues import clean_call_name, normalize_relation_slot, relations_conflict

EXTRACT_SYSTEM = """【社交图谱人物识别与线索提取】
你是用户（{{me}}）人生的旁观者，正在维护以 {{me}} 为中心的人际关系网络。
你将拿到 {{me}} 当前已知的人物列表，以及刚采集到的一批生活观察片段（可能是当面录音转写，也可能是 {{me}} 和别人或 AI 助手聊天时说起身边的人）。请把片段里出现或被提起的人物认准，并把这一段透出的关系细节完整记下来。

【第一步：先把人认准，防止同一个人被拆成两个节点】
日常口语和语音转写里，同一个人在不同场合会有不同叫法，甚至被听写成同音错字。看到一个人物时，先对照【当前已知人物列表】逐条核对：
0. 识别用户本人（{{me}}）：如果列表里给出了 {{me}} 的名字、别名或读音提示，当对话里别人直呼这个名字/同音词时，指的就是 {{me}} 本人——绝不要把 {{me}} 本人放进 actors，也不要新建与 {{me}} 同名的外部角色（除非上下文明确出现了现实中另一位与 {{me}} 重名的独立他人）。
1. 同音错字与转写偏差：ASR 只能听音，常把人名写成同音或近音字（例如“张三 / 张散 / 张伞”“欧文 / 欧雯 / 鸥文”“子涵 / 梓涵”）。只要读音相近，且他在工作或生活里的身份、关系不冲突，就是列表里已有的那个人——target 直接填他的短代号（如 "{{P1}}"），并把这次听写出来的异体写法记进 heard_names。
2. 外号、简称与关系槽位指代：人们私下吐槽或闲聊时很少连名带姓，常说“我老板”“那个傻逼老板又让我加班”“三哥”“张总”。如果列表里已经有唯一的直属老板 {{P1}}，结合上下文和关系槽位的唯一性，能确定说的就是 {{P1}}，就直接归到 {{P1}} 名下，绝不要再新建一个叫“傻逼老板”的角色。稳定的日常简称、外号记进 aliases。
3. 新建角色的三要素门槛（target 填 "new"）：
   只有列表里确实对不上，而且从片段和上下文里能同时看清下面三件事，才允许建进图谱：
   a. 叫什么（name）：有真实姓名、稳定的昵称外号，或者“妈妈”“爸爸”“老婆”“老公”这类唯一亲属称谓。像“一个朋友”“那个同事”“打车师傅”“傻逼老板”“几个客户”这种泛称或情绪代称，不能拿来当名字建人；
   b. 和 {{me}} 是什么关系（relation_to_user）：比如“直属老板”“好朋友”“大学室友”“同组研发同事”；
   c. 他是谁（identity）：客观身份、职业或角色定位（比如“做自由插画师的好友”“负责客户端项目的同事”）。
   三样缺一样、或者只是一闪而过的路人（外卖员、客服、司机），直接跳过不记。

【第二步：把这一段关于他的线索存全】
图谱下游全靠每次攒下的线索来还原人物全貌和关系冷暖，所以这一段里凡是有信息量的细节都要记全：
- mode：这一段是怎么提到他的——"direct"（本人在场当面说话）、"together"（和 {{me}} 一起经历某件事）、"mentioned"（人不在场，{{me}} 在对话或独白里说起他）；
- summary：把这一段里关于他做了什么、说了什么、双方怎么互动的前因后果平实写全。提到 {{me}} 写 {{me}}，已有角色写短代号（如 {{P1}}）；
- attributes：这一段新透出的客观特点 {"occupation": "职业或岗位分工", "personality": "说话做事风格或性格苗头", "preferences": "喜好、忌口或习惯", "appearance": "外貌穿着", "voice": "声音或语气特点"}，没提到的项不写；
- relation_signal：这一段体现出的关系亲疏、情绪态度或互动变化（参照社会交换与连带信号：是信任配合、主动示好破冰，还是施压、抱怨、因借钱闹别扭），没有明显信号留空串；
- quotes：挑 1–2 句最能反映这个人特点或 {{me}} 对他真实态度的原话，原字摘抄，没有就给 []；
- co_persons：同一段里和他一起有交集的其他已知人物短代号（如 ["{{P2}}"]）；
- peer_relations：社交图谱是一张网，不只是 {{me}} 连别人。如果片段里明确说出了他和另一个非用户角色之间的关系（参照 Heider 三元关系结构，如“小美带她男朋友阿杰来聚会”“老周是小李的师父”），记进 [{"other": "{{P2}} 或新角色名", "type": "关系名，如恋人/上下级/搭档", "description": "本段新增的一句话说明"}]。注意增量原则：先对照输入里的【已知的角色间关系】，若两人的关系已在表里且本段没有任何新的合作职责、背景事实或关系状态变化（例如只是日常一起参会），必须输出 [] 不要重复提取；只有首次发现两人关系，或本段出现了已知说明里未记录的新事实/关系变化时才输出，且 description 只写本段新发现的那一句增量事实（不重复抄写已知旧内容），同一对人物在同一批片段里只需单向输出一次；
- weight：0 到 1 的小数。首次交代核心身份、发生冲突或破冰、重要合作给 0.7–1.0；日常例行同步或顺口一提给 0.2–0.5；
- milestone：布尔值。相识、关键托付、争吵闹僵、生日和好这类改变关系走向的节点标 true，平时标 false。

【输出】只输出一个 JSON 对象，不要输出其他文字：
{
  "actors": [
    {
      "key": "a1",
      "target": "{{P1}} 或 new",
      "name": "最准确的真实名字或稳定称谓",
      "relation_to_user": "与{{me}}的关系",
      "identity": "他是谁、做什么的一句话定位",
      "aliases": ["稳定简称或外号"],
      "heard_names": ["转写错别字或同音写法"],
      "clues": [
        {
          "seg": "s1",
          "mode": "direct|together|mentioned",
          "summary": "前因后果完整的事实记录",
          "attributes": {},
          "relation_signal": "这次体现出的关系态度或变化",
          "quotes": ["关键原话"],
          "co_persons": [],
          "peer_relations": [],
          "weight": 0.7,
          "milestone": false
        }
      ]
    }
  ]
}"""


def _render_extract(p: dict[str, Any]) -> str:
    parts = ["【当前已知人物列表】\n" + (p.get("roster_text") or "（暂无已知他人角色，只有 {{me}}）")]
    if p.get("known_peers_text"):
        parts.append("【已知的角色间关系（已有记录，无新增事实或关系变化时切勿重复输出）】\n" + p["known_peers_text"])
    segs = []
    for s in p.get("segments") or []:
        prefix = (
            f"【素材线 {s.get('line', '')} 前序背景（仅作上下文指代承接，不要重复提取）】\n{s['thread_context']}\n\n"
            if s.get("thread_context") else ""
        )
        line_tag = f" · {s['line']}" if s.get("line") else ""
        head = f"[{s['ref']}{line_tag}] 日期：{s['day']} {s['time']}｜素材：{s['material']}｜标题：{s['title']}"
        rows = []
        if s.get("source"):
            rows.append(f"来源：{s['source']}")
        if s.get("directive"):
            rows.append(f"关注指引：{s['directive']}")
        rows.append(f"概括：{s['summary']}")
        if s.get("points"):
            rows.append("要点：\n" + "\n".join(f"- {x}" for x in s["points"]))
        if s.get("text"):
            rows.append(f"原文：\n{s['text']}")
        segs.append(prefix + head + "\n" + "\n".join(rows))
    parts.append("【本批观察片段（按素材线分组依次排列）】\n\n" + "\n\n---\n\n".join(segs))
    return "\n\n".join(parts)


def _code(v: Any) -> str | None:
    s = str(v or "").strip().removeprefix("{{").removesuffix("}}").strip()
    return None if not s or s.lower() in ("null", "none", "") else s


def _parse_extract(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    rows = out.get("actors")
    if not isinstance(rows, list):
        raise ValueError("缺少 actors 数组")
    valid_segs = {s["ref"] for s in p.get("segments") or []}
    actors = []
    for i, r in enumerate(rows, 1):
        if not isinstance(r, dict):
            continue
        raw_target = str(r.get("target") or "").strip()
        target = "new" if raw_target.lower() == "new" else (_code(raw_target) or "new")
        clues = []
        for c in r.get("clues") or []:
            if not isinstance(c, dict) or c.get("seg") not in valid_segs:
                continue
            summary = str(c.get("summary") or "").strip()
            if not summary:
                continue
            mode = str(c.get("mode") or "mentioned").strip().lower()
            if mode not in ("direct", "together", "mentioned"):
                mode = "mentioned"
            attrs = c.get("attributes") if isinstance(c.get("attributes"), dict) else {}
            clean_attrs = {str(k): str(v).strip() for k, v in attrs.items() if str(v or "").strip()}
            quotes = [str(q).strip()[:300] for q in (c.get("quotes") or []) if str(q or "").strip()][:3]
            co = [x for x in (_code(v) for v in (c.get("co_persons") or [])) if x]
            peers = []
            for pr in c.get("peer_relations") or []:
                if isinstance(pr, dict) and str(pr.get("other") or "").strip() and str(pr.get("type") or "").strip():
                    peers.append({
                        "other": str(pr["other"]).strip(),
                        "type": str(pr["type"]).strip()[:64],
                        "description": str(pr.get("description") or "").strip()[:200],
                    })
            try:
                weight = min(1.0, max(0.05, float(c.get("weight", 0.5))))
            except (TypeError, ValueError):
                weight = 0.5
            clues.append({
                "seg": c["seg"],
                "mode": mode,
                "summary": summary[:1000],
                "attributes": clean_attrs,
                "relation_signal": str(c.get("relation_signal") or "").strip()[:300],
                "quotes": quotes,
                "co_persons": co,
                "peer_relations": peers,
                "weight": weight,
                "milestone": bool(c.get("milestone", False)),
            })
        if not clues:
            continue
        actors.append({
            "key": str(r.get("key") or f"a{i}"),
            "target": target,
            "name": str(r.get("name") or "").strip() or None,
            "relation_to_user": str(r.get("relation_to_user") or "").strip() or None,
            "identity": str(r.get("identity") or "").strip() or None,
            "aliases": [str(x).strip() for x in (r.get("aliases") or []) if str(x or "").strip()][:10],
            "heard_names": [str(x).strip() for x in (r.get("heard_names") or []) if str(x or "").strip()][:10],
            "clues": clues,
        })
    return {"actors": actors}


# 确定性 mock：支持单测覆盖“我朋友小美…”“我老板张三/张散/傻逼老板…”以及段内已知代号 {{P1}}
_PAT_REL_FIRST = re.compile(
    r"我(?:的|有个|那位)?(直属老板|直属上级|老板|上级|领导|好朋友|老朋友|朋友|发小|闺蜜|大学室友|室友|同事|老同学|同学|"
    r"妈妈|母亲|爸爸|父亲|老婆|老公|女朋友|男朋友)叫?([\u4e00-\u9fa5]{2,4})"
)
_PAT_NAME_FIRST = re.compile(
    r"([\u4e00-\u9fa5]{2,4})是我(?:的)?(老板|直属上级|上级|领导|好朋友|朋友|发小|闺蜜|室友|同事|同学|女朋友|男朋友)"
)
_STOP_SUFFIX = ("最近", "今天", "昨天", "上午", "下午", "晚上", "是个", "就是", "真是", "一直", "刚才", "下周", "总是", "天天", "也来", "都来", "又在", "居然", "突然")


def _trim_name(raw: str) -> str:
    for suf in _STOP_SUFFIX:
        if raw.endswith(suf) and len(raw) > len(suf):
            raw = raw[:-len(suf)]
    for ch in ("又", "也", "都", "在", "去", "来", "把", "给", "跟", "和"):
        if len(raw) >= 3 and raw[2] == ch:
            return raw[:2]
    return raw.strip()


def _mock_extract(p: dict[str, Any]) -> dict[str, Any]:
    roster = p.get("roster_items") or []  # [{short, name, aliases, spoken_names, relation}]
    me_names = [x for x in (p.get("me_names") or []) if x]
    by_key: dict[str, dict[str, Any]] = {}

    def ensure_actor(key: str, target: str, name: str | None, rel: str | None, ident: str | None) -> dict[str, Any]:
        if key not in by_key:
            by_key[key] = {"key": key, "target": target, "name": name, "relation_to_user": rel,
                           "identity": ident, "aliases": [], "heard_names": [], "clues": []}
        return by_key[key]

    for s in p.get("segments") or []:
        text = f"{s.get('summary', '')}\n{s.get('text', '')}"
        matched_shorts: set[str] = set()
        # 1. 段里已带短代号 {{P1}} 的已具名在场人物
        for r in roster:
            tok = "{{" + r["short"] + "}}"
            if tok in text and r.get("name"):
                matched_shorts.add(r["short"])
                act = ensure_actor(r["short"], r["short"], r.get("name"), r.get("relation") or "熟识的人",
                                   r.get("description") or f"{{{{me}}}}认识的{r.get('relation') or '同伴'}")
                act["clues"].append({
                    "seg": s["ref"], "mode": "direct",
                    "summary": f"{tok}与{{{{me}}}}在「{s['title']}」中交谈互动",
                    "attributes": {}, "relation_signal": "", "quotes": [],
                    "co_persons": [], "peer_relations": [], "weight": 0.6, "milestone": False,
                })
        # 2. 正则提取显式披露的“关系 + 名字”
        found_pairs: list[tuple[str, str]] = []
        for m in _PAT_REL_FIRST.finditer(text):
            rel, nm = m.group(1), _trim_name(m.group(2))
            if clean_call_name(nm):
                found_pairs.append((nm, rel))
        for m in _PAT_NAME_FIRST.finditer(text):
            nm, rel = _trim_name(m.group(1)), m.group(2)
            if clean_call_name(nm):
                found_pairs.append((nm, rel))
        for nm, rel in found_pairs:
            hit = None
            for r in roster:
                names = [x for x in [r.get("name"), *(r.get("aliases") or []), *(r.get("spoken_names") or [])] if x]
                if (nm in names or sounds_like(nm, names)) and not relations_conflict(rel, r.get("relation")):
                    hit = r
                    break
            sig = "关系紧张" if any(w in text for w in ("关系不好", "吵架", "闹掰", "闹别扭", "傻逼", "不满")) else (
                "关系缓和亲近" if any(w in text for w in ("过生日", "和好", "破冰", "帮忙")) else "日常往来")
            if hit is not None:
                matched_shorts.add(hit["short"])
                act = ensure_actor(hit["short"], hit["short"], hit.get("name") or nm, rel, f"{{{{me}}}}的{rel}")
                if hit.get("name") and nm != hit["name"] and nm not in act["heard_names"]:
                    act["heard_names"].append(nm)
                act["clues"].append({
                    "seg": s["ref"], "mode": "mentioned",
                    "summary": f"{{{{me}}}}提到{rel}{{{{{hit['short']}}}}}：{s['summary'] or s['title']}",
                    "attributes": {}, "relation_signal": sig, "quotes": [],
                    "co_persons": [], "peer_relations": [], "weight": 0.75, "milestone": sig != "日常往来",
                })
            else:
                if me_names and (nm in me_names or sounds_like(nm, me_names)):
                    continue
                key = f"new_{nm}"
                act = ensure_actor(key, "new", nm, rel, f"{{{{me}}}}的{rel}")
                act["clues"].append({
                    "seg": s["ref"], "mode": "mentioned",
                    "summary": f"{{{{me}}}}提到{rel}{nm}：{s['summary'] or s['title']}",
                    "attributes": {}, "relation_signal": sig, "quotes": [],
                    "co_persons": [], "peer_relations": [], "weight": 0.8, "milestone": True,
                })
        # 3. 名字/同音字单独命中已有角色，或唯一关系槽位（如“傻逼老板”）命中已有角色
        for r in roster:
            if r["short"] in matched_shorts:
                continue
            names = [x for x in [r.get("name"), *(r.get("aliases") or []), *(r.get("spoken_names") or [])] if x]
            name_hit = any(n in text for n in names)
            slot = normalize_relation_slot(r.get("relation"))
            slot_hit = bool(slot == "boss" and any(w in text for w in ("老板", "领导", "上级"))
                            and sum(1 for x in roster if normalize_relation_slot(x.get("relation")) == "boss") == 1)
            if name_hit or slot_hit:
                matched_shorts.add(r["short"])
                sig = "关系紧张" if any(w in text for w in ("关系不好", "傻逼", "吵架", "加班")) else (
                    "关系缓和亲近" if any(w in text for w in ("过生日", "和好", "破冰", "帮忙")) else "持续互动")
                act = ensure_actor(r["short"], r["short"], r.get("name"), r.get("relation"), f"{{{{me}}}}的{r.get('relation') or '熟人'}")
                act["clues"].append({
                    "seg": s["ref"], "mode": "mentioned",
                    "summary": f"{{{{me}}}}谈及{{{{{r['short']}}}}}：{s['summary'] or s['title']}",
                    "attributes": {}, "relation_signal": sig, "quotes": [],
                    "co_persons": [], "peer_relations": [], "weight": 0.65, "milestone": False,
                })
    return {"actors": list(by_key.values())}


EXTRACT = PromptSpec(name="social_graph.extract", stage="social_graph.extract", system=EXTRACT_SYSTEM,
                     render=_render_extract, parse=_parse_extract, mock=_mock_extract,
                     temperature=0.1, max_tokens=8192)


WRITE_SYSTEM = ("""【角色社交记忆书写】
你是用户（{{me}}）人生的旁观者。现在请根据按时间积累下来的全部真实线索与重点现场记录，为 {{me}} 社交图谱里的角色 <<TARGET>> 写一份立得住的社交记忆。
这份记忆不是干巴巴的通讯录词条，也不是脱离事实的性格算命，而是帮读者一眼看懂：<<TARGET>> 是谁、平时是什么行事脾性、他在 {{me}} 的生活或工作里占什么位置、两人关系经历过什么起伏、现在处成什么样。

<<OBSERVER>>

【如何理解一段人际关系（社会关系理论支撑）】
动笔前，按下面三个层次把零散线索串起来想清楚：

[1. 判断连带性质与圈层位置（Granovetter 连带强度 × Dunbar 社交圈层）]
社会学家 Mark Granovetter 指出，衡量两个人关系的强弱要看四个维度：相处与互动投入的时间、情感卷入程度、交心与自我披露深度、以及双向互惠支持；Robin Dunbar 的社交圈层理论进一步把人的社交网从内向外分成不同亲疏圈层。注意不要把“工作上天天开会同步进度”直接等同于“情感亲密”——高频但只谈公事的同事属于熟识协作的功能性连带，能够私下交心、彼此兜底的才是强情感连带：
 - core（核心至亲层）：至亲家人、伴侣、生死之交。有长期深度的情感羁绊、高度互信与无条件托底；
 - close（密切支持层）：常联系的好友、高度默契且有私交信任的核心搭档、对 {{me}} 影响极深的关键人物；
 - familiar（熟识活跃层）：日常共事的同事、普通朋友、经常见面但主要围绕具体事务往来的熟人；
 - distant（外围弱连带层）：偶有交集的外部合作方、早已疏远的旧识、纯礼节或纯事务往来的人。

[2. 还原关系的动态演进与张力（Knapp & Levinger 关系阶段理论）]
人际关系不是贴上去就不动的死标签，而是随具体事件不断演进的过程（相识建立 → 磨合走近 → 分歧失衡 → 修复缓和或冷淡疏远）：
 - 按时间先后看线索：早期的摩擦或抱怨，如果后面出现了主动示好、聚会破冰、把话聊开，当前状态（relation_status）就要如实落到最新的缓和状态上，同时在 dynamics 里把“先因什么闹僵、后来怎么和好”的脉络讲出来；
 - 留意 {{me}} 在这段关系里的真实处境与心口不一：比如当面在工作群里沉默接活、私下对助手爆粗口吐槽老板，这种“表面服从、私下积怨”的张力正是这段上下级关系最真实的写照。

[3. 放进关系网里看三元连接（Heider 平衡理论）]
如果输入里给出了 <<TARGET>> 和其他人物的关系边（比如他是某位好友的伴侣、或和另一位同事同属一个项目组），顺带交代清楚这种共同连接是怎么把他和 {{me}} 串到一起的。

【确信度与书写分寸】
1. 措辞的确信度要和证据厚度匹配：多条线索交叉印证、或 {{me}} 亲口明说的事，平实肯定地写；只从一两句对话看出苗头的性格或态度，用“看得出”“在 {{me}} 看来”“似乎”留好分寸；线索里完全没提过的背景（比如没提过学历、外貌或早年经历）直接留空，不要写“材料未提及”。
2. 人物代号铁律：所有输出文本里，用户本人一律写 {{me}}，当前角色一律写 <<TARGET>>，其他已知角色写各自短代号（如 {{P2}}），绝不直接写人名，也不要写“该用户”“主人公”。
3. 共同经历（shared_experiences）：按时间从早到晚挑出 <<TARGET>> 和 {{me}} 之间最有代表性的共同经历或关键互动（最多 8 条），每条指明引用的线索编号 refs（如 ["x1", "x2"]）。

<<TASTE>>

【输出】只输出一个 JSON 对象，不要输出其他内容：
{
  "tie_strength": "core|close|familiar|distant",
  "relation_status": "当前关系状态短语（20字以内，准确反映最新状态，如 生日聚会解开误会后和好 / 工作频繁施压引发强烈不满）",
  "identity": "客观身份、职业分工或圈层定位，一两句话",
  "traits": "从言行细节看出的行事风格、脾性或偏好；证据不足时给空串",
  "dynamics": "与{{me}}的相处模式、双方态度及关系随时间的演变脉络",
  "narrative": "把他是谁、行事特点、与{{me}}的关系来龙去脉和现状自然融成一段耐读的白描正文",
  "shared_experiences": [
    {"text": "具体某次一起经历的事或关键互动一句话", "refs": ["x1"], "milestone": true}
  ]
}""".replace("<<OBSERVER>>", OBSERVER).replace("<<TASTE>>", "\n\n".join([FIDELITY, TASTE])))


def _render_write(p: dict[str, Any]) -> str:
    parts = [
        f"目标角色：{p['target']}（当前记录的关系：{p.get('relation_to_user') or '待归纳'}）",
        "【人物表】\n" + (p.get("persons") or ""),
    ]
    if p.get("peer_edges"):
        parts.append("【与其他人物的已知关系】\n" + "\n".join(f"- {x}" for x in p["peer_edges"]))
    lines = []
    for x in p.get("clues") or []:
        extra = []
        if x.get("relation_signal"):
            extra.append(f"关系信号：{x['relation_signal']}")
        if x.get("attributes"):
            extra.append("属性：" + "，".join(f"{k}={v}" for k, v in x["attributes"].items()))
        if x.get("quotes"):
            extra.append("原话：" + " / ".join(f"「{q}」" for q in x["quotes"]))
        tail = ("（" + "；".join(extra) + "）") if extra else ""
        lines.append(f"- [{x['ref']}] {x['day']}（{x['mode']}，权重 {x['weight']}）{x['summary']}{tail}")
    parts.append("【全部历史线索（按时间排列）】\n" + "\n".join(lines))
    if p.get("raw_segments"):
        raw = [f"[{s['seg_ref']}] {s['day']} {s['time']}《{s['title']}》\n{s['text']}" for s in p["raw_segments"]]
        parts.append("【重点片段原文】\n\n" + "\n\n".join(raw))
    return "\n\n".join(parts)


def _parse_write(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    narrative = str(out.get("narrative") or "").strip()
    if not narrative:
        raise ValueError("缺少 narrative")
    tie = str(out.get("tie_strength") or "familiar").strip().lower()
    if tie not in tuple(TieStrength):
        tie = TieStrength.FAMILIAR.value
    valid_refs = {x["ref"] for x in p.get("clues") or []}
    shared = []
    for item in out.get("shared_experiences") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        refs = [r for r in (item.get("refs") or []) if r in valid_refs]
        if text and refs:
            shared.append({"text": text[:300], "refs": refs, "milestone": bool(item.get("milestone", False))})
    return {
        "tie_strength": tie,
        "relation_status": str(out.get("relation_status") or "正常往来").strip()[:60],
        "identity": str(out.get("identity") or "").strip()[:400],
        "traits": str(out.get("traits") or "").strip()[:1000],
        "dynamics": str(out.get("dynamics") or "").strip()[:1500],
        "narrative": narrative[:3000],
        "shared_experiences": shared[:10],
    }


def _mock_write(p: dict[str, Any]) -> dict[str, Any]:
    target = p["target"]
    rel = p.get("relation_to_user") or "熟识的人"
    clues = p.get("clues") or []
    signals = [c["relation_signal"] for c in clues if c.get("relation_signal")]
    status = signals[-1] if signals else "日常往来"
    tie = "close" if any(w in rel for w in ("好朋友", "好友", "发小", "闺蜜", "室友")) else (
        "core" if any(w in rel for w in ("妈", "爸", "老婆", "老公", "伴侣")) else "familiar")
    summaries = "；".join(c["summary"] for c in clues[-3:])
    shared = [{"text": c["summary"], "refs": [c["ref"]], "milestone": bool(c.get("milestone"))} for c in clues[:5]]
    return {
        "tie_strength": tie,
        "relation_status": status,
        "identity": f"{target}是{{{{me}}}}的{rel}。",
        "traits": "",
        "dynamics": f"{target}与{{{{me}}}}作为{rel}保持互动，当前状态：{status}。",
        "narrative": f"{target}是{{{{me}}}}的{rel}（当前状态：{status}）。近期记录：{summaries}。",
        "shared_experiences": shared,
    }


def write_spec(target_token: str) -> PromptSpec:
    return PromptSpec(
        name="social_graph.write", stage="social_graph.write",
        system=WRITE_SYSTEM.replace("<<TARGET>>", target_token),
        render=_render_write, parse=_parse_write, mock=_mock_write,
        temperature=0.3, max_tokens=8192,
    )


EDIT_SOCIAL = edit_spec("social_graph.write", TASTE)


TIDY_SYSTEM = """【社交图谱角色查重与声纹节点合流】
你在帮用户整理社交图谱里的角色列表，找出因为语音转写同音字、简称外号、前后分批提到、或“声纹/说话人补标节点与对话提取角色分头创建”而形成的同一个人。

【判断标准：有据合流，绝不串人】
1. 场景一：两个都有身份关系/概述的节点查重
   - 必须同时满足：① 称呼能对上（读音相同/相近，如“子涵 / 梓涵”，或本名与日常简称/外号）；② 身份关系、圈层与做事背景吻合且无任何互斥（一个是家人、一个是同事，哪怕同名也绝不是同一个人）。
2. 场景二：刚补标姓名的“声纹/说话人空壳节点”与同名角色合流（高频重点场景）
   - 录音转写中常见这种情况：声纹服务先为未知声音注册了一个仅有声纹样本/发言归属的节点，用户事后听音把它补标成了“张三”（此时该节点显示【纯样本/说话人补标节点】，尚无关系和概述）；与此同时，对话文本里提到了“张三”，已建有带关系和概述的角色。
   - 只要称呼相同或同音，且满足下列任一条件即可果断合并：① 两者有“同场对话共现”记录（同一段录音里既作为说话人出现、又在对白中被提起，这是同一人的强证据）；或 ② 整个候选列表中没有第二个不同身份的同名/同音角色造成歧义。
   - 若列表中同时存在两个不同圈层的同名角色（如“同事张三”和“表哥张三”），且声纹空壳节点没有任何同场共现证据指向其中哪一个，则保持不合并，留给用户手动指定。
3. 场景三：误把用户本人（{{me}}）当成外部角色建了档的自然愈合（重点常见场景）
   - 典型成因：在用户本人尚未登记姓名时，随身录音录下了周围同事在 {{me}} 未发言、暂离席或开会时提起/直呼用户的名字或花名（例如同事说“林默不在吧，一切以林默为准”“得看林默的意见”）。前期提取器因不知 {{me}} 叫什么，会把该名字误建成一个 `source=memory` 的“同事/老板/负责人”节点，写卡器甚至会顺着误会写出“他是 {{me}} 公司里的老板/同事、两人暂无直接往来”这类看似第三方的概述！
   - 判定准则（同名默认归并本人，除非有硬性异人铁证）：现实同一工作/社交圈里出现与用户完全同名（或同音花名）的另一位独立人物极其罕见。因此，当输入给出了【用户本人 {{me}}】的名字/别名，且待核对列表里存在同名或同音的 `source != user` 角色时，**切勿被旧概述里“是 {{me}} 的同事/上级、两人无直接往来”这类误建期的脑补措辞误导**——默认应判定它就是之前误建的 {{me}} 本人，输出 `{"drop": "{{P2}}", "into": "{{me}}", "reason": "..."}` 将其合回 {{me}}！
   - 唯一不合并的例外：只有当线索原文明确证明“现实中确实存在另一个与 {{me}} 重名的独立他人”（例如对白里明确区分“大张和小张两个同名的人”，或关系明确为完全不同代际的家属长辈且与 {{me}} 毫无混淆可能）时，才保留不合并。
4. 合并方向（drop → into）与保护铁律：
   - 两个各自拥有独立关系或背景概述的 `source=user` 角色绝不合并；
   - 与 {{me}} 合流时，只能把 `source != user` 的误建节点作为 `drop` 并进 `"{{me}}"`（`into`）；
   - `source=memory / imported / inferred` 与 `source=user` 合并时，必须把非 `user` 节点作为 `drop` 并进 `user`（`into`），以保留用户确认的节点及其声纹样本；
   - 如果一方是有关系背景的 `source=user` 角色、另一方是尚无关系背景的【纯样本/说话人补标节点】，把纯样本壳作为 `drop` 并进信息完整的 `user` 角色（`into`），样本会自动迁移过去；
   - 如果两边都是 `memory`，保留名字更准确、信息更完整的一方作为 `into`。

只输出一个 JSON 对象：
{"merges": [{"drop": "{{P2}}", "into": "{{P1}} 或 {{me}}", "reason": "简短说明为什么确定是同一个人"}]}"""


def _render_tidy(p: dict[str, Any]) -> str:
    blocks = []
    me = p.get("me") or {}
    if me.get("name") or me.get("aliases"):
        me_line = f"名字：{me.get('name') or '无'}；别名/同音词：{','.join(me.get('aliases') or []) or '无'}"
        if me.get("summary"):
            me_line += f"；本人背景：{me['summary']}"
        blocks.append(f"【用户本人 {{{{me}}}}】\n- {me_line}")
    lines = []
    for x in p.get("candidates") or []:
        smp = ",".join(f"{k}={v}" for k, v in (x.get("samples") or {}).items()) or "无"
        shell_tag = "【纯样本/说话人补标节点】" if x.get("sample_shell") else ""
        co_txt = f"；同场对话共现：{','.join(x['co_peers'])}" if x.get("co_peers") else ""
        qt_txt = f"；原始线索摘录：{x['raw_clue']}" if x.get("raw_clue") else ""
        lines.append(
            f"- {x['tok']}（来源：{x['source']}，样本：{smp}，线索：{x.get('clue_count', 0)} 条）{shell_tag}"
            f"名字：{x['name'] or '无'}；别名：{','.join(x['aliases']) or '无'}；"
            f"关系：{x['relation'] or '无'}；概述：{x['summary'] or '无'}{qt_txt}{co_txt}"
        )
    blocks.append("【待核对的角色列表】\n" + ("\n".join(lines) or "（无）"))
    return "\n\n".join(blocks)


def _parse_tidy(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    rows = out.get("merges")
    if not isinstance(rows, list):
        raise ValueError("缺少 merges")
    valid = {x["short"]: x for x in p.get("candidates") or []}
    me_info = p.get("me") or {}
    has_me = bool(me_info.get("name") or me_info.get("aliases"))
    merges = []
    used: set[str] = set()
    for r in rows:
        if not isinstance(r, dict):
            continue
        drop, into = _code(r.get("drop")), _code(r.get("into"))
        if not drop or not into or drop == into:
            continue
        if has_me and (into == "me" or drop == "me"):
            if drop == "me":
                drop, into = into, "me"
            if drop not in valid or drop in used or valid[drop]["source"] == "user":
                continue
            used.add(drop)
            merges.append({"drop": drop, "into": "me", "reason": str(r.get("reason") or "")[:200]})
            continue
        if drop not in valid or into not in valid:
            continue
        if drop in used or into in used:
            continue
        d_cand, i_cand = valid[drop], valid[into]
        # 两个各有独立关系背景的 user 角色绝不自动合并；若模型把方向写反，自动纠正为保留非空壳的 user
        if d_cand["source"] == "user" and not d_cand.get("sample_shell"):
            if i_cand["source"] != "user" or i_cand.get("sample_shell"):
                drop, into = into, drop
            else:
                continue
        used.update({drop, into})
        merges.append({"drop": drop, "into": into, "reason": str(r.get("reason") or "")[:200]})
    return {"merges": merges}


def _mock_tidy(p: dict[str, Any]) -> dict[str, Any]:
    cands = p.get("candidates") or []
    me_info = p.get("me") or {}
    me_names = [x for x in [me_info.get("name"), *(me_info.get("aliases") or [])] if x]
    merges = []
    used: set[str] = set()
    if me_names:
        for c in cands:
            if c["short"] in used or c["source"] == "user":
                continue
            c_names = [x for x in [c.get("name"), *(c.get("aliases") or [])] if x]
            if any(cn in me_names or sounds_like(cn, me_names) for cn in c_names):
                used.add(c["short"])
                merges.append({"drop": c["short"], "into": "me", "reason": "与用户本人姓名/读音一致，归并回本人"})
    for i, a in enumerate(cands):
        for b in cands[i + 1:]:
            if a["short"] in used or b["short"] in used:
                continue
            if not (a.get("name") and b.get("name") and sounds_like(a["name"], [b["name"]])):
                continue
            if relations_conflict(a.get("relation"), b.get("relation")):
                continue
            # 两个各有独立关系背景的 user 角色不合并
            a_rich_user = a["source"] == "user" and not a.get("sample_shell")
            b_rich_user = b["source"] == "user" and not b.get("sample_shell")
            if a_rich_user and b_rich_user:
                continue
            # 若存在多个不同身份的同名候选，纯样本壳只在有同场共现时才合并
            others_same = [
                x for x in cands
                if x["short"] not in (a["short"], b["short"]) and x.get("name") and sounds_like(a["name"], [x["name"]])
                and not x.get("sample_shell")
            ]
            if others_same and (a.get("sample_shell") or b.get("sample_shell")):
                co_ok = b["tok"] in (a.get("co_peers") or []) or a["tok"] in (b.get("co_peers") or [])
                if not co_ok:
                    continue
            if b["source"] != "user":
                into, drop = a, b
            elif a["source"] != "user":
                into, drop = b, a
            elif b.get("sample_shell"):
                into, drop = a, b
            else:
                into, drop = b, a
            used.update({into["short"], drop["short"]})
            merges.append({"drop": drop["short"], "into": into["short"], "reason": "同音/声纹补标合流"})
    return {"merges": merges}


TIDY = PromptSpec(name="social_graph.tidy", stage="social_graph.tidy", system=TIDY_SYSTEM,
                  render=_render_tidy, parse=_parse_tidy, mock=_mock_tidy,
                  temperature=0.0, max_tokens=2048)


PLAN_SYSTEM = """【社交图谱检索规划】
根据当前的问题、最近几轮对话和用户的人物简表，拆出这次要在社交图谱里重点找谁、找哪类关系、搜什么内容。
- 如果问题里用了代称、外号或同音错字，对照人物简表把对应角色的真实名字也放进 person_names；
- 如果问题问的是某一类人（如“我老板是谁”“最近和哪些同事走得近”“家里人”），把关系词放进 relation_terms；
- keywords 放 1–3 个用来做向量语义搜索的短句（比如具体事情、职业特点、关系状态）。

只输出一个 JSON 对象：
{
  "person_names": ["指向的人物名字，没有给 []"],
  "relation_terms": ["涉及的关系词，如 老板、朋友、同事、家人，没有给 []"],
  "keywords": ["用于语义检索的 1–3 个短句或关键词"]
}"""


def _render_plan(p: dict[str, Any]) -> str:
    roster = "\n".join(f"- {x['name']}（关系：{x['relation'] or '未标'}；{x['description'] or ''}）"
                       for x in p.get("persons") or [])
    conv = "\n".join(f"{r}: {t}" for r, t in p.get("conversation") or [])
    parts = [f"问题：{p['query']}"]
    if conv:
        parts.append(f"最近对话：\n{conv}")
    if roster:
        parts.append(f"已知人物简表：\n{roster}")
    return "\n\n".join(parts)


def _parse_plan(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    names = [str(x).strip() for x in (out.get("person_names") or []) if str(x or "").strip()][:10]
    rels = [str(x).strip() for x in (out.get("relation_terms") or []) if str(x or "").strip()][:10]
    kws = [str(x).strip() for x in (out.get("keywords") or []) if str(x or "").strip()][:5]
    return {"person_names": names, "relation_terms": rels, "keywords": kws or [p["query"]]}


def _mock_plan(p: dict[str, Any]) -> dict[str, Any]:
    q = p.get("query") or ""
    names = [x["name"] for x in p.get("persons") or [] if x.get("name") and x["name"] in q]
    rels = [w for w in ("老板", "上级", "领导", "朋友", "好朋友", "同事", "室友", "妈妈", "爸爸", "老婆", "老公") if w in q]
    return {"person_names": names, "relation_terms": rels, "keywords": [q]}


PLAN = PromptSpec(name="social_graph.plan", stage="social_graph.plan", system=PLAN_SYSTEM,
                  render=_render_plan, parse=_parse_plan, mock=_mock_plan,
                  temperature=0.0, max_tokens=1024)

STAGES = (EXTRACT.stage, "social_graph.write", TIDY.stage, PLAN.stage)
