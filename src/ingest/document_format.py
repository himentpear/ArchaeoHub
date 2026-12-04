"""Evidence-backed, read-only format planning for a single archaeological PDF."""
from collections import Counter, defaultdict
import re
import unicodedata

from src.ingest.page_pipeline import native_quality


VERSION = 2
HEADING = re.compile(r"^(?:第[一二三四五六七八九十百零〇\d]+[编篇章节目]|[一二三四五六七八九十]+[、.])")
CHINESE_NUMERAL = "一二三四五六七八九十百千零〇○"
CHINESE_NUMBER = rf"[{CHINESE_NUMERAL}]+(?:[O0][{CHINESE_NUMERAL}]+)*"
FIGURE = re.compile(rf"^((?:彩版|图版|插图|附图|图|附表|续表|表)\s*(?:{CHINESE_NUMBER}|\d+(?:[-–—.－]\d+)*))")
CONTENTS = {"目录", "目次", "插图目录", "图版目录", "彩版目录", "附表目录", "插表目录", "表格目录"}
TEXT_LABELS = {"text", "paragraph", "abstract", "list"}


def normalize(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


def heading_key(text):
    key = normalize(text)
    return re.sub(r"^[·•・]\d+[·•・]|[·•・]\d+[·•・]$", "", key)


def figure_key(text):
    key = normalize(text).replace("○", "〇")
    return re.sub(rf"(?<=[{CHINESE_NUMERAL}])[O0](?=[{CHINESE_NUMERAL}])", "〇", key)


def role(title):
    key = normalize(title)
    if key in CONTENTS:
        return "contents"
    if key in {"彩版", "图版", "图版及说明", "彩色图版"}:
        return "plates"
    if key in {"封面", "扉页", "书名", "序", "前言", "凡例", "序言", "版权页"}:
        return "front_matter"
    if key in {"后记", "跋"}:
        return "back_matter"
    if key.startswith("附录"):
        return "appendix"
    return "body"


def sections_from_outline(outline, total):
    starts = defaultdict(list)
    for item in outline:
        if item["level"] == 1:
            starts[item["page"]].append(item["title"])
    if not starts:
        return [{"start": 1, "end": total, "role": "unclassified", "titles": []}]
    starts.setdefault(1, [])
    first_pages = sorted(starts)
    return [
        {"start": page, "end": end - 1, "titles": starts[page],
         "role": (role(starts[page][-1]) if starts[page] else "unclassified")}
        for page, end in zip(first_pages, first_pages[1:] + [total + 1])
    ]


def sample_sections(sections, holdouts, budget):
    """Round robin across outline ranges, covering boundaries before interiors."""
    options = []
    for section in sections:
        start, end = section["start"], section["end"]
        middle = (start + end) // 2
        candidates = dict.fromkeys((start, end, middle, start + 1, end - 1))
        options.append([page for page in candidates if start <= page <= end and page not in holdouts])
    chosen = []
    for index in range(5):
        for section in options:
            if index < len(section):
                chosen.append(section[index])
                if len(chosen) >= budget:
                    return sorted(chosen)
    return sorted(chosen)


def outline_sections(document):
    outline = [
        {"level": level, "title": title, "page": page}
        for level, title, page in document.get_toc()
        if type(page) is int and 1 <= page <= len(document)
    ]
    return outline, sections_from_outline(outline, len(document))


def read_inventory(document, sections):
    """Inspect every physical page and keep PDF metadata distinct from page evidence."""
    import pymupdf
    from types import SimpleNamespace

    section_index = 0
    for index, page in enumerate(document, 1):
        rect = page.rect
        blocks = []
        for block in page.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]:
            for line in block.get("lines", []):
                text = "".join(span["text"] for span in line["spans"]).strip()
                box = (pymupdf.Rect(line["bbox"]) * page.rotation_matrix) & rect
                if text and not box.is_empty:
                    blocks.append({"text": text, "bbox": list(box), "label": "text"})
        route, issues = native_quality(page, [SimpleNamespace(text=block["text"]) for block in blocks])
        if index > sections[section_index]["end"]:
            section_index += 1
        yield {
            "page": index, "pdf_page_label": page.get_label() or None,
            "size_pt": [round(rect.width, 2), round(rect.height, 2)], "rotation": page.rotation,
            "text_route": route, "text_route_reasons": issues,
            "native_characters": sum(len(block["text"]) for block in blocks),
            "section_start": sections[section_index]["start"],
        }, blocks


