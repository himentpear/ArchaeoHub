"""Combine verified page-layout boxes with local line OCR for format diagnostics."""
from collections import defaultdict
from importlib.metadata import version


def coverage(line, region):
    x0, y0, x1, y1 = line
    if x1 <= x0 or y1 <= y0:
        return 0
    width = max(0, min(x1, region[2]) - max(x0, region[0]))
    height = max(0, min(y1, region[3]) - max(y0, region[1]))
    return width * height / ((x1 - x0) * (y1 - y0))


GRAPHICS = {"image", "figure", "chart", "table", "seal", "formula"}
JOIN_LABELS = {"header", "footer", "figure_title", "table_title", "chart_title", "caption",
               "title", "doc_title", "paragraph_title"}


def row_order(lines):
    rows = []
    for item in sorted(lines, key=lambda entry: entry[0][1]):
        box, _ = item
        if rows:
            reference = rows[-1][0][0]
            overlap = min(reference[3], box[3]) - max(reference[1], box[1])
            if overlap >= 0.55 * min(reference[3] - reference[1], box[3] - box[1]):
                rows[-1].append(item)
                continue
        rows.append([item])
    return [item for row in rows for item in sorted(row, key=lambda entry: entry[0][0])]


class LayoutTextProbe:
    def __init__(self):
        from rapidocr import RapidOCR
        self.engine = RapidOCR(params={
            "Global.use_cls": False,
            "EngineConfig.onnxruntime.intra_op_num_threads": 4,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        })
        self.version = version("rapidocr")

    def recognize(self, image, layout):
        recognized = self.engine(str(image), use_cls=False)
        regions = [
            {"label": box["label"], "bbox": box["coordinate"], "score": box["score"]}
            for box in layout["layout"]["boxes"]
        ]
        blocks = [{**region, "text": ""} for region in regions if region["label"] in GRAPHICS]
        grouped = defaultdict(list)
        if recognized.boxes is None:
            return blocks
        for polygon, text in zip(recognized.boxes.tolist(), recognized.txts):
            xx, yy = zip(*polygon)
            box = [min(xx), min(yy), max(xx), max(yy)]
            viable = [
                (coverage(box, region["bbox"]), region["score"], index)
                for index, region in enumerate(regions) if region["label"] not in GRAPHICS
            ]
            ratio, _, index = max(viable, default=(0, 0, -1))
            label = regions[index]["label"] if ratio >= 0.6 else "text"
            if label in JOIN_LABELS:
                grouped[index].append((box, text))
            else:
                blocks.append({"text": text, "label": label, "bbox": box})
        for index, lines in grouped.items():
            ordered = row_order(lines)
            boxes = [box for box, _ in lines]
            blocks.append({
                "text": " ".join(text for _, text in ordered), "label": regions[index]["label"],
                "bbox": [min(b[0] for b in boxes), min(b[1] for b in boxes),
                         max(b[2] for b in boxes), max(b[3] for b in boxes)],
            })
        return sorted(blocks, key=lambda block: (block["bbox"][1], block["bbox"][0]))
