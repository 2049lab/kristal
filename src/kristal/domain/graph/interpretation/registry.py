"""登记了哪几项解读（concepts §8.8）：加一项 = 写一个 InterpretationPiece 子类，加在这里。顺序就是对外的顺序。"""

from __future__ import annotations

from .base import InterpretationPiece
from .growth import Growth
from .letter import Letter
from .parallel import Parallel

PIECES: tuple[InterpretationPiece, ...] = (Growth(), Parallel(), Letter())
KEYS = tuple(p.key for p in PIECES)
STAGES = tuple(p.stage for p in PIECES)
