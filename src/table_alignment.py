"""Specimen-bound table/body comparison with field-level source evidence."""
import re
from collections import defaultdict

from sqlalchemy import select

from src.alto.parser import AltoIngestor
from src.artifact_attributes import LABELS, collect_units, measurement_assertions, normalize_code, source_piece, value_key
from src.artifact_identity import identity_state, work_namespace
from src.db.models import AltoBlock, Artifact, Canvas, Manifest, Work
from src.graphics.service import object_detail
from src.source_types import source_type

UNIT_PATTERN = re.compile(r'(?<![A-Za-z0-9])(?:T|TG|H|Y|F)\d+(?![A-Za-z0-9])', re.I)


def body_context_index(session, namespace):
    indexes = session.info.setdefault('table_body_context_indexes', {})
    if namespace in indexes:
        return indexes[namespace]
    reports = [report.id for report in session.scalars(select(Manifest))
               if work_namespace(report.work) == namespace]
    index = defaultdict(list)
    regions = {}
    from src.graphics.context import covered, published_regions
    rows = session.execute(select(AltoBlock, Canvas).join(Canvas, AltoBlock.canvas_id == Canvas.id).where(
        Canvas.manifest_id.in_(reports), AltoBlock.block_type.in_(['paragraph', 'text', 'body']),
    ).order_by(Canvas.manifest_id, Canvas.scan_index, AltoBlock.reading_order))
    for block, page in rows:
        text = block.resolve_display_text() or ''
        matches = list(UNIT_PATTERN.finditer(text))
        if not matches or source_type(block.block_type, text=text) != 'body':
            continue
        if not re.search(r'[。！？]', text) and not (len(text) > 30 and re.search(r'标本|出土|位于|发掘', text)):
            continue
        if page.id not in regions:
            regions[page.id] = published_regions(session, page.id)
        if covered([block.x, block.y, block.w, block.h], regions[page.id]):
            continue
        seen = set()
        for match in matches:
            unit = match[0].upper()
            if unit in seen:
                continue
            seen.add(unit)
            start, end = max(0, match.start() - 70), min(len(text), match.end() + 130)
            index[unit].append(source_piece(block, page, start, end, role='excavation_unit_context'))
    indexes[namespace] = index
    return index


def align_unit_contexts(session, detail, namespace):
    table_units = defaultdict(list)
    for cell in detail['cells']:
        if cell.get('repeated_header') or cell.get('joined_into'):
            continue
        for unit in {match[0].upper() for match in UNIT_PATTERN.finditer(cell['text'])}:
            table_units[unit].append({'cell_id': cell['id'], 'quote': cell['text'], 'anchors': cell['anchors']})
    if not table_units:
        return []
    index = body_context_index(session, namespace)
    return [{'unit': unit, 'table_sources': sources, 'body_evidence': index[unit][:20],
             'body_evidence_count': len(index[unit]), 'match_level': 'excavation_unit',
             'status': 'context_found' if index[unit] else 'unmatched'}
            for unit, sources in sorted(table_units.items())]


def cell_measurements(cell):
    text = cell["text"]
    found = list(measurement_assertions(text))
    if found:
        return [(name, value) for name, value, _, _ in found]
    header = " ".join(value for value in cell.get("header_path", []) if isinstance(value, str))
    label = next((value for value in LABELS if value in header), None)
    unit = re.search(r"厘米|毫米|cm|mm|米|(?<![A-Za-z])m(?![A-Za-z])", header, re.I)
    if not label or not unit:
        return []
    return [(name, value) for name, value, _, _ in measurement_assertions(label + text + unit[0])]


