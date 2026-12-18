"""Bounded recognizer for labels explicitly printed beside a specimen ID.

This is not a controlled vocabulary or an ontology: a new modifier can be
accepted, but a term never substitutes for the report's specimen evidence.
"""
from __future__ import annotations

import re

# Generic Chinese object heads, not a list of report-specific labels.
OBJECT_HEADS = (
    "塑像", "人像", "神像", "头像", "面具", "面罩", "饰件", "形饰", "纹饰",
    "器盖", "器座", "支圈", "圈足", "垫饼", "盏托", "匣钵", "豆柄", "器柄",
    "口沿", "盖钮", "残片", "陶片", "石核", "石叶", "石片", "刮削器", "砍砸器",
    "研磨器", "网坠", "带钩", "手镯", "指环", "耳环", "海贝", "骨笄",
    "形器", "斧坯", "璧坯", "器足", "容器", "建筑构件", "瓦当", "印章",
    *"碗盘碟杯盏罐壶瓶盒炉灯钵盆鼎瓮缸尊罍鬲甗豆盉簋盂钫甑甕釜灶卣爵觚斝",
    *"斧锛凿刀剑镞矛戈钺锥针铲锤砚杵管珠环璧琮璋璜瑗圭玦镯贝铃磬瓦砖龟",
    *"盖足柄座勺觯觥", "管状饰", "铜泡", "金泡", "银泡",
)
HEADS = tuple(sorted(set(OBJECT_HEADS), key=lambda term: (-len(term), term)))
BASIC = frozenset((*HEADS, "高足杯", "鸟食罐", "梅瓶", "玉壶春瓶"))
CJK = r"[\u3400-\u9fff]"
TYPE_PREFIX = re.compile(r"^[A-Z][a-z]?\s*(?:[IVXLCDMⅠ-Ⅻ0-9]+\s*)?(?:型|式)\s*(?:[IVXLCDMⅠ-Ⅻ0-9]+\s*式\s*)?")
GLAZE_PREFIX = re.compile(r"^(?:白釉黑花|青白釉|卵白釉|青花|青釉|黑釉|白釉|灰青釉|酱釉|釉下彩)")
BAD = re.compile(r"例如|类似|可能|疑似|比较|相比|其他|未见|不见|不详|未知|编号|标本|遗物|"
                 r"器物|出土|发现|采集|推测|共计|分别|包括|可分|可辨|制作|位置|成分|尺寸|参见|"
                 r"图[版一二三四五六七八九十]|见图|有别于|残高|口径|样品")
UNINFORMATIVE = frozenset(("器", "容器", "形器", "残片", "纹饰", "构件"))


def printed_type(label: str) -> tuple[int, int] | None:
    """Return the literal Chinese type span, excluding type codes and glazes."""
    start = len(label) - len(label.lstrip())
    end = len(label.rstrip())
    label = label[start:end]
    if m := TYPE_PREFIX.match(label):
        start += m.end()
        label = label[m.end():]
    if m := GLAZE_PREFIX.match(label):
        start += m.end()
        label = label[m.end():]
    label = re.sub(r"\s+", "", label)
    if not re.fullmatch(CJK + r"{1,30}", label) or BAD.search(label) or label in UNINFORMATIVE:
        return None
    if not label.endswith(HEADS):
        return None
    return start, end


MATERIAL_PREFIX = re.compile(r"^(?:青铜|陶|瓷|铜|铁|金|银|石|玉|骨|木|蚌)")


def is_generic_for(broad: str, narrow: str) -> bool:
    """Do not erase conflicting fine types merely because their endings agree."""
    if broad == narrow:
        return False
    if MATERIAL_PREFIX.sub("", narrow, count=1) == broad:
        return True
    return broad in BASIC and narrow.endswith(broad)
