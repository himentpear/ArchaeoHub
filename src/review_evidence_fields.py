"""Read traceable review fields from specimen IDs and printed source rows."""
from __future__ import annotations

import re
from collections import defaultdict

from src.alto.parser import AltoIngestor
from src.artifact_attributes import normalize_code
from src.caption_lines import HEADING, ordinal_spans


_TRENCH_LAYER = re.compile(r"(T[0-9]+(?:扩)?)([①-⑳]):[0-9]+(?:[-–—][0-9]+)?")
_DRAWING = re.compile(r"^\s*图(?!版)\s*([0-9]+(?:[.．][0-9]+)*)\s*(?![0-9.．])")
_ORDINAL_LIST = re.compile(r"[0-9]+(?:\s*[、,，]\s*[0-9]+)*")
_PROSE_DRAWING = re.compile(r"图(?!版)\s*([0-9]+(?:[.．][0-9]+)+)\s*[，,]\s*([0-9]+)(?=\s*(?:[；;）)。，,]|$))")
_PROSE_START = re.compile(r"^\s*标本")


def specimen_context(code):
    """Only parse trench/layer when the recorded identifier explicitly encodes both."""
    match = _TRENCH_LAYER.fullmatch(normalize_code(code))
    return {"探方": match[1], "层位": match[2]} if match else {}


def drawing_groups(text):
    """Pair ordered codes and ordinals only for exact, unique, equally sized lists."""
    for marker, end in ordinal_spans(text):
        raw = marker[1]
        if not _ORDINAL_LIST.fullmatch(raw):
            continue  # Do not expand ranges or borrow a missing ordinal.
        ordinals = re.findall(r"[0-9]+", raw)
        group = text[marker.end():end]
        codes = [normalize_code(span["text"]) for span in AltoIngestor.extract_protected_spans(group)
                 if span["type"] == "ARTIFACT_ID"]
        if len(codes) != len(ordinals) or len(set(codes)) != len(codes) or len(set(ordinals)) != len(ordinals):
            continue
        yield from zip(codes, ordinals)


def drawing_fields(code, rows):
    """Bind a line drawing to source rows, separately from similarly named photo plates."""
    target = normalize_code(code)
    bindings = defaultdict(list)
    active = None
    for index, row in enumerate(rows):
        text = row["text"]
        page = (row.get("manifest_id"), row.get("pdf"), row.get("printed"))
        if heading := _DRAWING.match(text):
            active = (heading[1].replace("．", "."), page, index, row)
            continue
        if HEADING.match(text):
            active = None
            continue
        if not active or index - active[2] > 2 or active[1] != page:
            active = None
            continue
        heading_row = active[3]
        if heading_row.get("xywh") and row.get("xywh"):
            x, y, w, h = heading_row["xywh"]
            left, top, width, height = row["xywh"]
            overlap = min(x + w, left + width) - max(x, left)
            if overlap < min(w, width) * 0.5 or top - y - h > 4 * max(h, height, 1):
                continue
        for found, ordinal in drawing_groups(text):
            if found == target:
                bindings[(active[0], ordinal, page)].append(row)
    if len(bindings) != 1:
        return {}
    (number, ordinal, (manifest_id, scan, printed)), sources = next(iter(bindings.items()))
    for i, row in enumerate(rows):
        if (not _PROSE_START.match(row["text"])
                or (manifest_id, scan, printed) != (row.get("manifest_id"), row.get("pdf"), row.get("printed"))
                or target not in {normalize_code(span["text"]) for span in
                                  AltoIngestor.extract_protected_spans(row["text"])
                                  if span["type"] == "ARTIFACT_ID"}):
            continue
        parts = [row["text"]]
        for following in rows[i + 1:i + 3]:
            if ((manifest_id, scan, printed) != (following.get("manifest_id"), following.get("pdf"), following.get("printed"))
                    or HEADING.match(following["text"]) or _PROSE_START.match(following["text"])):
                break
            parts.append(following["text"])
        if any(ref.replace("．", ".") == number and item != ordinal
               for ref, item in _PROSE_DRAWING.findall(" ".join(parts))):
            return {}
    return {"线图号": number, "线图分项": ordinal,
            "线图PDF物理页": str(scan) if scan else "",
            "线图印刷页": str(printed) if printed else "",
            "线图证据ID": sources[0].get("id", "")}