def align_table(session, object_id, *, limit=200, offset=0):
    if not 1 <= limit <= 500:
        raise ValueError("Invalid row limit")
    if type(offset) is not int or offset<0:raise ValueError('Invalid row offset')
    detail = object_detail(session, object_id)
    if detail["category"] != "table" or detail["status"] in {"rejected", "superseded"}:
        raise ValueError("Select an active table")
    manifest = session.get(Manifest, detail["manifest_id"])
    namespace = work_namespace(manifest.work)
    by_code = defaultdict(list)
    for artifact, work in session.execute(select(Artifact, Work).join(Work, Artifact.work_id == Work.id)):
        if work_namespace(work) != namespace:
            continue
        identity = identity_state(artifact)
        for code in {normalize_code(artifact.artifact_no), normalize_code(identity["artifact_no"])}:
            by_code[code].append(artifact)
    grouped = defaultdict(list)
    for cell in detail["cells"]:
        if not cell["repeated_header"] and not cell.get("joined_into"):
            grouped[(cell["fragment_id"], cell["source_row"])].append(cell)
    rows = []
    for (fragment_id, row_index), cells in grouped.items():
        codes = sorted({normalize_code(code) for cell in cells for code in AltoIngestor.extract_artifact_codes(cell["text"])})
        if codes:
            rows.append({"fragment_id": fragment_id, "row": row_index, "codes": codes,
                         "cells": cells, "artifacts": by_code.get(codes[0], []) if len(codes) == 1 else []})
    selected = rows[offset:offset+limit]
    target_ids = {artifact.id for row in selected for artifact in row["artifacts"]}
    works = {artifact.work_id for row in selected for artifact in row["artifacts"]}
    descriptions = defaultdict(list)
    for report in session.scalars(select(Manifest).where(Manifest.work_id.in_(works))):
        for unit in collect_units(session, report.id):
            if unit.artifact_id in target_ids and unit.kind == "description":
                for name, value, start, end in measurement_assertions(unit.text):
                    descriptions[unit.artifact_id].append({"field": name, "value": value,
                        "evidence": unit.spans(start, end), "binding": unit.binding()})
    output = []
    for row in selected:
        identities = {(normalize_code(identity_state(a)["artifact_no"]), identity_state(a)["disambiguation"])
                      for a in row["artifacts"]}
        ambiguous = len(row["codes"]) > 1 or len(identities) > 1
        assertions = [{"cell_id": cell["id"], "field": name, "value": value, "anchors": cell["anchors"]}
                      for cell in row["cells"] for name, value in cell_measurements(cell)]
        comparisons = []
        if not ambiguous:
            for assertion in assertions:
                evidence = [item for artifact in row["artifacts"] for item in descriptions[artifact.id]
                            if item["field"] == assertion["field"]]
                for item in evidence:
                    comparisons.append({"field": assertion["field"], "table": assertion,
                        "body": item, "status": "agree" if value_key(assertion["value"]) == value_key(item["value"]) else "conflict"})
        output.append({"row": row["row"], "fragment_id": row["fragment_id"], "codes": row["codes"],
            "status": "ambiguous" if ambiguous else "linked" if row["artifacts"] else "unmatched",
            "artifact_ids": [a.id for a in row["artifacts"]],
            "cells": [{key:cell[key] for key in ("id", "text", "column", "header_path", "anchors")} for cell in row["cells"]],
            "table_measurements": assertions, "comparisons": comparisons,
            "conflicts": sum(item["status"] == "conflict" for item in comparisons)})
    contexts = align_unit_contexts(session, detail, namespace) if offset == 0 else []
    return {"object_id": object_id, "published": detail["published"], "table_revision": detail["revision"],
            "total_rows": len(grouped), "identifier_rows": len(rows), "processed_rows": len(output),
            "remaining_rows": max(0, len(rows) - offset - limit), "offset":offset,"rows": output,
            "conflicts": sum(row["conflicts"] for row in output),
            "ambiguous_rows": sum(row["status"] == "ambiguous" for row in output),
            'context_units': contexts, 'context_matched_units': sum(bool(item['body_evidence_count']) for item in contexts),
            'context_reference_count': sum(item['body_evidence_count'] for item in contexts)}
