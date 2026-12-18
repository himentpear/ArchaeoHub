"""Physical source streams for page-local semantic review. Coordinates are unrotated PDF points."""

from __future__ import annotations

import math
import unicodedata
from collections import defaultdict
from statistics import median

import fitz


def compact(text):
    # Do not conflate a circled layer with a bare digit or change the source.
    return "".join(unicodedata.normalize("NFC", text).split())


def valid_box(box, bounds):
    try:
        if len(box) != 4 or not all(math.isfinite(x) for x in box):
            return False
        x, y, u, v = box
        return bounds[0] <= x < u <= bounds[2] and bounds[1] <= y < v <= bounds[3]
    except (ValueError, TypeError):
        return False


def _tables(page, issues):
    try:
        tables = page.find_tables().tables
    except Exception as exc:
        issues.append("table_detection:" + type(exc).__name__)
        return []
    cells = []
    for i, table in enumerate(tables):
        for j, row in enumerate(table.rows):
            for k, box in enumerate(row.cells):
                if box:
                    cells.append((fitz.Rect(box), f"table{i}.{j}", k))
    return cells


def ocr_rows(page, engine):
    import numpy as np

    pix = page.get_pixmap(matrix=fitz.Matrix(2.5, 2.5), alpha=False)
    rgb = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
    result = engine(rgb[:, :, ::-1].copy(), use_cls=False)
    if result.boxes is None:
        return
    for i, (quad, text, score) in enumerate(zip(result.boxes, result.txts, result.scores)):
        low, high = quad.min(axis=0) / 2.5, quad.max(axis=0) / 2.5
        box = fitz.Rect(*low, *high) * page.derotation_matrix
        yield dict(id=f"O{i + 1}", text=text, box=list(box), reading="ocr", score=float(score))


def read_page(page, engine=None):
    bounds = list(page.rect * page.derotation_matrix)
    rows, issues = [], []
    cells = _tables(page, issues)
    flags = fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES
    native_number = 0
    for block in page.get_text("dict", flags=flags, sort=True)["blocks"]:
        for line in block.get("lines", []):
            text = "".join(s["text"] for s in line["spans"])
            if not compact(text):
                continue
            inline = line["dir"][0] >= 0.7
            dominant = max(line["spans"], key=lambda s: len(compact(s["text"])))
            native_number += int(inline)
            ident = str(native_number) if inline else f"V{len(rows)}"
            rows.append(
                dict(
                    id=ident,
                    text=text,
                    box=list(line["bbox"]),
                    baseline=dominant["origin"][1],
                    em=dominant["size"],
                    reading="native" if inline else "rotated",
                    block=block.get("number"),
                )
            )
    text = "".join(r["text"] for r in rows)
    corrupted = sum(c == "�" or unicodedata.category(c) == "Co" for c in text)
    scan = len(text) < 180 and any(
        fitz.Rect(im["bbox"]).get_area() > page.rect.get_area() * 0.60 for im in page.get_image_info()
    )
    if not text or scan or corrupted > len(text) * 0.01:
        issues.append("scan_or_damaged_text_layer")
        if engine:
            try:
                rows.extend(ocr_rows(page, engine))
            except Exception as exc:
                issues.append("ocr:" + type(exc).__name__)
    for r in rows:
        if not valid_box(r["box"], bounds):
            issues.append("invalid_geometry:" + r["id"])
            continue
        rect = fitz.Rect(r["box"])
        for cell, group, col in cells:
            if (rect.tl + rect.br) / 2 in cell:
                r.update(table=group, column=col, cell=list(cell))
                break
    return dict(page=page.number + 1, bounds=bounds, rows=rows, issues=issues)


def _inline_runs(rows):
    """Track a visual line as a unit while retaining the PDF's own fragment IDs."""

    def tracking_box(row):
        # Some embedded fonts report punctuation boxes twice as tall as body text.
        # Use the dominant baseline for flow only. Quotes keep the original boxes.
        if row["reading"] == "native" and row.get("em", 0) > 0:
            x, _, u, _ = row["box"]
            size, y = row["em"], row["baseline"]
            return [x, y - size, u, y + 0.25 * size]
        return row["box"]

    runs = []
    for r in sorted(rows, key=lambda z: (tracking_box(z)[1], z["box"][0])):
        x, y, u, v = tracking_box(r)
        h = v - y
        attached = False
        if r["reading"] == "native" and not r.get("table"):
            for group in reversed(runs):
                a, b, c, d = group["box"]
                if y - b > 0.4 * h:
                    break
                if (
                    group["reading"] != "native"
                    or group.get("table")
                    or min(d, v) - max(y, b) < 0.65 * h
                ):
                    continue
                gap = max(x - c, a - u)
                same_block = r.get("block") is not None and r.get("block") == group.get("block")
                if -0.12 * h <= gap <= (1.22 if same_block else 0.32) * h:
                    group["box"] = [min(a, x), min(b, y), max(c, u), max(d, v)]
                    group["fragments"].append(r)
                    group["fragments"].sort(key=lambda z: z["box"][0])
                    attached = True
                    break
        if not attached:
            runs.append(dict(r, box=tracking_box(r), fragments=[r]))
    return runs


def streams(source):
    """Track parallel columns by horizontal overlap, including asymmetric gutters.

    A physical table row can use its own cells only. Never manufacture a header
    from row zero. OCR, marginal text and rotated lines have independent flows.
    """
    lanes, tables = [], defaultdict(list)
    rows = _inline_runs(source["rows"])
    for r in rows:
        if r.get("table"):
            tables[r["reading"], r["table"]].extend(r["fragments"])
            continue
        x, y, u, v = r["box"]
        matches = []
        for i, lane in enumerate(lanes):
            prev = lane[-1]
            if prev["reading"] != r["reading"] or r["reading"] == "rotated":
                continue
            a, b, c, d = prev["box"]
            h = max(1, median([z["box"][3] - z["box"][1] for z in lane[-6:]]))
            if c - a < 3 * h and len(lane) > 1 and y - d < 1.2 * h:
                # A short tail does not move the column edge.
                a, _, c, _ = lane[-2]["box"]
            overlap = min(c, u) - max(a, x)
            if y < b + 0.38 * h or y - d > 3 * h or overlap < 0.35 * min(c - a, u - x):
                continue
            if abs(a - x) > max(2.7 * h, 0.18 * max(c - a, u - x)) and abs(c - u) > 2 * h:
                continue
            if (v - y) < h * 0.78 or (v - y) > h * 1.3:
                continue
            matches.append((abs(a - x) + abs(y - d), i))
        if matches:
            lanes[min(matches)[1]].append(r)
        else:
            lanes.append([r])
    return [[f for r in lane for f in r["fragments"]] for lane in lanes] + list(tables.values())


def windows(source, targets=None, *, resolved=(), radius=5, limit=12):
    """Each unresolved line has exactly one owner. Additional context is read-only."""
    desired = None if targets is None else set(targets)
    excluded = set(resolved)
    for number, lane in enumerate(streams(source)):
        table = "table" in lane[0]
        indices = [
            i
            for i, r in enumerate(lane)
            if r["id"] not in excluded and (desired is None or r["id"] in desired)
        ]
        while indices:
            start = indices[0]
            count = len(lane) if table else limit
            selected = [i for i in indices if i < start + count]
            del indices[: len(selected)]
            low, high = (0, len(lane)) if table else (max(0, start - radius), selected[-1] + 1 + radius)
            yield dict(
                lane=number, targets=[lane[i]["id"] for i in selected], lines=lane[low:high], table=table
            )
