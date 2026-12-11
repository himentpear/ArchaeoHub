"""Identify media and resolve printed specimen numbers against their figure caption."""

import re
import threading
import unicodedata
from functools import lru_cache

from PIL import Image
from sqlalchemy import select

from src.caption_lines import HEADING, NUMBER, caption_rows, ordinal_spans, without_heading_number
from src.db.models import AltoLine, Canvas, PlateFigure
from src.ingest.page_pipeline import file_hash


PLATE_NUMBER = re.compile(r'^([1-9]\d{0,2})\s+[\u3400-\u9fff]')
OCR_LOCK = threading.Lock()


def crop_figure(session, canvas_id, figure_id=None):
    if figure_id:
        figure = session.get(PlateFigure, figure_id)
        if figure is None or figure.canvas_id != canvas_id:
            raise LookupError('图版不在当前页')
        return figure
    figures = list(session.scalars(select(PlateFigure).where(PlateFigure.canvas_id == canvas_id).limit(2)))
    return figures[0] if len(figures) == 1 else None


def numbered_entries(text, line_id=None, source_spans=()):
    from src.numbered_figure import caption_entries as indexed_codes

    text = without_heading_number(text)
    codes = indexed_codes(text)
    entries = []
    for match, end in ordinal_spans(text):
        raw = text[match.end():end]
        description = ' '.join(raw.strip().rstrip('；;').split())
        evidence_end = match.end()+len(raw.rstrip())
        sources = [source for start, stop, source in source_spans
                   if start < evidence_end and stop > match.start()]
        if not description:
            continue
        numbers = [int(value) for value in re.findall(r'\d+', match[1])]
        if len(numbers) == 2 and re.search(r'[~～—–-]', match[1]) and 0 < numbers[1] - numbers[0] <= 50:
            numbers = range(numbers[0], numbers[1] + 1)
        for number in numbers:
            label = str(number)
            entry = {'number': label, 'text': description, 'line_id': sources[0]['line_id'] if sources else line_id}
            if sources:
                entry['source_lines'] = sources
            if artifact_no := codes.get(label, {}).get('artifact_no'):
                entry['artifact_no'] = artifact_no
            entries.append(entry)
    return entries


def panel_scope(session, figure):
    scope = [figure.crop_x, figure.crop_y, figure.crop_w, figure.crop_h]
    if (figure.figure_number or '').startswith('图版') and figure.crop_h <= 80:
        figures = session.scalars(select(PlateFigure.id).where(PlateFigure.canvas_id == figure.canvas_id).limit(2)).all()
        if len(figures) == 1:
            return [0, 0, figure.canvas.width, figure.canvas.height]
    return scope


def panel_lines(session, figure):
    x, y, width, height = panel_scope(session, figure)
    return list(session.scalars(select(AltoLine).where(
        AltoLine.canvas_id == figure.canvas_id, AltoLine.y >= y,
        AltoLine.y < y + height, AltoLine.x >= x - 8, AltoLine.x < x + width,
    ).order_by(AltoLine.y, AltoLine.x)))


