"""Read printed ruler endpoints and verify their baseline on the source figure."""

import re
import unicodedata
from functools import lru_cache

import cv2
import numpy as np
from PIL import Image


MEASURE = re.compile(r'^(\d+(?:\.\d+)?)\s*(厘米|公分|毫米|cm|mm)$', re.I)


def ruler_lines(gray, scope):
    x, y, width, height = scope
    top = y + round(height * .57)
    bottom = min(gray.shape[0], y + height + 14)
    band = (gray[top:bottom, x:x + width] < 145).astype('uint8')
    horizontal = cv2.morphologyEx(band, cv2.MORPH_OPEN, np.ones((1, max(30, round(.10 * width))), np.uint8))
    _, _, stats, _ = cv2.connectedComponentsWithStats(horizontal)
    for left, row, length, thick, _ in reversed(stats[1:]):
        if thick > 5 or length > .72 * width or row < 7:
            continue
        right = left + length - 1
        peaks = band[max(0, row - 10):row, :]
        # Verify ticks near both endpoints. This excludes most outlines and underlines.
        if any(int(peaks[:, max(0, edge - 3):min(width, edge + 4)].sum(axis=0).max()) < 3
               for edge in (left, right)):
            continue
        yield (int(left + x), int(right + x), int(row + top))


def ruler_labels(image, left, right, row, reader):
    x0, y0 = max(0, left - 18), max(0, row - 36)
    x1 = min(image.width, right + 75)
    patch = image.crop((x0, y0, x1, row + 1))
    result = reader(np.asarray(patch.resize((patch.width * 3, patch.height * 3))), use_det=True, use_cls=False)
    start = None
    endpoints = []
    for points, raw, score in zip(result.boxes if result.boxes is not None else (), result.txts or (), result.scores or ()):
        if score < .85:
            continue
        text = unicodedata.normalize('NFKC', raw).strip()
        px, py = points.min(axis=0) / 3
        rx, by = points.max(axis=0) / 3
        bounds = [round(x0 + px), round(y0 + py), round(x0 + rx), round(y0 + by)]
        center = (bounds[0] + bounds[2]) / 2
        if text == '0' and abs(center - left) <= 17:
            start = bounds
        if (measure := MEASURE.fullmatch(text)) and abs(bounds[0] - right) <= 29:
            value, unit = float(measure[1]), measure[2].lower()
            if 0 < value <= 500:
                endpoints.append((value * (10 if unit in {'厘米', '公分', 'cm'} else 1), bounds, text))
    if start is None or len(endpoints) != 1:
        return None
    millimeters, end, text = endpoints[0]
    top = max(0, min(start[1], end[1]) - 3)
    x = max(0, min(left, start[0]) - 3)
    limit = min(image.width, max(right, end[2]) + 3)
    return {'xywh': [x, top, limit - x, min(image.height, row + 4) - top],
            'line': [left, row, right, row], 'pixel_length': right - left,
            'millimeters': millimeters, 'label': f'0–{text}', 'method': 'ticks_and_printed_units'}


@lru_cache(maxsize=64)
def read_figure_scale(path, digest, size, scope):
    from src.artifact_crop_context import OCR_LOCK, number_reader
    with Image.open(path) as source:
        image = source.convert('RGB').resize(size)
    report = []
    with OCR_LOCK:
        for left, right, row in ruler_lines(np.asarray(image.convert('L')), scope):
            if (scale := ruler_labels(image, left, right, row, number_reader())) is not None:
                report.append(scale)
    return report[0] if len(report) == 1 else None
