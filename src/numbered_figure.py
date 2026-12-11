"""Match archaeological line drawings to independently read printed numerals."""

import io
import re
from collections import Counter

import cv2
import numpy as np
from PIL import Image, ImageOps

from src.alto.parser import AltoIngestor
from src.caption_lines import caption_rows, ordinal_spans, without_heading_number
from src.graphics.geometry import coverage

ENTRY_CODE = re.compile(r"^[^()（）]{1,55}[（(]([^（()）]+)[）)]\s*[；;]?$")
FIGURE_TITLE = re.compile(r"^\s*图\s*[一二三四五六七八九十百〇零0-9]+")


def caption_entries(text):
    entries = {}
    text = without_heading_number(text)
    for match,end in ordinal_spans(text):
        description = text[match.end():end].strip()
        code = ENTRY_CODE.match(description)
        if not code and not description:
            continue
        labels = list(map(int, re.findall(r"\d+", match[1])))
        if re.search(r"[~～—–-]", match[1]):
            if len(labels) != 2 or not 0 < labels[1] - labels[0] <= 30:
                continue
            labels = list(range(labels[0], labels[1] + 1))
        codes = []
        for part in re.split(r"[、,，]", code[1]) if code else ():
            part = ' '.join(part.split())
            full = AltoIngestor.extract_artifact_codes(part)
            if len(full) == 1 and full[0] == part:
                codes.append(part)
            elif codes and re.fullmatch(r"\d+(?:-\d+)?", part):
                codes.append(re.sub(r"\d+(?:-\d+)?$", part, codes[-1]))
            else:
                codes = []
                break
        for index, label in enumerate(labels):
            key = str(label)
            evidence = {"artifact_no": codes[index] if len(codes) == len(labels) else None,
                        "caption": text[match.start():end].strip().rstrip("；;")}
            entries[key] = evidence if key not in entries else {"artifact_no": None, "caption": None}
    return entries


def numbered_scope(lines, scope, page_size):
    x, y, width, height = scope
    page_width, page_height = page_size
    bottom = y + height
    gap = max(round(page_height * .035), 18)
    titles = [(box, text) for box, text in lines if FIGURE_TITLE.match(text)
              and box[1] > y + height * .5 and abs(box[1] - bottom) <= gap
              and x <= (box[0] + box[2]) / 2 <= x + width]
    if len(titles) != 1:
        return None
    title, title_text = titles[0]
    rows = [(box,text,None) for box,text in sorted(lines,key=lambda item:(item[0][1],item[0][0]))
            if title[1] < box[1] <= title[3]+2*gap]
    continuation = caption_rows(rows,x,x+width,title[3],initial_text=title_text)
    entries = caption_entries(' '.join([title_text,*[text for _,text,_ in continuation]]))
    if not entries:
        return None
    return {"title": title_text, "entries": entries,
            "bounds": [x, y, min(x + width, page_width), title[1]]}


def _rectangles(mask, origin):
    x, y = origin
    stats = cv2.connectedComponentsWithStats(mask, connectivity=8)[2][1:]
    return [(x + int(left), y + int(top), x + int(left + width), y + int(top + height), int(area))
            for left, top, width, height, area in stats]


def _center(box):
    return (box[0] + box[2]) / 2


def _union(boxes):
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _xywh(box):
    return [box[0], box[1], box[2] - box[0], box[3] - box[1]]


