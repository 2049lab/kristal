"""人物表（给模型看）和人物代号的编解码（concepts §6.6、concepts §6.6）。

- PersonDirectory 是给生产链路的只读端口：cards 取身份（名字、关系、描述、外貌、声音），profiles 按日期取画像快照。
  画像不是所有记忆类型都要：需要的类型在自己的 gather 里调 profiles，自己决定要哪些维度。
- PersonCodec 在所有调模型的地方共用（段的理解、叙事、上卷、规划、比对、画像）：
  存储里是长代号（共享存储下 p_ + 19 位随机串），**模型只看短代号 {{P1}}、{{P2}}**——省 token、不会抄错；
  映射只活在这一次调用里。用户本人一律写成 {{me}}，读取时渲染。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Iterable, Mapping, Protocol, Sequence

from .profile import BY_KEY, display

ME = "me"
OTHERS = "其他人"   # 没有身份的说话人在段里的统一标签：不是人物代号，不进人物表，可能是好几个人
CODE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
_SHORT = re.compile(r"^P\d+$")
# 转写里的泛称不是名字（“其他”“说话人1”“speaker 2”）：当作没有名字，模型才会按上下文给他起身份标签
_GENERIC_NAME = re.compile(r"^(其他|其他人|其他发言人|未知|未识别|陌生人|发言人\s*\d*|说话人\s*\d*|speaker\s*\d*|spk\s*\d*|"
                           r"unknown|other)$", re.IGNORECASE)


def real_name(name: str | None) -> str | None:
    return None if not name or _GENERIC_NAME.match(name.strip()) else name


_QUOTED = re.compile(r"(“[^”]*”|「[^」]*」|\"[^\"]*\")")


def token(code: str) -> str:
    return "{{" + code + "}}"


@dataclass(frozen=True)
class PersonCard:
    code: str                    # 人物代号（长代号）；用户本人是 me
    name: str | None = None      # 显示名（图谱里的名字，或调用方写入时给的显示名）
    description: str | None = None
    relation_to_user: str | None = None
    is_user: bool = False
    appearance: str | None = None
    voice_traits: str | None = None
    profile: Mapping[str, Any] = field(default_factory=dict)   # 画像：维度 → 内容（只在需要画像的地方带）
    aliases: tuple[str, ...] = ()
    spoken: str = ""             # 名字的读音提示（只在认人时给）：ASR 可能把名字听写错
    spoken_names: tuple[str, ...] = ()   # 名字常被听成的写法、英文名（按名字线索对人时和名字、别名一起比）

    def line(self, tok: str | None = None) -> str:
        tok = tok or token(ME if self.is_user else self.code)
        if self.is_user:
            bits = [b for b in (self.name and f"名字：{self.name}",
                                self.aliases and f"别名/称呼：{'、'.join(self.aliases)}",
                                self.description) if b]
            head = f"- {tok}：用户本人（故事的主角）" + (("；" + "；".join(bits)) if bits else "")
        else:
            bits = [b for b in (self.name and f"名字/称呼：{self.name}",
                                self.aliases and f"别名：{'、'.join(self.aliases)}",
                                self.relation_to_user and f"关系：{self.relation_to_user}",
                                self.description) if b]
            head = f"- {tok}：" + ("；".join(bits) if bits else "身份未知")
        extra = [b for b in (self.spoken and f"名字的读音：{self.spoken}（素材里的名字可能被听写错，按读音对）",
                             self.appearance and f"外貌：{self.appearance}",
                             self.voice_traits and f"声音：{self.voice_traits}") if b]
        if extra:
            head += "；" + "；".join(extra)
        if self.profile:
            head += "\n" + "\n".join(
                f"    · {BY_KEY[k].label if k in BY_KEY else k}：{display(v)}"
                for k, v in self.profile.items())
        return head


class PersonDirectory(Protocol):
    def cards(self, account_domain: str, user_id: str, codes: Iterable[str]) -> dict[str, PersonCard]: ...

    def profiles(self, account_domain: str, user_id: str, codes: Iterable[str], as_of: date,
                 dims: Sequence[str] | None = None) -> dict[str, dict[str, Any]]:
        """as_of 当天或之前最新的画像快照（只取要的维度的内容）；没有快照的人不返回。"""


class NoPersonDirectory:
    """没有人物服务时的空实现：只返回素材里自带的线索。"""

    def cards(self, account_domain: str, user_id: str, codes: Iterable[str]) -> dict[str, PersonCard]:
        return {}

    def profiles(self, account_domain: str, user_id: str, codes: Iterable[str], as_of: date,
                 dims: Sequence[str] | None = None) -> dict[str, dict[str, Any]]:
        return {}


class PersonCodec:
    """一次模型调用的人物表和长短代号映射。hints 是素材自带的线索（代号 → 显示名），directory 的结果优先。

    用法：先 encode 输入（素材正文、下级叙事、旧画像……，遇到的长代号都会分到短代号），再 table() 给人物表，
    最后 decode 模型输出（短代号 → 长代号，漏出来的名字 → 代号）。"""

    def __init__(self, codes: Iterable[str], hints: dict[str, str] | None = None,
                 directory: Mapping[str, PersonCard] | None = None):
        hints, directory = hints or {}, dict(directory or {})
        self._directory = directory
        self.cards: dict[str, PersonCard] = {ME: PersonCard(ME, is_user=True)}
        self._user_codes = {c for c, card in directory.items() if card.is_user}
        for card in directory.values():
            if card.is_user:  # 图谱里的本人：名字、别名、读音、画像并到 me 上
                self.cards[ME] = PersonCard(ME, card.name, card.description, None, True, card.appearance,
                                            card.voice_traits, card.profile, card.aliases, card.spoken, card.spoken_names)
                break
        self._short: dict[str, str] = {}     # 长代号 → P1
        self._long: dict[str, str] = {}      # P1 → 长代号
        self._hints = hints
        for c in dict.fromkeys(codes):
            self._add(c)

    def _add(self, code: str) -> str:
        if code == ME or code in self._user_codes:
            return ME
        if code not in self.cards:
            card = self._directory.get(code)
            self.cards[code] = card or PersonCard(code, name=real_name(self._hints.get(code)))
        if code not in self._short:
            short = f"P{len(self._short) + 1}"
            self._short[code], self._long[short] = short, code
        return self._short[code]

    # ---------- 给模型 ----------
    def short(self, code: str) -> str:
        """长代号 → 这次调用里的短代号（没见过的就分一个）。"""
        return self._add(code)

    def encode(self, text: str | None) -> str:
        if not text:
            return text or ""

        def sub(m: re.Match) -> str:
            c = m.group(1)
            if (_SHORT.match(c) or c.startswith("NEW_")) and c not in self._short:
                return "某人"
            return token(self._add(c))

        return CODE.sub(sub, text)

    def encode_obj(self, obj: Any) -> Any:
        """把输入（dict / list / 字符串，任意嵌套）里的长代号都换成短代号。"""
        if isinstance(obj, str):
            return self.encode(obj)
        if isinstance(obj, list):
            return [self.encode_obj(x) for x in obj]
        if isinstance(obj, tuple):
            return tuple(self.encode_obj(x) for x in obj)
        if isinstance(obj, dict):
            return {k: self.encode_obj(v) for k, v in obj.items()}
        return obj

    def table(self) -> str:
        # 画像里提到的人也用短代号：先编码画像（遇到新代号会进表，所以重复到不再有新人），再出表
        encoded: dict[str, PersonCard] = {}
        while True:
            pending = [c for c in self.cards if c not in encoded]
            if not pending:
                break
            for c in pending:
                card = self.cards[c]
                encoded[c] = replace(card, profile=self.encode_obj(dict(card.profile))) if card.profile else card
        lines = [encoded[ME].line(token(ME))]
        lines += [encoded[c].line(token(s)) for c, s in self._short.items()]
        return "\n".join(lines)

    # ---------- 模型输出 ----------
    def long(self, code: str) -> str | None:
        """模型写的代号 → 长代号：短代号按映射；本人 me；这次见过的长代号原样；其余 None。"""
        code = code.strip()
        if code == ME or code in self._user_codes:
            return ME
        if _SHORT.match(code):
            return self._long.get(code)
        return code if code in self._short else None

    def decode(self, text: str) -> str:
        """模型输出 → 存储用的模板：短代号换回长代号，本人统一成 me；这次没分配的代号换成“某人”；
        引号外漏出来的名字换回代号（原话里的名字是原文内容，保留）。"""
        if not text:
            return ""

        def fix(m: re.Match) -> str:
            code = self.long(m.group(1))
            return token(code) if code else "某人"

        text = CODE.sub(fix, text)
        variants = {}
        for code, card in self.cards.items():
            raw_names = [x for x in (card.name, *card.aliases) if x]
            if not raw_names:
                continue
            # 全称和括号拆开后的各部分（“罗梭(郑成钊)” → 罗梭、郑成钊）：模型常写简称或本人别名
            for rn in raw_names:
                for n in [rn, *re.split(r"[()\s]+", rn)]:
                    if len(n) >= 2:
                        variants.setdefault(n, code)
        names = sorted(variants.items(), key=lambda x: -len(x[0]))
        if not names:
            return text
        parts = _QUOTED.split(text)
        for i in range(0, len(parts), 2):  # 偶数位是引号外
            for name, code in names:
                parts[i] = parts[i].replace(name, token(code))
        return "".join(parts)

    @staticmethod
    def codes_in(text: str) -> list[str]:
        return list(dict.fromkeys(CODE.findall(text or "")))
