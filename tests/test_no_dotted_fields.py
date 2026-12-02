"""字段名不用点（AGENTS.md §4）：给模型的提示词、对外的字段一律用下划线。模型会把带点的键当成路径写成嵌套对象，
调用方取字段也容易出错（实测：人生快照的 life_timeline.experience 6 次里 5 次被写成嵌套对象）。"""

import re

from kristal.domain.graph import identify_prompts as ip
from kristal.domain.graph import profile as prof
from kristal.domain.graph.profile_prompts import spec_for
from kristal.domain.memory.base import ProfileSubject
from kristal.domain.memory.types.life_timeline import event_prompts as ep
from kristal.domain.memory.types.life_timeline import prompts as lp
from kristal.domain.memory.types.social_graph import prompts as sp
from kristal.domain.memory.types.life_timeline.model import LifeTimelineModel
from kristal.domain.observation.understanding import UNDERSTAND

DOTTED = re.compile(r"(?<![A-Za-z0-9_/$\[])[a-z_]{2,}\.[a-z_]{2,}(?![A-Za-z0-9_(])")


def _systems():
    out = {"understand": UNDERSTAND.system, "revise": lp.REVISE_SYSTEM,
           "profile_user": spec_for(True).system, "social_write": sp.WRITE_SYSTEM}
    for level in ("day", "month", "year"):
        out[f"style_{level}"], out[f"write_{level}"] = lp._style_system(level), lp._write_system(level)
    for mod, tag in ((ep, "event"), (ip, "identify"), (sp, "social")):
        for n in dir(mod):
            v = getattr(mod, n)
            if isinstance(getattr(v, "system", None), str):
                out[f"{tag}.{n}"] = v.system
    return out


def test_prompts_have_no_dotted_field_names():
    bad = {k: sorted(set(DOTTED.findall(t))) for k, t in _systems().items() if DOTTED.findall(t)}
    assert not bad, f"提示词里有带点的字段名，改成下划线或“x 里的 y”：{bad}"


def test_profile_section_keys_use_underscore():
    for is_user in (True, False):
        for s in LifeTimelineModel().profile_sections(ProfileSubject("p_1", frozenset({"p_1"}), is_user)):
            key = prof.section_key("life_timeline", s.key)
            assert "." not in key and key.startswith("life_timeline_") and prof.is_section(key)
    assert not prof.is_section("core") and not prof.is_section("signs") and not prof.is_section(prof.META)
