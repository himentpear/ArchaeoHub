"""Generate an isolated format plan and optionally check it on held-out PDF pages."""
import argparse
import hashlib
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pymupdf

from src.ingest.document_format import (
    VERSION, classify_headings, format_patterns, observe_layout, outline_sections, plan_sections, read_inventory,
    recurring_headers, sample_sections, validate_holdouts,
)
from src.ingest.layout_text_probe import LayoutTextProbe
from src.ingest.page_pipeline import atomic_json, file_hash
from src.io_utils import atomic_write
from src.model_api import OpenAIEndpoint
from src.ocr_api import PaddleOcrClient
from src.settings import load_settings
from jsonschema import ValidationError, validate


def page_numbers(value):
    numbers = [int(item) for item in value.split(",")]
    if any(n < 1 for n in numbers) or len(set(numbers)) != len(numbers):
        raise argparse.ArgumentTypeError("PDF page numbers must be positive and unique")
    return sorted(numbers)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def loopback(url):
    if urlsplit(url).hostname not in {"127.0.0.1", "::1", "localhost"}:
        raise ValueError("Format diagnosis accepts only loopback model endpoints")
    return url


def verified_ocr(result_file, image, expected_hash=None):
    if not result_file.exists() or not image.exists():
        return None
    try:
        result = read_json(result_file)
        source_hash = file_hash(image)
        if (result["signature"]["source_hash"] == source_hash
                and (expected_hash is None or expected_hash == source_hash)
                and result["blocks"]):
            return result
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def ocr_observation(document, page, sha, output, cache_sources, client, dpi):
    for root in cache_sources:
        checkpoint = root / "pages" / f"{page:05d}.json"
        if not checkpoint.exists():
            continue
        try:
            saved = read_json(checkpoint)
            if saved["signature"]["sha256"] != sha or saved["page"]["scan_index"] != page:
                continue
            expected_hash = saved["image_sha256"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        result_path = root / "ocr-vl" / f"{page:05d}" / "result.json"
        result = verified_ocr(result_path, root / "images" / f"{page:05d}.jpg", expected_hash)
        if result:
            return result, result_path, None
    directory = output / "ocr-cache" / sha / str(dpi)
    result_path = directory / f"{page:05d}.json"
    image_path = directory / f"{page:05d}.jpg"
    result = verified_ocr(result_path, image_path)
    if result or client:
        pixmap = document[page - 1].get_pixmap(dpi=dpi, alpha=False)
        rendered = pixmap.tobytes("jpg", jpg_quality=88)
        if result and result["signature"]["source_hash"] == hashlib.sha256(rendered).hexdigest():
            return result, result_path, None
    if not client:
        return None, None, "no_verified_ocr"
    directory.mkdir(parents=True, exist_ok=True)
    atomic_write(image_path, rendered)
    try:
        result = client.recognize(image_path)
        if result["signature"]["source_hash"] != file_hash(image_path):
            return None, None, "ocr_source_hash_mismatch"
        atomic_json(result_path, result)
    except (RuntimeError, ValueError, KeyError, TimeoutError) as error:
        return None, None, type(error).__name__
    return result, result_path, None


def make_layout_request(document, pages, directory, runtime, dpi):
    images = directory / "images"
    images.mkdir(parents=True, exist_ok=True)
    request = {"config": {"layout_model": "PP-DocLayoutV3", "threads": 4, "layout_only": True}, "pages": []}
    for page in sorted(pages):
        path = images / f"{page:05d}.jpg"
        pixmap = document[page - 1].get_pixmap(dpi=dpi, alpha=False)
        atomic_write(path, pixmap.tobytes("jpg", jpg_quality=88))
        request["pages"].append({"page": page, "image_path": str(path.resolve()), "lines": []})
    request_path = directory / "request.json"
    atomic_json(request_path, request)
    worker = Path(__file__).resolve().parents[1] / "src" / "graphics" / "worker.py"
    with (directory / "worker.log").open("wb") as log:
        subprocess.run([str(runtime.resolve()), str(worker), "--request", str(request_path.resolve()),
                        "--output", str((directory / "results").resolve())],
                       stdout=log, stderr=subprocess.STDOUT, check=True)


class QuickEvidence:
    def __init__(self, root, output, dpi):
        self.root = root
        self.output = output
        self.dpi = dpi
        self.probe = None

    def read(self, document, page, sha):
        layout_path = self.root / "results" / f"{page:05d}.json"
        image = self.root / "images" / f"{page:05d}.jpg"
        if not layout_path.is_file() or not image.is_file():
            return None, None, "no_verified_layout"
        layout = read_json(layout_path)
        source_hash = file_hash(image)
        rendered = document[page - 1].get_pixmap(dpi=self.dpi, alpha=False).tobytes("jpg", jpg_quality=88)
        if (layout["page"] != page or layout["signature"]["source_hash"] != source_hash
                or hashlib.sha256(rendered).hexdigest() != source_hash):
            return None, None, "layout_source_hash_mismatch"
        if self.probe is None:
            self.probe = LayoutTextProbe()
        stamp = {
            "source_hash": source_hash, "layout_hash": file_hash(layout_path),
            "layout_model": layout["signature"]["config"]["layout_model"],
            "text_model": "RapidOCR PP-OCRv6", "rapidocr_version": self.probe.version,
            "adapter_version": VERSION,
        }
        path = self.output / "quick-evidence" / sha / f"{page:05d}.json"
        if path.exists():
            result = read_json(path)
            if result["signature"] == stamp:
                return result, path, None
        path.parent.mkdir(parents=True, exist_ok=True)
        result = {"model": stamp["text_model"], "signature": stamp, "image_size": layout["image_size"],
                  "blocks": self.probe.recognize(image, layout)}
        atomic_json(path, result)
        return result, path, None


def review_candidates(samples, sections):
    cases = []
    for section in sections:
        for sample in samples:
            if sample["page"] != section["start"] or section["anchor_status"] != "needs_review":
                continue
            cases.append({
                "id": str(sample["page"]), "page": sample["page"], "bookmark": section["titles"],
                "page_evidence": [
                    {"text": row["text"][:72], "label": row["label"], "bbox": row["bbox"]}
                    for row in sample["headings"][:4]
                ],
                "question": "该页可见的标题是否足以支持书签分区起点？",
            })
    return [case for case in cases if case["page_evidence"]][:2]


def review_cases(cases, endpoint):
    if not endpoint:
        return {"status": "disabled", "cases": cases}
    if not cases:
        return {"status": "no_eligible_conflicts", "cases": []}
    choices = ["supported", "conflict", "insufficient_evidence"]
    ids = [case["id"] for case in cases]
    schema = {
        "type": "object", "additionalProperties": False, "required": ["reviews"],
        "properties": {"reviews": {"type": "array", "minItems": len(ids), "maxItems": len(ids),
            "items": {"type": "object", "additionalProperties": False,
                "required": ["id", "decision", "reason"],
                "properties": {"id": {"enum": ids}, "decision": {"enum": choices},
                               "reason": {"type": "string", "minLength": 1, "maxLength": 100}}}}},
    }
    result = {"status": "pending", "cases": cases, "model": endpoint.identity, "applied": False}
    messages = [
        {"role": "system", "content": "复核考古报告的书签和实际页标题。按给定 schema 返回 JSON。"
         "页内证据只有标题片段和坐标。允许选 insufficient_evidence。不要根据书签臆测页内内容。"},
        {"role": "user", "content": json.dumps(cases, ensure_ascii=False) + "\n/no_think"},
    ]
    try:
        value = endpoint.complete(messages, schema=schema, max_tokens=430)
        content = value["choices"][0]["message"]["content"]
        result["raw_output"] = content
        data = json.loads(content)
        validate(data, schema)
        if {item["id"] for item in data["reviews"]} != set(ids):
            raise ValueError("Review IDs must exactly match submitted cases")
        result.update(status="completed", reviews=data["reviews"])
    except (RuntimeError, TimeoutError, ValueError) as error:
        result.update(status="failed", error=type(error).__name__)
    except ValidationError:
        result.update(status="failed", error="invalid_review_schema")
    return result


def write_summary(output, plan, validation):
    counts = plan["inventory"]["route_counts"]
    lines = ["# 考古报告整册格式诊断", "", f"来源为《{plan['source']['name']}》。", "",
             f"普查 {plan['inventory']['page_count']} 页。"
             f"建议 OCR {counts.get('ocr', 0)} 页、原生文字提取 {counts.get('native', 0)} 页、"
             f"空白 {counts.get('blank', 0)} 页。",
             f"版式归纳使用 {len(plan['samples'])} 页，留出 {len(validation['pages'])} 页单独核查。",
             "页段依据 PDF 书签提出，栏数与图注规律均需逐页确认。", "",
             "| PDF 物理页 | 书签分区 | 分区起点 | 已取证页 | 建议栏数 | 图表编号前缀 |",
             "| --- | --- | --- | --- | --- | --- |"]
    for row in plan["sections"]:
        title = "、".join(row["titles"]).replace("|", r"\|") or "待查"
        pages = "、".join(map(str, row["sample_pages"])) or "—"
        columns = row["column_suggestion"] or "待查"
        figures = "、".join(row["figure_prefixes"]) or "—"
        anchor = {"supported": "有原页证据", "needs_review": "待核对", "unobserved": "未抽样"}
        lines.append(f"| {row['start']}–{row['end']} | {title} | {anchor[row['anchor_status']]} | {pages} | {columns} | {figures} |")
    lines.extend(["", f"重复页眉规则 {len(plan['running_headers'])} 条。"
                  f"本地模型复核状态为 {plan['model_review']['status']}，建议保留供人工确认。"])
    if validation["checks"]:
        passed = sum(row["match"] for row in validation["checks"])
        lines.extend(["", f"留出页人工标注对照通过 {passed}/{len(validation['checks'])} 项。",
            "对照项、缺失证据与页段预测详见 validation.json。"])
    atomic_write(output / "format-plan.md", ("\n".join(lines) + "\n").encode("utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sample-budget", type=int, default=20)
    parser.add_argument("--sample-pages", type=page_numbers)
    parser.add_argument("--holdout-pages", type=page_numbers, default=[])
    parser.add_argument("--validation-labels", type=Path)
    parser.add_argument("--ocr-source", type=Path, action="append", default=[])
    parser.add_argument("--ocr-url", help="Optional loopback PaddleOCR-VL endpoint")
    layout = parser.add_mutually_exclusive_group()
    layout.add_argument("--layout-evidence", type=Path, help="Existing diagnostic layout worker directory")
    layout.add_argument("--layout-runtime", type=Path, help="Python runtime for a local layout and RapidOCR probe")
    parser.add_argument("--layout-dpi", type=int, default=150)
    parser.add_argument("--dpi", type=int, default=180)
    parser.add_argument("--review-model", action="store_true", help="Ask the local model about at most two ambiguous anchors")
    args = parser.parse_args()
    if not 1 <= args.sample_budget <= 60 or not all(96 <= dpi <= 300 for dpi in (args.dpi, args.layout_dpi)):
        parser.error("Choose 1–60 samples and 96–300 DPI")
    if not args.pdf.is_file():
        parser.error("PDF file is missing")
    if args.sample_pages and set(args.sample_pages).intersection(args.holdout_pages):
        parser.error("Training samples and holdout pages must be disjoint")
    expected = read_json(args.validation_labels) if args.validation_labels else {}
    if not set(expected).issubset({str(n) for n in args.holdout_pages}):
        parser.error("Validation labels must name holdout pages only")
    settings = load_settings()
    client = None
    endpoint = None
    if args.ocr_url:
        client = PaddleOcrClient({**settings, "OCR_BASE_URL": loopback(args.ocr_url)})
    if args.review_model:
        endpoint = OpenAIEndpoint(
            loopback(settings.get("LOCAL_LLM_BASE_URL", "http://127.0.0.1:18081/v1")),
            settings.get("LOCAL_LLM_MODEL", "Qwen3-4B-Q4_K_M.gguf"),
            settings.get("LOCAL_LLM_API_KEY"),
            settings.get("LOCAL_LLM_RESPONSE_FORMAT", "json_schema"), timeout=90, trust_env=False,
        )
    sha = file_hash(args.pdf)
    args.output.mkdir(parents=True, exist_ok=True)
    inventory, samples, holdouts, missing = [], [], [], []
    with pymupdf.open(args.pdf) as document:
        if not len(document):
            parser.error("PDF has no pages")
        if any(page > len(document) for page in (args.sample_pages or []) + args.holdout_pages):
            parser.error("Selected page is outside the PDF")
        outline, sections = outline_sections(document)
        selection = set(args.sample_pages or sample_sections(sections, args.holdout_pages, args.sample_budget))
        held = set(args.holdout_pages)
        layout_root = args.layout_evidence
        if args.layout_runtime:
            layout_root = args.output / "layout-evidence" / sha / str(args.layout_dpi)
            make_layout_request(document, selection | held, layout_root, args.layout_runtime, args.layout_dpi)
        quick = QuickEvidence(layout_root, args.output, args.layout_dpi) if layout_root else None
        for row, blocks in read_inventory(document, sections):
            inventory.append(row)
            page = row["page"]
            if page not in selection and page not in held:
                continue
            source = {"kind": "pdf_text"}
            size = row["size_pt"]
            if row["text_route"] == "ocr":
                result, path, problem = ocr_observation(
                    document, page, sha, args.output, args.ocr_source, None if quick else client, args.dpi)
                if result is None and quick:
                    result, path, problem = quick.read(document, page, sha)
                    if result is None and client:
                        result, path, problem = ocr_observation(
                            document, page, sha, args.output, [], client, args.dpi)
                if result is None:
                    missing.append({"page": page, "reason": problem})
                    continue
                source = {"kind": "ocr", "result": str(path.resolve()), "signature": result["signature"]}
                blocks, size = result["blocks"], result["image_size"]
            item = observe_layout(page, blocks, size, outline, source)
            item["text_route"] = row["text_route"]
            (samples if page in selection else holdouts).append(item)
        source_labels = document.get_page_labels()
    headers = recurring_headers(samples)
    section_plan = plan_sections(sections, samples)
    for item in samples + holdouts:
        item["headings"] = classify_headings(item, headers)
    cases = review_candidates(samples, section_plan)
    plan = {
        "schema_version": VERSION, "mode": "diagnostic", "source": {"name": args.pdf.stem, "sha256": sha},
        "inventory": {"page_count": len(inventory), "page_label_rules": source_labels,
                      "route_counts": dict(Counter(row["text_route"] for row in inventory)), "pages": inventory},
        "pdf_outline": outline, "sections": section_plan, "running_headers": headers,
        "format_patterns": format_patterns(samples),
        "requested_sample_pages": sorted(selection), "samples": samples,
        "missing_samples": [item for item in missing if item["page"] in selection],
        "model_review": review_cases(cases, endpoint), "apply_to_ingestion": False,
    }
    checks = validate_holdouts(holdouts, expected, headers, section_plan)
    validation = {
        "holdout_pages": sorted(held), "pages": holdouts,
        "missing": [item for item in missing if item["page"] in held],
        "unscored_pages": sorted(held.difference({int(n) for n in expected})),
        "checks_without_evidence": [int(n) for n in expected if not any(row["page"] == int(n) for row in holdouts)],
        "checks": checks, "production_acceptance": "pending",
    }
    atomic_json(args.output / "format-plan.json", plan)
    atomic_json(args.output / "validation.json", validation)
    write_summary(args.output, plan, validation)
    print(json.dumps({"pages": len(inventory), "samples": len(samples), "holdouts": len(holdouts),
                      "missing": missing, "model_review": plan["model_review"]["status"],
                      "report": str(args.output.resolve())}, ensure_ascii=False))


if __name__ == "__main__":
    main()
