"""Layout and text-boundary evidence for the local grounding pipeline."""

import io
import json
import re

from PIL import Image, ImageDraw
from shapely.geometry import Polygon, box as rectangle

from src.graphics.geometry import coverage
from src.ingest.digital_pdf_ingestor import normalize_layer_markup

MODES = ("guarded", "layout", "refine")
EQUIVALENT_PUNCTUATION = str.maketrans("（）：∶︰", "():::")


def comparable_ocr_text(value):
    # Keep circled layer numbers and other content intact.
    return re.sub(r"\s+", "", normalize_layer_markup(value)).translate(EQUIVALENT_PUNCTUATION).upper()


def image_panels(source, source_hash, width, height, scope):
    checkpoint = source.parent.parent / "pages" / (source.stem + ".json")
    try:
        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        if saved["image_sha256"] != source_hash:
            return []
        page = saved["page"]
        scale_x, scale_y = width / page["width_pt"], height / page["height_pt"]
        sx, sy, sw, sh = scope
        panels = []
        for region in page["regions"]:
            if region["category"] != "image":
                continue
            x0, y0, x1, y1 = region["bbox_pt"]
            panel = (
                max(sx, round(x0 * scale_x)), max(sy, round(y0 * scale_y)),
                min(sx + sw, round(x1 * scale_x)), min(sy + sh, round(y1 * scale_y)),
            )
            if panel[2] - panel[0] >= 16 and panel[3] - panel[1] >= 16:
                panels.append(panel)
        return sorted(set(panels))
    except (OSError, ValueError, KeyError, TypeError, ZeroDivisionError, OverflowError):
        return []


def mask_outside_panels(image, panels, origin):
    if not panels:
        return image
    x, y = origin
    mask = Image.new("1", image.size)
    draw = ImageDraw.Draw(mask)
    for left, top, right, bottom in panels:
        draw.rectangle((left - x, top - y, right - x - 1, bottom - y - 1), fill=1)
    return Image.composite(image, Image.new("RGB", image.size, "white"), mask)


def refine_text_edges(original, page_size, lines, detections, client, *, limit=2):
    """Spot only nearby OCR blocks. Return evidence without changing stored OCR."""
    width, height = page_size
    rx, ry = original.width / width, original.height / height
    nearby = []
    for bounds, text in lines:
        x0, y0, x1, y1 = bounds
        if any(coverage(b, (x0 - 24, y0 - 48, x1 + 24, y1 + 48)) > 0 for b in detections):
            nearby.append((bounds, text))
    results = []
    for bounds, text in nearby[:limit]:
        x0, y0, x1, y1 = bounds
        crop = (max(0, round((x0 - 10) * rx)), max(0, round((y0 - 8) * ry)),
                min(original.width, round((x1 + 10) * rx)), min(original.height, round((y1 + 8) * ry)))
        stream = io.BytesIO()
        original.crop(crop).save(stream, format="PNG")
        result = client.recognize(stream.getvalue(), task="spotting", max_tokens=768)
        source = result.get("raw_result", {}).get("spotting_res", {})
        entries = source if isinstance(source, list) else [source]
        lines_on_page = []
        for entry in entries:
            for value, points in zip(entry.get("rec_texts", []), entry.get("rec_polys", [])):
                polygon = [[(x + crop[0]) / rx, (y + crop[1]) / ry] for x, y in points]
                if len(polygon) < 3 or not all(0 <= x <= width and 0 <= y <= height for x, y in polygon):
                    continue
                if not Polygon(polygon).is_valid:
                    continue
                lines_on_page.append({"text": value, "polygon": polygon})
        spotted = "".join(line["text"] for line in lines_on_page)
        results.append({"source": bounds, "crop_render_pixels": crop, "first_pass": text,
                        "lines": lines_on_page, "seconds": result.get("seconds"),
                        "status": "agrees" if spotted and comparable_ocr_text(spotted) == comparable_ocr_text(text) else "review"})
    return results


def overlaps_confirmed_text(candidate, refinements):
    rect = rectangle(*candidate)
    return any(
        rect.intersection(Polygon(line["polygon"])).area >= .6 * rect.area
        for refinement in refinements if refinement["status"] == "agrees"
        for line in refinement["lines"]
    )
