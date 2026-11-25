"""身份比对、外貌声音描述的提示词（concepts §8.4）。

输入是内容数组（文字 + 音频 / 图片 / 视频的签名 URL），模型只看短代号（P1、P2）；输出 JSON。
mock 是确定性的：按调用方给的名字线索匹配，单测不依赖外部服务。
"""

from __future__ import annotations

from typing import Any

from ..ports import PromptSpec
from ..writing import PLAIN
from .persons import HIGH_CONFIDENCE

MARGIN = 0.25   # 最像的比第二像的至少高这么多，才可能是高档【初值】
CONTEXT_ONLY_MAX = 0.75   # 候选人没有样本、只靠人设和上下文认出时的置信度上限（中档）【初值】


def media_part(m: dict[str, Any]) -> dict[str, Any]:
    """一段媒体 → OpenAI 兼容的内容块。音频用 input_audio（data 填 URL），图片 image_url，视频 video_url。"""
    if m["media"] == "audio":
        return {"type": "input_audio", "input_audio": {"data": m["url"], "format": m.get("format") or "wav"}}
    if m["media"] == "video":
        return {"type": "video_url", "video_url": {"url": m["url"]}}
    return {"type": "image_url", "image_url": {"url": m["url"]}}


def text(t: str) -> dict[str, Any]:
    return {"type": "text", "text": t}


# ---------------- 身份比对 ----------------

IDENTIFY_SYSTEM = """你要从一段录音、一张照片或一段视频中，结合语境、上下文和原始素材，判断其中的各个角色，区分他们是我们已经认识并记录过的哪一个角色，还是没见过的新角色。

注意: 认错角色比认不出角色要糟：认错角色时，对应人说的话会记到错误角色身上，直接影响后续的场景分析，容易让其产生误判；认不出角色时，对应人说的话会记到“未知角色”身上，相比只是会缺失信息。所以当你拿不准时就判成 new (但是这不意味着你就可以通过new来规避`判断`这件事，认对角色是你应该做对的 收益很大的事情)。

【判断角色的参考证据】
1. 声音、长相（最重要）。声音听音色、音高、口音、语速、说话习惯；长相看五官、发型、身形...
2. 依靠角色表辅助判断。人物表里已经写明了每个人的身份、和用户的关系、平时通常做什么、说话风格等特征... 依靠角色表、场景和上下文进行判断。
3. 素材中的背景、语境、上下文。例如别人对他的称呼，他怎么介绍自己，他在接谁的话。
4. 一些基础常识和推断: 比如经常布置任务的多半是上级，经常交流工作细节的多半是同事，在叮嘱吃饭穿衣的多半是家人。

【具体怎么判断】
- 声音或长相明显不是同一个人（男女不同、音高差很多、口音完全不一样）：另外两样就算匹配，也不能确定是对应角色。
- 综合所有素材进行多方位的角色判定。
- 声音像，但是说的内容和他的身份或画像对不上（同事的声音，说的却是家里的事、用的是长辈的口气）：把置信度降下来，在理由里写清楚。
- 像已记录的角色 但是已记录的角色样本不充分：置信度最多 0.75。
- 调用方给的名字、别人对他的称呼可能是听错的（转写错误、重名）：和声音冲突时，以声音为准。
- 说话人分离可能把同一个人拆成了几个待识别的人。几个待识别的人声音都和同一个已认识的人高度一致、说的话也都对得上，
  可以都判给他，各自给各自的置信度；只是有点像的，不要因为已经有人判给了他就跟着归过去，照样写 new。
- 每个待识别的人都要和每个已认识的人比一遍，给出最像的和第二像的。两个都像，说明分不清，置信度不能高。

【置信度】
- 0.9 以上：声音或长相和样本高度一致，和其他人明显不同，另外两样也不冲突。
- 0.6–0.8：像，但证据不够，或者有一处对不上。
- 0.5 以下：当作认不出，写 new。

【理由】一句话，按“声音：…；身份：…；线索：…”写，哪一样没有就写“无”。
只输出一个 JSON 对象，不要输出别的。"""


