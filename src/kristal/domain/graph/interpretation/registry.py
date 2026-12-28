"""登记了哪几项解读（concepts §8.8）：加一项 = 写一个 InterpretationPiece 子类，加在这里。顺序就是对外的顺序。"""

from __future__ import annotations

from .base import InterpretationPiece
from .letter import Letter


def build_pieces(letter_first_min_hours: float = 0, letter_min_interval_hours: float = 0) -> tuple[InterpretationPiece, ...]:
    """按部署配置组装；默认不限制来信的频率。"""
    return (Letter(letter_first_min_hours, letter_min_interval_hours),)


PIECES = build_pieces()
KEYS = tuple(p.key for p in PIECES)
STAGES = tuple(p.stage for p in PIECES)
