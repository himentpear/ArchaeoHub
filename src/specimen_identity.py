"""Only typography is normalized here; this is not an OCR correction."""
from __future__ import annotations

import re


# Character-for-character replacement keeps evidence offsets valid.
_TYPOGRAPHY = str.maketrans({
    **{chr(cp): chr(cp - 0xFEE0) for lo, hi in (
        (0xFF10, 0xFF19), (0xFF21, 0xFF3A), (0xFF41, 0xFF5A)
    ) for cp in range(lo, hi + 1)},
    "：": ":", "∶": ":", "︰": ":", "﹕": ":",
    "－": "-", "﹣": "-",
})
_HSPACE = r"[^\S\r\n]"
# Generically: context code + circled layer + lettered register + specimen number.
# Neither site names nor a fixed list of register codes are used.
COMPOSITE_STEM = rf"[A-Z]{{1,5}}[0-9]{{1,9}}{_HSPACE}*[①-⑳]{_HSPACE}*[A-Z]{{1,5}}"
COMPOSITE_SPECIMEN = rf"{COMPOSITE_STEM}{_HSPACE}*:{_HSPACE}*[0-9]+(?:-[0-9]+)?(?![A-Za-z0-9①-⑳-])"
_COMPOSITE_FULL = re.compile(COMPOSITE_SPECIMEN)



def normalize_specimen_typography(text: str) -> str:
    return text.translate(_TYPOGRAPHY)


def specimen_identity_key(code: str) -> str:
    """Match format variants of a complete ID within one import only."""
    value = normalize_specimen_typography(code).strip()
    if _COMPOSITE_FULL.fullmatch(value):
        return re.sub(rf"{_HSPACE}+", "", value)
    return re.sub(rf"{_HSPACE}*:{_HSPACE}*", ":", value)