def normalized_blocks(blocks, size):
    width, height = size
    return [
        {"text": block["text"], "label": block["label"],
         "bbox": [round(v / d, 5) for v, d in zip(block["bbox"], (width, height, width, height))]}
        for block in blocks
    ]


def column_evidence(blocks):
    """Infer a gutter only from prose with vertical overlap on both sides."""
    prose = [
        block["bbox"] for block in blocks
        if block["label"] in TEXT_LABELS and len(normalize(block["text"])) >= 12
        and 0.13 <= block["bbox"][1] < 0.88 and block["bbox"][2] - block["bbox"][0] >= 0.19
    ]
    if len(prose) < 2:
        return {"columns": None, "reason": "insufficient_prose"}
    wide = [box for box in prose if box[2] - box[0] >= 0.58]
    left = [box for box in prose if box[2] <= 0.51]
    right = [box for box in prose if box[0] >= 0.49]
    for a in left:
        for b in right:
            top, bottom = max(a[1], b[1]), min(a[3], b[3])
            if bottom - top >= 0.015 and b[0] - a[2] >= 0.012:
                if any(box[1] < bottom and box[3] > top for box in wide):
                    continue
                return {"columns": 2, "reason": "overlapping_prose_with_gutter", "boxes": [a, b]}
    if len(wide) >= 2 and not (left and right):
        return {"columns": 1, "reason": "repeated_wide_prose", "boxes": wide[:4]}
    return {"columns": None, "reason": "ambiguous_prose_geometry"}


def observe_layout(page, blocks, size, outline, source):
    blocks = normalized_blocks(blocks, size)
    local_outline = {heading_key(item["title"]) for item in outline if item["page"] == page}
    headings, captions, regions = [], [], []
    images = [block["bbox"] for block in blocks if block["label"] in {"image", "chart", "figure", "table"}]
    for block in blocks:
        text, label, box = block["text"], block["label"], block["bbox"]
        key = heading_key(text)
        figure = FIGURE.match(unicodedata.normalize("NFKC", text.strip()))
        if label in {"title", "paragraph_title", "doc_title", "header"} or HEADING.match(key) or key in local_outline:
            if key and len(key) <= 90:
                headings.append({"text": text[:200], "key": key, "bbox": box, "label": label,
                                 "outline_match": key in local_outline})
        if label in {"image", "table", "chart", "formula", "footnote", "number", "figure"}:
            regions.append({"label": label, "bbox": box})
        if not figure:
            continue
        identifier = figure_key(figure[1])
        identifier_source = {"identifier": identifier, "raw_identifier": figure[1]}
        if label in {"header", "title", "paragraph_title", "text"} and box[1] < 0.16 and figure_key(text) == identifier:
            if identifier.startswith(("彩版", "图版")):
                captions.append({**identifier_source, "text": text[:200], "bbox": box, "position": "page_header"})
                continue
        if label not in {"figure_title", "table_title", "chart_title", "caption", "paragraph_title"}:
            continue
        neighbors = [
            (distance, position)
            for image in images if min(box[2], image[2]) - max(box[0], image[0]) > 0.04
            for distance, position in ((box[1] - image[3], "below"), (image[1] - box[3], "above"))
            if -0.012 <= distance <= 0.065
        ]
        captions.append({**identifier_source, "text": text[:200], "bbox": box,
                         "position": min(neighbors, default=(0, "undetermined"))[1]})
    return {"page": page, "source": source, "columns": column_evidence(blocks),
            "headings": headings, "captions": captions, "regions": regions}


def recurring_headers(samples):
    matches = defaultdict(dict)
    for sample in samples:
        for item in sample["headings"]:
            if not item["outline_match"] and item["label"] == "header" and len(item["key"]) >= 3:
                matches[item["key"]][sample["page"]] = item["bbox"]
    return {
        key: [{"page": page, "bbox": box} for page, box in sorted(pages.items())]
        for key, pages in matches.items() if len(pages) >= 2
    }


