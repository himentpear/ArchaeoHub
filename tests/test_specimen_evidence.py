"""One geometry-aware evidence path for import, attributes and corrections."""
from types import SimpleNamespace

import pymupdf
from sqlalchemy import select

from src.artifact_attributes import enrich_artifact_attributes
from src.db.models import (AltoLine, Artifact, ArtifactAttributeCandidate, ArtifactOccurrence,
                           Canvas, ProvenanceAnchor, ReviewTask)
from src.db.session import get_session, init_db
from src.ingest.digital_pdf_ingestor import DigitalPdfIngestor, ExtractedLine, ExtractedPageData
from src.review import resolve_review
from src.specimen_evidence import PageEvidence, identity_spans
from src.specimen_identity import specimen_identity_key


def row(text, x, y, ident):
    return SimpleNamespace(content_text=text, x=x, y=y, w=210, h=20,
                           id=ident, canvas_id="a", line_index=ident)


def test_composite_grammar_is_independent_of_report_and_preserves_qualifiers():
    assert [s["text"] for s in identity_spans("标本TG808⑦ ZX：946-1。")] == ["TG808⑦ ZX：946-1"]
    assert specimen_identity_key("ＴＧ808 ⑦ ZX：946-1") == "TG808⑦ZX:946-1"
    assert all(specimen_identity_key(value) != "TG808⑦ZX:946-1"
               for value in ("TG808⑥ZX:946-1", "TG808⑦ZX:946", "TG808⑦YQ:946-1"))
    assert identity_spans("出自K8，不是器号。") == []


def test_wrap_skips_other_column_but_never_joins_another_column_or_skips_local_prose():
    head = row("标本T3349", 20, 100, 1)
    other = row("⑧:11", 450, 120, 2)
    own = row("⑦:9，灰陶。", 20, 130, 3)
    healed, = PageEvidence([head, other, own]).identities()
    assert healed.code == "T3349⑦:9"
    assert [p.line.id for p in healed.pieces] == [1, 3]
    both = PageEvidence([head, other, row("这句是同栏正文。", 20, 117, 4), own]).identities()
    assert [(e.kind, e.alternatives) for e in both] == [("review", ())]
    assert [e.kind for e in PageEvidence([head, other]).identities()] == ["review"]


def test_two_plausible_local_continuations_go_to_review():
    head = row("标本T3349", 20, 100, 1)
    first = row("⑥:7，灰陶。", 20, 120, 2)
    second = row("⑦:7，灰陶。", 23, 123, 3)
    item, = PageEvidence([head, first, second]).identities()
    assert item.kind == "review"
    assert set(item.alternatives) == {"T3349⑥:7", "T3349⑦:7"}


def test_import_and_review_use_same_wrap_and_source_coordinates(tmp_path):
    pdf = tmp_path / "page.pdf"
    with pymupdf.open() as doc:
        doc.new_page(width=400, height=650)
        doc.save(pdf)
    lines = [ExtractedLine("2. 侈口罐（T3349", 45, 170, 130, 12, 11),
             ExtractedLine("⑧:11）", 260, 182, 120, 12, 11),
             ExtractedLine("⑦:9）", 46, 187, 128, 12, 11),
             ExtractedLine("3. 铜面罩（TG808⑦ZX:946-1）", 46, 230, 126, 12, 11)]
    page = ExtractedPageData(1, 0, "1", 400, 650, 0, lines=lines, detected_page_no_raw="1")
    engine = init_db(f"sqlite:///{(tmp_path / 'proof.db').as_posix()}")
    try:
        with get_session(engine) as session:
            stats = DigitalPdfIngestor(session).ingest_pdf(pdf, "test-evidence", "试验", prepared_pages=[page])
            mid = stats["manifest_id"]
            enrich_artifact_attributes(session, mid)
            old = session.scalar(select(Artifact).where(Artifact.artifact_no == "T3349⑦:9"))
            assert old is not None and old.artifact_type == "侈口罐"
            type_candidate = session.scalar(select(ArtifactAttributeCandidate).where(
                ArtifactAttributeCandidate.artifact_id == old.id,
                ArtifactAttributeCandidate.field_name == "artifact_type"))
            occ = session.scalar(select(ArtifactOccurrence).where(ArtifactOccurrence.artifact_id == old.id))
            anchor = session.scalar(select(ProvenanceAnchor).where(
                ProvenanceAnchor.source_entity_type == "artifact_occurrence",
                ProvenanceAnchor.source_entity_id == str(occ.id)))
            assert anchor.verbatim_quote == "T3349\n⑦:9"
            assert [x["line_id"] for x in anchor.highlight_boxes] == [
                b["line_id"] for b in type_candidate.evidence if b["role"] == "binding"]
            target = session.scalar(select(AltoLine).where(AltoLine.content_text == "⑦:9）"))
            canvas = session.get(Canvas, target.canvas_id)
            task = ReviewTask(manifest_id=mid, canvas_id=canvas.id, target_type="ocr",
                              target_id=target.id, risk_type="manual_test", description="层号核对")
            session.add(task)
            session.flush()
            old_occ = occ.id
            resolve_review(session, task.id, actor="reviewer", note="依据原版原页确认圈号与标本号",
                           status="approved", expected_revision=canvas.revision_no,
                           line_id=target.id, text="⑦:29）")
            new = session.scalar(select(Artifact).where(Artifact.artifact_no == "T3349⑦:29"))
            assert new is not None and new.id != old.id
            assert session.get(ArtifactOccurrence, old_occ) is None or not session.scalar(
                select(ArtifactOccurrence.id).where(ArtifactOccurrence.artifact_id == old.id))
            assert type_candidate.status == "stale"
            enrich_artifact_attributes(session, mid)
            assert new.artifact_type == "侈口罐"
    finally:
        engine.dispose()


def test_unfamiliar_code_with_explicit_anchor_is_kept_for_review_only():
    items = PageEvidence([row("标本XY3（9）AQ：77，铜器。", 10, 100, 1),
                          row("标本2，未写编号。", 10, 125, 2)]).identities()
    item, = items
    assert item.kind == "review" and item.code == "XY3（9）AQ：77"
    assert item.pieces[0].quote == item.code