def person_blocks(table: str) -> dict[str, str]:
    """人物表 → {代号: 这个人的整段（身份那一行 + 画像的几行）}。"""
    out: dict[str, str] = {}
    cur = None
    for ln in (table or "").splitlines():
        if ln.startswith("- "):
            cur = ln.split("：", 1)[0].removeprefix("- ").strip()
            out[cur] = ln
        elif cur is not None and ln.strip():
            out[cur] += "\n" + ln
    return out


def lines_of(transcript: str, key: str, limit: int = 8) -> list[str]:
    """转写里这个对象自己说的话（行格式 `[mm:ss] key：话`）。"""
    out = []
    for ln in (transcript or "").splitlines():
        head, sep, said = ln.partition("：")
        if sep and head.rsplit(" ", 1)[-1] == key and said.strip():
            out.append(ln)
    return out[:limit]


def _identify_render(p: dict[str, Any]) -> list[dict[str, Any]]:
    # 每个已认识的人：身份和人设紧跟着他自己的样本（分开放时模型容易把样本对错人）
    blocks = person_blocks(p.get("persons") or "")
    parts: list[dict[str, Any]] = [text("【已经认识的人】每个人是谁，后面紧跟着他自己的样本")]
    for c in p.get("candidates") or []:
        tok = f"{{{{{c['code']}}}}}"
        parts.append(text(blocks.get(tok, f"- {tok}：身份未知")))
        for i, m in enumerate(c.get("clips") or [], 1):
            parts += [text(f"{tok} 的样本 {i}（{'声音' if m['media'] == 'audio' else '画面'}）："), media_part(m)]
        if not c.get("clips"):
            parts.append(text(f"（{tok} 还没有样本，只能看身份和线索，置信度最多 0.75）"))
    others = [b for t, b in blocks.items() if t not in {f"{{{{{c['code']}}}}}" for c in p.get("candidates") or []}]
    if others:
        parts.append(text("【人物表里的其他人】（只是背景，不在这次的候选里）\n" + "\n".join(others)))
    mat = p.get("material") or {}
    if mat.get("media") or mat.get("transcript") or mat.get("caption"):
        parts.append(text("【整段素材】（看线索：谁叫谁什么、谁在说什么、谁接着谁的话）"))
        if mat.get("caption"):
            parts.append(text(f"说明：{mat['caption']}"))
        if mat.get("media"):
            parts.append(media_part(mat["media"]))
        if mat.get("transcript"):
            parts.append(text("转写（说话人是待识别对象的标识）：\n" + mat["transcript"][:12000]))
    parts.append(text("【待识别的人】"))
    for s in p["subjects"]:
        kind = {"voice": "声音", "face": "人脸", "body": "身形"}.get(s["modality"], s["modality"])
        head = f"{s['key']}（{kind}）" + (f"，调用方给的名字线索：{s['hint_name']}" if s.get("hint_name") else "")
        said = lines_of(mat.get("transcript") or "", s["key"])
        parts.append(text(head + ("\n他在素材里说的话：\n" + "\n".join(said) if said else "") + "\n代表片段："))
        parts += [media_part(m) for m in s.get("clips") or []]
    keys = "、".join(s["key"] for s in p["subjects"])
    parts.append(text(
        f"请为每个待识别的人（{keys}）判断他是已认识的哪个人，还是一个新的人。输出：\n"
        '{"results": [{"key": "spk1", "person": "{{P1}} 或 new", "confidence": 0.0, '
        '"second": "第二像的人的代号或 new", "second_confidence": 0.0, "reason": "声音：…；身份：…；线索：…"}]}'))
    return parts


