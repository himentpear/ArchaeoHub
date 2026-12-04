"""Propose line drawing crops above printed figure numbers."""

import cv2
import numpy as np

from src.artifact_crop_context import match_number, media_evidence


def line_components(image, scope):
    x, y, width, height = scope
    gray = np.asarray(image.crop((x, y, x + width, y + height)).convert('L'))
    ink = (gray < 175).astype('uint8')
    joined = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((3, 7), dtype='uint8'))
    _, _, components, _ = cv2.connectedComponentsWithStats(joined)
    boxes = []
    for left, top, w, h, area in components[1:]:
        if (w >= 24 and h >= 18 and .045 <= area / (w * h) <= .68
                and w * h <= .38 * width * height):
            boxes.append([int(x + left), int(y + top), int(w), int(h)])
    return ink, boxes


def overlaps(first, second):
    a, b, w, h = first
    x, y, v, k = second
    area = max(0, min(a + w, x + v) - max(a, x)) * max(0, min(b + h, y + k) - max(b, y))
    smaller, larger = sorted((w * h, v * k))
    return area >= .65 * smaller and smaller >= .28 * larger


def directly_above(box, point):
    x, y, width, height = box
    px, py = point
    gap = py - y - height
    if not -5 <= gap <= max(21, min(64, .62 * height)) or not x - 5 <= px <= x + width + 5:
        return None
    return abs(gap) / max(height, 20) + abs(px - x - width / 2) / max(width, 30)


def has_view_connector(upper, lower, anchor, ink, scope):
    x, y, w, h = upper
    a, b, v, _ = lower
    px, _ = anchor
    gap = b - y - h
    if not 8 <= gap <= 70 or not x - 8 <= px <= x + w + 8:
        return False
    left = max(scope[0], x - 1, a - 14, px - 22)
    right = min(scope[0] + scope[2], x + w + 1, a + v + 14, px + 23)
    if right <= left:
        return False
    channel = ink[y + h + 2 - scope[1]:b - 2 - scope[1], left - scope[0]:right - scope[0]]
    columns = np.count_nonzero(channel, axis=0)
    return bool(np.any(columns >= max(5, round(.40 * gap))) and np.count_nonzero(columns >= .25 * gap) <= 10)


def guided_line_candidates(image, scope, anchors, detected):
    """Recover missing views; an OCR token alone never creates a crop."""
    if not anchors:
        return []
    ink, components = line_components(image, scope)
    proposals = []
    sx, sy, sw, sh = scope
    for mark in anchors:
        number, (px, py) = mark['number'], mark['point']
        if not sx - 5 <= px <= sx + sw + 5 or not sy <= py <= sy + sh + 65:
            continue
        direct = [(rank, box) for box in components
                  if (rank := directly_above(box, mark['point'])) is not None and match_number(box, anchors) == number]
        direct.sort()
        if not direct:
            continue
        if len(direct) > 1 and direct[1][0] - direct[0][0] < .20 and not overlaps(direct[0][1], direct[1][1]):
            continue
        _, lower = direct[0]
        upper = [box for box in components if has_view_connector(box, lower, mark['point'], ink, scope)]
        checks = [(lower, 'number_and_outline')]
        if len(upper) == 1:
            checks.append((upper[0], 'number_outline_and_connector'))
        for box, method in checks:
            if any(overlaps(box, item['xywh']) for item in [*detected, *proposals]):
                continue
            x, y, width, height = box
            left, top = max(sx, x - 2), max(sy, y - 2)
            right, bottom = min(sx + sw, x + width + 2), min(sy + sh, y + height + 2)
            if media_evidence(image.crop((left, top, right, bottom)), 'line_drawing')['type'] != 'line_drawing':
                continue
            proposals.append({'xywh': [left, top, right - left, bottom - top], 'label': f'{number} 号线稿',
                              'score': None, 'source': 'printed_number', 'number': number, 'verification': method,
                              'reason': '按图中编号向上定位，已核对线条连通性和位置，待人工确认'})
    return proposals