def caption_entries(session, figure):
    if figure is None:
        return []
    bottom = figure.crop_y + figure.crop_h
    lines = list(session.scalars(select(AltoLine).where(
        AltoLine.canvas_id == figure.canvas_id, AltoLine.y >= bottom - 10,
        AltoLine.y <= bottom + max(110, round(figure.canvas.height * .12)),
    ).order_by(AltoLine.y, AltoLine.x)))
    entries = numbered_entries(figure.caption_text or '')
    if (figure.figure_number or '').startswith('图版'):
        for line in panel_lines(session, figure):
            text = line.content_text.strip()
            if len(text) > 120:
                continue
            if NUMBER.match(text):
                entries.extend(numbered_entries(text, line.id))
            elif (match := PLATE_NUMBER.match(text)):
                entries.append({'number': match[1], 'text': text[len(match[1]):].strip(), 'line_id': line.id})
    # Prefer the source heading and its physical neighbors over the caption
    # snapshot, which can contain only the first line of a long OCR block.
    x0, x1 = figure.crop_x, figure.crop_x + figure.crop_w
    title_at = next((i for i,line in enumerate(lines)
        if HEADING.match(line.content_text) and line.x < x1 and line.x + line.w > x0
        and ((figure.caption_block_id is not None and line.block_id == figure.caption_block_id
              and line.content_text.strip() == (figure.caption_text or '').strip())
             or (figure.figure_number and re.match(
                '^'+re.escape(figure.figure_number.strip())+r'(?![一二三四五六七八九十百〇零\d.．])',
                line.content_text.strip())))),None)
    title = lines[title_at] if title_at is not None else None
    following = lines[title_at+1:] if title_at is not None else lines
    rows = [((line.x,line.y,line.x+line.w,line.y+line.h),line.content_text,line.id)
            for line in following]
    if title is None:
        # Without a verified heading don't jump down to a different caption.
        rows = [row for row in rows if row[0][1] >= bottom]
    found = caption_rows(rows,x0,x1,title.y+title.h if title else bottom,
                         initial_text=title.content_text if title else '')
    if title is not None:
        found = [((title.x,title.y,title.x+title.w,title.y+title.h),title.content_text.strip(),title.id),*found]
    chunks, spans, offset = [], [], 0
    for box,text,key in found:
        chunks.append(text)
        spans.append((offset,offset+len(text),{'line_id':key,'xywh':[box[0],box[1],box[2]-box[0],box[3]-box[1]]}))
        offset += len(text)+1
    parsed = numbered_entries(' '.join(chunks),source_spans=spans)
    if parsed:
        # A verified wrapped item can be more complete than a stale snapshot.
        live = {entry['number'] for entry in parsed}
        entries = [entry for entry in entries if entry.get('line_id') or entry['number'] not in live]
        entries.extend(parsed)
    by_number = {}
    for entry in entries:
        by_number.setdefault(entry['number'], {})[entry['text']] = entry
    return [next(iter(group.values())) for _, group in sorted(by_number.items(), key=lambda item: int(item[0]))
            if len(group) == 1]


def media_evidence(image, category=None):
    image = image.convert('RGB')
    image.thumbnail((320, 320))
    pixels = image.get_flattened_data()
    if not pixels:
        return {'type': None, 'method': 'uncertain'}
    ink = sum(max(pixel) < 220 for pixel in pixels) / len(pixels)
    middle = sum(42 < max(pixel) < 205 for pixel in pixels) / len(pixels)
    color = sum(max(pixel) - min(pixel) > 26 and min(pixel) < 220 for pixel in pixels) / len(pixels)
    if ink > .08 and color > .055:
        return {'type': 'photo', 'method': 'color'}
    if .008 <= ink < .28 and color < .02 and (category != 'photo' or middle < .4 * ink):
        return {'type': 'line_drawing', 'method': 'sparse_neutral_strokes'}
    if category == 'line_drawing' and ink >= .008 and color < .025:
        return {'type': 'line_drawing', 'method': 'catalog'}
    if color < .025 and ink > .50 and middle > .28 and category == 'photo':
        return {'type': 'photo', 'method': 'grayscale_and_catalog'}
    return {'type': None, 'method': 'uncertain'}


@lru_cache(maxsize=1)
def number_reader():
    from rapidocr import RapidOCR
    return RapidOCR(params={
        'Global.max_side_len': 1600, 'Global.text_score': .65, 'Det.thresh': .18, 'Det.box_thresh': .35,
        'EngineConfig.onnxruntime.intra_op_num_threads': 2, 'EngineConfig.onnxruntime.inter_op_num_threads': 1,
    })


