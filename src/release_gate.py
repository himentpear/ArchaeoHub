"""Fail-closed report release rehearsal; never mutate the source library."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

# All tables not listed here are protected byte-for-value, including catalog,
# artifacts, evidence, revisions, user crops and unknown future tables.
SCOPES = {
    **{t: "manifest_id = :m" for t in (
        "canvases", "index_entries", "graphic_runs", "graphic_objects",
        "iiif_ranges", "plates_figures", "rag_chunks", "toc_structure_runs", "review_tasks",
    )},
    **{t: "canvas_id IN (SELECT id FROM {db}.canvases WHERE manifest_id = :m)" for t in (
        "alto_pages", "alto_blocks", "alto_lines", "alto_tokens", "footnotes",
        "footnote_references", "graphic_fragments",
    )},
    "graphic_cells": """fragment_id IN (SELECT gf.id FROM {db}.graphic_fragments gf
        JOIN {db}.canvases c ON c.id=gf.canvas_id WHERE c.manifest_id = :m)""",
    "toc_node_proposals": "run_id IN (SELECT id FROM {db}.toc_structure_runs WHERE manifest_id = :m)",
}
REVISABLE = {
    "canvas": "canvases", "alto_block": "alto_blocks", "alto_line": "alto_lines",
    "artifact": "artifacts", "iiif_range": "iiif_ranges", "graphic_object": "graphic_objects",
}
RUBRIC = {"integrity": 20, "text": 25, "toc": 20, "graphics": 20, "safety": 15}
SAMPLE_MIN = {"text": 3, "tables": 2, "figures": 2}


def sha(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def snapshot(source: Path, destination: Path) -> None:
    if destination.exists():
        raise ValueError(f"Snapshot already exists: {destination}")
    with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as src:
        with sqlite3.connect(destination) as dst:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tables(db, name):
    return dict(db.execute(f"""select name,sql from {name}.sqlite_master
        where type='table' and name not like 'sqlite_%' and name not like 'fts_%'"""))


def _has_difference(db, name, predicate, manifest, left="main", right="base"):
    table = _q(name)
    lhs = predicate.format(db=left)
    rhs = predicate.format(db=right)
    return db.execute(f"""SELECT 1 FROM (SELECT * FROM {left}.{table} WHERE {lhs}
        EXCEPT SELECT * FROM {right}.{table} WHERE {rhs}) LIMIT 1""", {"m": manifest}).fetchone()


def _check_marks(assessment, pages):
    blockers = []
    marks = assessment.get("scores", {})
    if set(marks) != set(RUBRIC) or any(
        type(marks[k]) not in (int, float) or not 0 <= marks[k] <= v for k,v in RUBRIC.items()
    ):
        blockers.append("missing/invalid separate rubric scores")
    elif sum(marks.values()) < 85:
        blockers.append("score below 85")
    fixed = assessment.get("fixed_sample_pages", [])
    if not isinstance(fixed, list) or not fixed or any(type(p) is not int or not 1 <= p <= pages for p in fixed):
        blockers.append("fixed benchmark page list missing or invalid")
        fixed = []
    for name, minimum in SAMPLE_MIN.items():
        comparison = assessment.get("fixed_comparison", {}).get(name, {})
        if (comparison.get("no_regression") is not True
                or not isinstance(comparison.get("evidence_reference"),str)
                or not comparison["evidence_reference"].strip()):
            blockers.append(f"fixed {name} comparison not verified")
        group = assessment.get("holdout", {}).get(name, [])
        passed = {r["page"] for r in group if isinstance(r, dict) and type(r.get("page")) is int
                  and 1 <= r["page"] <= pages and r["page"] not in fixed
                  and isinstance(r.get("source_reference"), str) and r["source_reference"].strip()
                  and r.get("passed") is True}
        if len(passed) < minimum or any(not isinstance(r, dict) or r.get("passed") is not True for r in group):
            blockers.append(f"holdout {name} insufficient or failed")
    for k in ("critical_uncertainties", "unrecoverable_pages", "unresolved_timeouts"):
        if assessment.get(k) != []:
            blockers.append(f"{k} not closed")
    if assessment.get("text_no_regression") is not True or assessment.get("original_links_verified") is not True:
        blockers.append("text comparison or original links not verified")
    for k in ("text_pages", "graphics_pages"):
        items = assessment.get(k, [])
        if (not isinstance(items, list) or any(type(p) is not int for p in items)
                or sorted(items) != list(range(1, pages+1))):
            blockers.append(f"{k} does not cover the exact source page set")
    return blockers


def gate(baseline: Path, candidate: Path, manifest: str, assessment: dict,
         *, baseline_hash: str, candidate_hash: str) -> list[str]:
    problems = []
    for k, v in {"manifest_id": manifest, "baseline_sha256": baseline_hash,
                 "candidate_sha256": candidate_hash}.items():
        if assessment.get(k) != v:
            problems.append(f"assessment does not match {k}")
    with sqlite3.connect(candidate.resolve().as_uri()+"?mode=ro", uri=True) as db:
        db.execute("ATTACH ? AS base", (baseline.resolve().as_uri()+"?mode=ro",))
        if (db.execute("PRAGMA quick_check").fetchall() != [("ok",)]
                or db.execute("PRAGMA base.quick_check").fetchall() != [("ok",)]
                or db.execute("PRAGMA foreign_key_check").fetchone()):
            problems.append("database integrity/foreign key check failed")
        new, old = _tables(db,"main"), _tables(db,"base")
        if new != old or not {"manifests","canvases","alto_pages","revisions","review_tasks"} <= set(new):
            return problems + ["schema differs from baseline; migrate and re-snapshot first"]
        for name in sorted(new):
            scope = SCOPES.get(name)
            # Preserve manifest IDs, source paths and document count; version
            # activation swaps snapshots, not IDs or external bookmarks.
            predicate = f"({scope}) IS NOT TRUE" if scope else "1"
            if _has_difference(db,name,predicate,manifest) or _has_difference(db,name,predicate,manifest,"base","main"):
                problems.append(f"unrelated or protected rows changed: {name}")
        if _has_difference(db,"review_tasks",
            "manifest_id=:m AND (reviewer IS NOT NULL OR status NOT IN ('pending'))",manifest,"base","main"):
            problems.append("existing review decisions changed")
        for kind, table in REVISABLE.items():
            if table in new and _has_difference(db,table,
                f"id IN (SELECT entity_id FROM base.revisions WHERE entity_type='{kind}')",manifest,"base","main"):
                problems.append(f"revised record/evidence changed: {kind}")
        row = db.execute("select source_pdf_path,source_pdf_sha256,total_pages from manifests where id=?",(manifest,)).fetchone()
        if not row or not isinstance(row[2], int) or row[2] < 1:
            return problems + ["target manifest or page count missing"]
        source, digest, count = row
        if (not source or not Path(source).is_file() or sha(Path(source)) != digest
                or digest != assessment.get("source_pdf_sha256")):
            problems.append("source PDF missing, changed or not assessed")
        maps = db.execute("""select id,scan_index,pdf_page_index,image_storage_path from canvases
            where manifest_id=? order by scan_index""",(manifest,)).fetchall()
        oldmaps = db.execute("""select id,scan_index,pdf_page_index from base.canvases
            where manifest_id=? order by scan_index""",(manifest,)).fetchall()
        if [x[:3] for x in maps] != oldmaps or [x[1] for x in maps] != list(range(1,count+1)):
            problems.append("physical page bijection or existing page IDs changed")
        if any(not x[3] or not Path(x[3]).is_file() for x in maps):
            problems.append("one or more original page images missing")
        missing = db.execute("""select c.scan_index from canvases c
            where c.manifest_id=? and not exists(select 1 from alto_pages a where a.canvas_id=c.id)
            limit 5""",(manifest,)).fetchall()
        if missing:
            problems.append("one or more canvases have no text route")
        problems.extend(_check_marks(assessment,count))
    return problems


def _write_json(path, value):
    fd, name = tempfile.mkstemp(prefix=".gate-", dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump(value,f,ensure_ascii=False,indent=2,allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name,path)
    finally:
        Path(name).unlink(missing_ok=True)


def make_rehearsal(baseline, candidate, manifest, assessment, out):
    baseline, candidate, out = (Path(x).resolve() for x in (baseline,candidate,out))
    if baseline == candidate:
        raise ValueError("baseline and prepared candidate must be separate")
    # Fresh directory only: no writing in the source/production DB location.
    out.mkdir(parents=False,exist_ok=False)
    old, new = out/"previous.db", out/"candidate.db"
    before = (sha(baseline),sha(candidate))
    wals = [f.with_name(f.name+"-wal") for f in (baseline,candidate)]
    dirty_before = [w.exists() and w.stat().st_size > 0 for w in wals]
    snapshot(baseline,old)
    snapshot(candidate,new)
    old_hash, new_hash = sha(old), sha(new)
    try:
        blockers = gate(old,new,manifest,assessment,baseline_hash=before[0],candidate_hash=before[1])
        if before != (sha(baseline),sha(candidate)):
            blockers.append("input database changed while snapshotting")
        # Reject live WAL changes since the assessment, even if the base DB's
        # bytes have not yet been checkpointed. Require quiescent snapshots.
        for f, wal, dirty in zip((baseline,candidate),wals,dirty_before):
            if dirty or (wal.exists() and wal.stat().st_size):
                blockers.append(f"uncheckpointed input snapshot: {f.name}")
    except (sqlite3.Error, TypeError, ValueError, KeyError, AttributeError, OSError) as e:
        blockers = [f"invalid release data: {e}"]
    result = dict(manifest_id=manifest, blockers=blockers, rehearsal_only=True,
                  previous_sha256=old_hash, candidate_sha256=new_hash)
    _write_json(out/"decision.json",result)
    _write_json(out/"active.json",{"slot":"previous","sha256":old_hash})
    return result


def select_rehearsal(out, *, rollback=False):
    out = Path(out).resolve()
    decision = json.loads((out/"decision.json").read_text(encoding="utf-8"))
    if decision.get("rehearsal_only") is not True or (not rollback and decision.get("blockers") != []):
        raise ValueError("release gate did not pass")
    slot = "previous" if rollback else "candidate"
    digest = decision[f"{slot}_sha256"]
    path = out/f"{slot}.db"
    if sha(path) != digest:
        raise ValueError("release snapshot has changed")
    wal = path.with_name(path.name+"-wal")
    if wal.exists() and wal.stat().st_size:
        raise ValueError("release snapshot has uncheckpointed changes")
    _write_json(out/"active.json",{"slot":slot,"sha256":digest})
    return path


def open_preview(out, preview):
    """Materialize the selected version for the existing local library server."""
    out,preview = Path(out).resolve(),Path(preview).resolve()
    decision = json.loads((out/"decision.json").read_text(encoding="utf-8"))
    pointer = json.loads((out/"active.json").read_text(encoding="utf-8"))
    slot = pointer.get("slot")
    if (decision.get("rehearsal_only") is not True or slot not in ("previous","candidate")
            or (slot=="candidate" and decision.get("blockers") != [])
            or pointer.get("sha256") != decision.get(f"{slot}_sha256")):
        raise ValueError("invalid rehearsal pointer")
    source = out/f"{slot}.db"
    wal = source.with_name(source.name+"-wal")
    if sha(source)!=pointer["sha256"] or (wal.exists() and wal.stat().st_size):
        raise ValueError("release snapshot has changed")
    preview.mkdir(parents=False,exist_ok=False)
    snapshot(source,preview/"library.db")
    return preview