def _identify_parse(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    keys = [s["key"] for s in p["subjects"]]
    codes = {c["code"] for c in p.get("candidates") or []} | set(p.get("text_codes") or [])
    no_clips = {c["code"] for c in p.get("candidates") or [] if not c.get("clips")}
    rows = out.get("results")
    if not isinstance(rows, list):
        raise ValueError("缺少 results")
    got: dict[str, dict[str, Any]] = {}
    for r in rows:
        if not isinstance(r, dict) or r.get("key") not in keys:
            continue
        person = str(r.get("person") or "new").strip().removeprefix("{{").removesuffix("}}").strip()
        if person != "new" and person not in codes:
            person = "new"  # 模型写了不存在的代号：当作认不出
        try:
            conf = max(0.0, min(1.0, float(r.get("confidence", 0))))
        except (TypeError, ValueError):
            conf = 0.0
        try:
            second = max(0.0, min(1.0, float(r.get("second_confidence") or 0)))
        except (TypeError, ValueError):
            second = 0.0
        if person != "new" and conf - second < MARGIN:
            conf = min(conf, 0.7)   # 最像的和第二像的分不开：最多算中档（给代号不给名字），宁可不认也不认错
        if person != "new" and person in no_clips:
            conf = min(conf, CONTEXT_ONLY_MAX)   # 只靠人设和上下文认出的：最多中档
        got[r["key"]] = {"key": r["key"], "person": person, "confidence": conf,
                         "reason": str(r.get("reason") or "")[:200]}
    missing = [k for k in keys if k not in got]
    if missing:
        raise ValueError(f"这些对象没有结果：{missing}")
    # 几个对象判给同一个人（调用方的说话人分离把一个人拆开了，decisions/0014）：最像的那个照常；
    # 其余的要自己也达到高档才认成他，只是有点像的当作认不出
    best: dict[str, str] = {}
    for k in keys:
        who = got[k]["person"]
        if who != "new" and (who not in best or got[k]["confidence"] > got[best[who]]["confidence"]):
            best[who] = k
    for k in keys:
        r = got[k]
        if r["person"] != "new" and best[r["person"]] != k and r["confidence"] < HIGH_CONFIDENCE:
            got[k] = {**r, "person": "new", "confidence": min(r["confidence"], 0.4)}
    return {"results": [got[k] for k in keys]}


def _identify_mock(p: dict[str, Any]) -> dict[str, Any]:
    names = {c["name"]: c["code"] for c in p.get("candidates") or [] if c.get("name")}
    return {"results": [{"key": s["key"], "person": names.get(s.get("hint_name") or "", "new"),
                         "confidence": 0.9 if s.get("hint_name") in names else 0.3, "reason": "mock"}
                        for s in p["subjects"]]}


IDENTIFY = PromptSpec(name="person.identify", stage="person.identify", system=IDENTIFY_SYSTEM, render=_identify_render,
                      parse=_identify_parse, mock=_identify_mock, temperature=0.0, max_tokens=2048)


# ---------------- 复核：一个对象，逐个候选人打分 ----------------

VERIFY_SYSTEM = """你在复核一次`角色判定`的结果，目的是检查和纠错。你将获得一个待识别的人（他的片段、他说的话、素材的上下文），
和几个候选的角色（各自的样本和身份）进行角色判定任务；如果你拿不准就输出低置信分：注意认错比认不出糟得多。

给每个候选的角色分别打分，分值在 0 到 1 之间：
- voice：声音或长相和他的样本是不是同一个人。声音听音色、音高、口音、语速、说话习惯；长相看五官、发型、身形...
- fit：待识别的人说的话、做的事、别人对他的称呼，和这个候选人的身份、和用户的关系、平时的样子对不对得上。素材里看不出来就给 0.5。
- overall：综合起来是同一个人的可能性。
  声音或长相明显不是同一个人：overall 不超过 0.2，fit 再高也一样；
  几个人声音都像：看谁的 fit 高；
  声音像但 fit 很低（说的内容和他的身份明显对不上）：overall 往下压。
称呼和名字线索可能是转写听错的，和声音冲突时以声音为准。候选人的字母是随机排的，和答案无关；不要因为觉得谁“应该”在场就给高分。
只输出一个 JSON 对象，不要输出别的。"""


def _verify_render(p: dict[str, Any]) -> list[dict[str, Any]]:
    sub = p["subject"]
    parts: list[dict[str, Any]] = [text("【待识别的人】片段：")]
    parts += [media_part(m) for m in sub["clips"]]
    if sub.get("said"):
        parts.append(text("他在素材里说的话：\n" + "\n".join(sub["said"])))
    if p.get("context"):
        parts.append(text("素材的上下文（转写节选，说话人是调用方的标识）：\n" + p["context"][:3000]))
    parts.append(text("【候选的人】每个人是谁，后面是他的样本"))
    for c in p["candidates"]:
        parts.append(text(f"{c['code']}：{c.get('persona') or '身份未知'}"))
        parts += [media_part(m) for m in c["clips"]]
    codes = "、".join(c["code"] for c in p["candidates"])
    parts.append(text(f"给待识别的人和每个人（{codes}）打分，输出："
                      '{"scores": {"A": {"voice": 0.0, "fit": 0.0, "overall": 0.0}}, "reason": "一句话"}'))
    return parts


def _score(v: Any) -> float:
    if isinstance(v, dict):
        v = v.get("overall", 0)
    try:
        return max(0.0, min(1.0, float(v)))
    except (TypeError, ValueError):
        return 0.0


def _verify_parse(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    raw = out.get("scores")
    if not isinstance(raw, dict):
        raise ValueError("缺少 scores")
    scores = {c["code"]: _score(raw.get(c["code"], 0)) for c in p["candidates"]}
    return {"scores": scores, "reason": str(out.get("reason") or "")[:200]}


def _verify_mock(p: dict[str, Any]) -> dict[str, Any]:
    return {"scores": {c["code"]: {"voice": 0.9 if c.get("claimed") else 0.2, "fit": 0.5,
                                   "overall": 0.9 if c.get("claimed") else 0.2} for c in p["candidates"]},
            "reason": "mock"}


# 复核和比对用同一个模型阶段（person.identify），不用另配
VERIFY = PromptSpec(name="person.verify", stage="person.identify", system=VERIFY_SYSTEM, render=_verify_render,
                    parse=_verify_parse, mock=_verify_mock, temperature=0.0, max_tokens=768)


# ---------------- 外貌、声音特点 ----------------

DESCRIBE_SYSTEM = """请你根据几段声音和几张照片，写出一个人的外貌特点和声音特点。这两条信息将在之后的`角色判定`任务中被使用。

只写看得见、听得见，最能标识角色特征的信息。
- 外貌写发型、脸型、身形、五官里最显眼的地方、常有的表情和姿势。
- 声音写音色、音高、口音、语速和说话的习惯。音色可以说偏低、偏亮、有点沙。说话的习惯可以说句尾上扬、爱停顿、常带“嗯”。
衣服、背景、光线等易变的信息不用描述。具体的岁数不要写，但是可以推测年龄代，例如可以写“三十来岁”。
每条写一两句，越短越准越好。写到别人照着它能在人群里认出这个人、听声音能认出这个人，就够了。
没有照片，外貌给空字符串。没有声音，声音给空字符串。

""" + PLAIN + """
只输出一个 JSON 对象：{"appearance": "…", "voice_traits": "…"}"""


def _describe_render(p: dict[str, Any]) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = [text(f"这个人：{p.get('who') or '身份未知'}（只用来知道写的是谁，不要写进外貌和声音里）")]
    for m in p.get("clips") or []:
        parts += [text("声音：" if m["media"] == "audio" else "照片 / 画面："), media_part(m)]
    parts.append(text('输出 {"appearance": "…", "voice_traits": "…"}'))
    return parts


def _describe_parse(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    has_voice = any(m["media"] == "audio" for m in p.get("clips") or [])
    has_look = any(m["media"] != "audio" for m in p.get("clips") or [])
    return {"appearance": str(out.get("appearance") or "").strip()[:300] if has_look else "",
            "voice_traits": str(out.get("voice_traits") or "").strip()[:300] if has_voice else ""}


def _describe_mock(p: dict[str, Any]) -> dict[str, Any]:
    clips = p.get("clips") or []
    return {"appearance": "mock：短发" if any(m["media"] != "audio" for m in clips) else "",
            "voice_traits": "mock：语速偏快" if any(m["media"] == "audio" for m in clips) else ""}


DESCRIBE = PromptSpec(name="person.describe", stage="person.describe", system=DESCRIBE_SYSTEM, render=_describe_render,
                      parse=_describe_parse, mock=_describe_mock, temperature=0.3, max_tokens=1024)

STAGES = ("person.identify", "person.describe")