def classify_headings(observation, headers):
    result = []
    for item in observation["headings"]:
        y = item["bbox"][1]
        baseline = "header" if item["label"] == "header" or y < 0.10 else "heading_candidate"
        similar = any(abs(y - example["bbox"][1]) <= 0.025 for example in headers.get(item["key"], ()))
        if item["label"] == "header":
            decision = "review" if item["outline_match"] else "header"
        elif item["outline_match"]:
            decision = "heading_candidate"
        elif similar:
            decision = "header"
        elif baseline == "header" and HEADING.match(item["key"]):
            decision = "review"
        else:
            decision = baseline
        result.append({**item, "baseline": baseline, "decision": decision})
    return result


def format_patterns(samples):
    headings, numbering = defaultdict(list), defaultdict(list)
    for item in samples:
        page = item["page"]
        for head in item["headings"]:
            if head["decision"] != "heading_candidate" or head["label"] not in {"paragraph_title", "title", "doc_title"}:
                continue
            prefix = HEADING.match(head["key"])
            if prefix:
                style = re.sub(r"[一二三四五六七八九十百零〇\d]+", "N", prefix[0])
                headings[style].append({"page": page, "bbox": head["bbox"], "text": head["text"]})
        for caption in item["captions"]:
            match = re.match(r"^([^\d一二三四五六七八九十百千零〇]+)(.+)$", caption["identifier"])
            if match:
                notation = "arabic" if match[2][0].isdigit() else "chinese"
                numbering[(match[1], notation, caption["position"])].append({
                    "page": page, "bbox": caption["bbox"], "identifier": caption["identifier"],
                })
    return {
        "heading_formats": [{"pattern": key, "observations": values} for key, values in sorted(headings.items())],
        "numbering_formats": [
            {"prefix": prefix, "notation": notation, "position": position, "observations": values}
            for (prefix, notation, position), values in sorted(numbering.items())
        ],
    }


def plan_sections(sections, samples):
    result = []
    for section in sections:
        selected = [item for item in samples if section["start"] <= item["page"] <= section["end"]]
        columns = Counter(item["columns"]["columns"] for item in selected if item["columns"]["columns"] is not None)
        anchor = next((item for item in selected if item["page"] == section["start"]), None)
        if not anchor or not section["titles"]:
            confirmation = "unobserved"
        else:
            keys = {heading_key(title) for title in section["titles"]}
            title_match = any(head["key"] in keys and head["label"] != "header" for head in anchor["headings"])
            plate_match = section["role"] == "plates" and any(
                item["position"] == "page_header" for item in anchor["captions"])
            confirmation = "supported" if title_match or plate_match else "needs_review"
        result.append({
            **section, "anchor_status": confirmation,
            "sample_pages": [item["page"] for item in selected],
            "column_evidence": dict(columns),
            "column_suggestion": (columns.most_common(1)[0][0]
                                  if sum(columns.values()) >= 2 and len(columns) == 1 else None),
            "caption_positions": dict(Counter(caption["position"] for item in selected for caption in item["captions"])),
            "figure_prefixes": sorted({
                re.match(r"^[^\d一二三四五六七八九十百千零〇]+", cap["identifier"])[0]
                for item in selected for cap in item["captions"]
            }),
            "requires_page_confirmation": True,
        })
    return result


def validate_holdouts(observations, expected, headers, sections):
    rows = []
    for item in observations:
        page = item["page"]
        labels = expected.get(str(page), {})
        for key, truth in labels.items():
            baseline = None
            if key == "columns":
                decision = item["columns"]["columns"]
                segment = next(section for section in sections if section["start"] <= page <= section["end"])
                baseline = decision
                section_prediction_matches = segment["column_suggestion"] == truth
            elif key.startswith("heading:"):
                target = heading_key(key.split(":", 1)[1])
                candidates = [row for row in classify_headings(item, headers) if row["key"] == target]
                chosen = next((row for row in candidates if row["outline_match"] and row["label"] != "header"),
                              candidates[0] if candidates else {})
                decision, baseline = chosen.get("decision"), chosen.get("baseline")
            elif key == "text_route":
                decision = item["text_route"]
            elif key.startswith("identifier:"):
                target = figure_key(key.split(":", 1)[1])
                decision = next((cap["position"] for cap in item["captions"] if cap["identifier"] == target), None)
            else:
                raise ValueError(f"Unknown holdout annotation {key!r} on page {page}")
            rows.append({"page": page, "check": key, "expected": truth, "observed": decision,
                         "baseline": baseline, "match": decision == truth,
                         **({"section_prediction_matches": section_prediction_matches,
                             "section_prediction": segment["column_suggestion"]} if key == "columns" else {})})
    return rows