def tile_offsets(length, window):
    count = max(1, (length - window + int(window * .72) - 1) // int(window * .72) + 1)
    return [round(index * max(0, length - window) / max(1, count - 1)) for index in range(count)]


@lru_cache(maxsize=32)
def ocr_numbers(path, digest, size, scope, allowed):
    import numpy as np
    x, y, w, h = scope
    with Image.open(path) as source:
        source_x = source.width / size[0]
        source_y = source.height / size[1]
        panel = source.convert('RGB').crop(
            (round(x * source_x), round(y * source_y), round((x + w) * source_x), round((y + h) * source_y)))
    # Work near print resolution, then enlarge overlapping windows so small labels remain legible.
    panel.thumbnail((1800, 2200))
    scale_x, scale_y = w / panel.width, h / panel.height
    found = []
    with OCR_LOCK:
        reader = number_reader()
        for top in tile_offsets(panel.height, 470):
            for left in tile_offsets(panel.width, 500):
                tile = panel.crop((left, top, min(left + 500, panel.width), min(top + 470, panel.height)))
                result = reader(np.asarray(tile.resize((tile.width * 2, tile.height * 2))), use_det=True, use_cls=False)
                if result.txts is None:
                    continue
                for points, text, score in zip(result.boxes, result.txts, result.scores):
                    number = unicodedata.normalize('NFKC', text).strip()
                    if number not in allowed or score < .88:
                        continue
                    px, py = points.min(axis=0) / 2
                    rx, by = points.max(axis=0) / 2
                    if not 3 <= by - py <= 36 or rx - px > 50:
                        continue
                    center = [round(x + (left + (px + rx) / 2) * scale_x),
                              round(y + (top + (py + by) / 2) * scale_y)]
                    if not any(mark['number'] == number and abs(mark['point'][0] - center[0]) < 8
                               and abs(mark['point'][1] - center[1]) < 8 for mark in found):
                        found.append({'number': number, 'point': center, 'method': 'ocr'})
    return found


def isolated_glyphs(image, scope, anchors):
    import cv2
    import numpy as np
    from src.numbered_crops import line_components

    left, top, width, height = scope
    patch = image.crop((left, top, left + width, top + height)).convert('L')
    ink = (np.asarray(patch) < 190).astype('uint8')
    joined = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((3, 7), np.uint8))
    _, _, stats, _ = cv2.connectedComponentsWithStats(joined)
    _, outlines = line_components(image, scope)
    for x, y, w, h, area in stats[1:]:
        if not (8 <= h <= 22 and 2 <= w <= 31 and .12 <= area / (w * h) <= .98):
            continue
        if x < 3 or y < 3 or x + w + 3 >= width or y + h + 3 >= height:
            continue
        glyph = ink[y:y + h, x:x + w]
        surround = ink[y - 3:y + h + 3, x - 3:x + w + 3]
        if surround.sum() - glyph.sum() > max(5, .17 * area):
            continue
        cx, cy = int(left + x + w // 2), int(top + y + h // 2)
        if any(abs(cx - mark['point'][0]) <= 12 and abs(cy - mark['point'][1]) <= 10 for mark in anchors):
            continue
        if not any(-2 <= cy - (oy + oh) <= max(18, min(40, .43 * oh))
                   and ox - 24 <= cx <= ox + ow + 24 for ox, oy, ow, oh in outlines):
            continue
        yield [int(left + x), int(top + y), int(w), int(h)], [cx, cy]


@lru_cache(maxsize=32)
def recover_isolated_numbers(path, digest, size, scope, missing, confirmed):
    import numpy as np

    with Image.open(path) as source:
        image = source.convert('RGB').resize(size)
    anchors = [{'point': point} for point in confirmed]
    found = {}
    with OCR_LOCK:
        reader = number_reader()
        for index, ((x, y, width, height), point) in enumerate(isolated_glyphs(image, scope, anchors)):
            if index >= 48:
                break
            patch = image.crop((x - 3, y - 3, x + width + 3, y + height + 3))
            patch = patch.resize((patch.width * 4, patch.height * 4), Image.Resampling.BICUBIC)
            result = reader(np.asarray(patch), use_det=False, use_cls=False)
            if not result.txts or not result.scores:
                continue
            label = unicodedata.normalize('NFKC', result.txts[0]).strip()
            if label in missing and result.scores[0] >= .97:
                found.setdefault(label, []).append(point)
    return [{'number': label, 'point': points[0], 'method': 'ocr_isolated'}
            for label, points in found.items() if len(points) == 1]


@lru_cache(maxsize=32)
def recover_numbers(path, digest, size, scope, missing):
    import numpy as np
    from src.numbered_crops import line_components

    with Image.open(path) as source:
        image = source.convert('RGB').resize(size)
    _, boxes = line_components(image, scope)
    left, top, panel_width, panel_height = scope
    possible = {}
    with OCR_LOCK:
        reader = number_reader()
        for x, y, width, height in sorted(boxes, key=lambda box: box[2] * box[3], reverse=True)[:36]:
            center, baseline = round(x + width / 2), y + height
            half = max(16, min(24, round(width * .22)))
            x0, y0 = max(left, center - half), max(top, baseline - 9)
            x1 = min(left + panel_width, center + half)
            y1 = min(image.height, top + panel_height + 8, baseline + 33)
            if x1 - x0 < 12 or y1 - y0 < 14:
                continue
            patch = image.crop((x0, y0, x1, y1))
            result = reader(np.asarray(patch.resize((patch.width * 3, patch.height * 3))), use_det=True, use_cls=False)
            for points, raw, score in zip(result.boxes if result.boxes is not None else (), result.txts or (), result.scores or ()):
                number = unicodedata.normalize('NFKC', raw).strip()
                if number not in missing or score < .96:
                    continue
                px, py = points.min(axis=0) / 3
                rx, by = points.max(axis=0) / 3
                center_x, center_y = round(x0 + (px + rx) / 2), round(y0 + (py + by) / 2)
                if (6 <= by - py <= 25 and 2 <= rx - px <= 11 * len(number) + 10
                        and abs(center_x - center) <= half - 3 and baseline - 5 <= center_y <= baseline + 30):
                    point = [center_x, center_y]
                    found = possible.setdefault(number, [])
                    if all(abs(center_x - prior[0]) > 7 or abs(center_y - prior[1]) > 7 for prior in found):
                        found.append(point)
    return [{'number': number, 'point': points[0], 'method': 'ocr_targeted'}
            for number, points in possible.items() if len(points) == 1]


def match_number(box, anchors):
    x, y, w, h = box
    candidates = []
    for mark in anchors:
        if outline := mark.get('outline'):
            from src.artifact_grounding import intersection_over_union
            if intersection_over_union(box, outline) >= .55:
                candidates.append((.05, mark['number']))
            continue
        px, py = mark['point']
        gap = py - (y + h)
        offset = abs(px - (x + w / 2))
        if -min(h * .24, 30) <= gap <= max(20, min(h * .65, 62)) and offset <= w * .48 + 5:
            score = abs(gap) / max(14, h * .55) + .6 * offset / max(12, w / 2)
            candidates.append((score, mark['number']))
    candidates.sort()
    if not candidates:
        return None
    best_score, number = candidates[0]
    if any(other != number and score - best_score < .30 for score, other in candidates[1:]):
        return None
    return number


def crop_context(session, roots, *, canvas_id, expected_image_hash, figure_id=None, xywh=None,
                 read_numbers=False, read_scale=False):
    from src.artifact_grounding import frame_edges, validate_scope
    from src.artifact_regions import image_path

    canvas = session.get(Canvas, canvas_id)
    if canvas is None:
        raise LookupError('未找到原页')
    source = image_path(canvas, roots)
    if file_hash(source) != expected_image_hash:
        raise ValueError('原页图像已更新，请重新打开后裁切')
    figure = crop_figure(session, canvas_id, figure_id)
    entries = caption_entries(session, figure)
    result = {'figure_id': figure.id if figure else None, 'entries': entries, 'anchors': []}
    if xywh is not None:
        box = validate_scope(xywh, canvas.width, canvas.height)
        with Image.open(source) as image:
            relative = [round(value * ratio) for value, ratio in zip(frame_edges(box),
                        [image.width / canvas.width, image.height / canvas.height] * 2)]
            category = None
            if figure is not None:
                category = 'photo' if (figure.figure_number or '').startswith('图版') else figure.figure_category
            result['media'] = media_evidence(image.crop(relative), category)
    if read_numbers and figure is not None and entries:
        scope = validate_scope(panel_scope(session, figure), canvas.width, canvas.height)
        allowed = tuple(item['number'] for item in entries)
        anchors = []
        for line in panel_lines(session, figure):
            text = unicodedata.normalize('NFKC', line.content_text).strip()
            if text in allowed and line.w <= max(38, line.h * 3):
                point = [round(line.x + line.w / 2), round(line.y + line.h / 2)]
                anchors.append({'number': text, 'point': point, 'method': 'text_layer'})
            elif (figure.figure_number or '').startswith('图版') and (mark := NUMBER.match(text) or PLATE_NUMBER.match(text)):
                if mark[1] in allowed and len(text) <= 120:
                    point = [round(line.x + line.h / 2), round(line.y + line.h / 2)]
                    anchors.append({'number': mark[1], 'point': point, 'method': 'caption_line'})
        remaining = tuple(number for number in allowed if number not in {mark['number'] for mark in anchors})
        try:
            if remaining:
                x, y, w, h = scope
                left, top = max(0, x - 8), max(0, y - 8)
                padded = (left, top, min(canvas.width, x + w + 8) - left, min(canvas.height, y + h + 12) - top)
                anchors.extend(ocr_numbers(source, expected_image_hash, (canvas.width, canvas.height), padded, remaining))
                missing = tuple(number for number in remaining if number not in {mark['number'] for mark in anchors})
                if missing and not (figure.figure_number or '').startswith('图版'):
                    confirmed = tuple(tuple(mark['point']) for mark in anchors)
                    anchors.extend(recover_isolated_numbers(
                        source, expected_image_hash, (canvas.width, canvas.height), tuple(scope), missing, confirmed))
                    missing = tuple(number for number in missing if number not in {mark['number'] for mark in anchors})
                if missing and not (figure.figure_number or '').startswith('图版'):
                    anchors.extend(recover_numbers(source, expected_image_hash, (canvas.width, canvas.height), tuple(scope), missing))
                unread = set(allowed) - {mark['number'] for mark in anchors}
                if (unread == {'1'} and figure.figure_category == 'line_drawing'
                        and not (figure.figure_number or '').startswith('图版')):
                    from src.numbered_crops import infer_first_anchor
                    with Image.open(source) as original:
                        image = original.convert('RGB').resize((canvas.width, canvas.height))
                    inferred = infer_first_anchor(image, scope, anchors, allowed)
                    if inferred:
                        anchors.append(inferred)
        except (ImportError, OSError, RuntimeError, ValueError):
            result['number_warning'] = '图中编号暂时无法识别，可按图注手动指定。'
        result['anchors'] = anchors
    if xywh is not None and read_numbers:
        result['suggested_number'] = match_number(xywh, result['anchors'])
    if read_scale:
        result['figure_scale'] = None
        if figure is not None:
            from src.figure_scale import read_figure_scale
            scope = validate_scope(panel_scope(session, figure), canvas.width, canvas.height)
            try:
                result['figure_scale'] = read_figure_scale(source, expected_image_hash, (canvas.width, canvas.height), tuple(scope))
            except (ImportError, OSError, RuntimeError, ValueError):
                result['scale_warning'] = '暂时无法识别比例尺'
    return result