def _layout(image, bounds, detections):
    x, y, right, bottom = bounds
    pixels = np.asarray(image.crop(bounds).convert("L"))
    scale = max(.5, image.width / 1000)
    mask = (pixels < min(232, int(np.percentile(pixels, 85)) - 25)).astype(np.uint8)
    kernel = max(1, round(3 * scale))
    expanded = cv2.dilate(mask, np.ones((kernel, kernel), dtype=np.uint8))
    parts = [box[:4] for box in _rectangles(expanded, (x, y))
             if box[2] - box[0] >= 34 * scale and box[3] - box[1] >= 16 * scale and box[4] >= 90 * scale**2]
    parts = [box for box in parts if not any(
        box != outer and coverage(box, outer) >= .95 and coverage(outer, box) < .8 for outer in parts)]
    line = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((1, max(2, round(55 * scale))), dtype=np.uint8))
    bars = _rectangles(line, (x, y))
    glyphs = []
    for left, top, end, base, area in _rectangles(mask, (x, y)):
        height, width = base - top, end - left
        box = (left, top, end, base)
        if not (6 * scale <= height <= 21 * scale and 2 * scale <= width <= min(16 * scale, 1.25 * height)
                and area >= 10 * scale**2):
            continue
        if any(coverage(box, part) >= .4 for part in parts):
            continue
        if any(b[0] - width <= _center(box) <= b[2] + width and 0 <= b[1] - base <= 1.55 * height
               for b in bars):
            continue
        glyphs.append(box)
    clusters = []
    for glyph in sorted(glyphs, key=lambda box: box[0]):
        adjacent = next((group for group in clusters if
                         0 <= glyph[0] - group[-1][2] <= 5 * scale
                         and abs(glyph[3] - group[-1][3]) <= 3 * scale), None)
        if adjacent is None:
            clusters.append([glyph])
        else:
            adjacent.append(glyph)

    proposals = []
    for glyphs in clusters:
        if len(glyphs) > 2:
            continue
        glyph = _union(glyphs)
        above = [(glyph[1] - box[3], abs(_center(box) - _center(glyph)), box) for box in parts
                 if 2 * scale <= glyph[1] - box[3] <= 33 * scale
                 and abs(_center(box) - _center(glyph)) <= .14 * (box[2] - box[0])]
        if not above:
            continue
        gap, offset, base = min(above)
        aligned = [box for box in parts if 0 <= base[1] - box[3] <= 35 * scale
                   and abs(_center(box) - _center(base)) <= .12 * (base[2] - base[0])
                   and .62 <= (box[2] - box[0]) / (base[2] - base[0]) <= 1.55]
        views = [*sorted(aligned, key=lambda box: base[1] - box[3])[:1], base]
        # Match contours to the object detector before accepting a glyph as a figure label.
        matched = []
        combined = []
        for view in views:
            seeds = [i for i, (box, _) in enumerate(detections)
                     if coverage(box, view) >= .62 and coverage(view, box) >= .55]
            left, top, right, bottom = _union([view, *(detections[i][0] for i in seeds)])
            combined.append((left, top, right, min(bottom, glyph[1])))
            matched.extend(seeds)
        if matched:
            proposals.append((gap + offset, glyph, len(glyphs), combined, base, matched))

    best_by_base = {}
    for proposal in sorted(proposals):
        best_by_base.setdefault(proposal[4], proposal)
    return sorted(best_by_base.values(), key=lambda proposal: (proposal[1][1], proposal[1][0]))[:48]


def _recognize(image, proposals, client):
    readings = []
    for offset in range(0, len(proposals), 8):
        batch = proposals[offset:offset + 8]
        strip = Image.new("L", (70 * len(batch), 70), 255)
        for index, (_, box, _, _, _, _) in enumerate(batch):
            x0, y0, x1, y1 = box
            tile = ImageOps.autocontrast(image.crop((x0 - 2, y0 - 2, x1 + 2, y1 + 2)).convert("L"))
            tile = tile.resize((round(tile.width * 49 / max(tile.size)), round(tile.height * 49 / max(tile.size))),
                               Image.Resampling.LANCZOS)
            strip.paste(tile, (index * 70 + (70 - tile.width) // 2, (70 - tile.height) // 2))
        stream = io.BytesIO()
        strip.save(stream, "PNG")
        recognized = client.recognize(stream.getvalue(), task="text", max_tokens=128)
        text = recognized["markdown"].strip()
        if re.fullmatch(r"[0-9\s]+", text):
            tokens = text.split()
            if len(tokens) == 1 and len(tokens[0]) == sum(item[2] for item in batch):
                digits = iter(tokens[0])
                tokens = ["".join(next(digits) for _ in range(item[2])) for item in batch]
            if len(tokens) == len(batch) and all(len(token) == item[2] for token, item in zip(tokens, batch)):
                readings.extend(zip(batch, tokens))
    return readings


def match_numbered_views(image, plan, detections, client):
    layout = _layout(image, plan["bounds"], detections)
    readings = _recognize(image, layout, client)
    repeated = Counter(label for _, label in readings)
    groups = []
    used = set()
    for (_, glyph, _, views, _, matched), number in readings:
        if number not in plan["entries"] or repeated[number] != 1:
            continue
        if used.intersection(matched):
            continue
        box = _union(views)
        # An inner medallion is a duplicate when the full view already has a label.
        used.update(i for i, (raw, _) in enumerate(detections) if any(coverage(raw, view) >= .78 for view in views))
        used.update(matched)
        groups.append({
            "xywh": _xywh(box), "figure_label": number, "number_xywh": _xywh(glyph),
            "views": [_xywh(view) for view in views],
            **plan["entries"][number], "label": detections[matched[0]][1]["label"],
            "score": max(detections[i][1]["score"] for i in matched),
            "reason": f"原图下方编号 {number}，按版面归并 {len(views)} 个视图；请核对原图与图注。",
        })
    result = sorted(groups, key=lambda item: int(item["figure_label"]))
    return result + [candidate for i, (_, candidate) in enumerate(detections) if i not in used]
