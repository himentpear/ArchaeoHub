import pymupdf
import pytest
from sqlalchemy import select

from src.alto.parser import AltoIngestor
from src.db.models import Artifact, ArtifactOccurrence, Canvas, IndexEntry
from src.db.session import get_session, init_db
from src.ingest.digital_pdf_ingestor import (
    DigitalPdfIngestor,
    ExtractedLine,
    ExtractedPageData,
)
from src.specimen_identity import specimen_identity_key


@pytest.mark.parametrize("variant", ["Ｔ５③：１３", "T5③ ∶ 13", "T5③︰13", "T5③﹕13"])
def test_only_typographic_variants_share_key(variant):
    assert specimen_identity_key(variant) == "T5③:13"
    text = f"标本{variant}，陶片。"
    span, = [item for item in AltoIngestor.extract_protected_spans(text)
             if item["type"] == "ARTIFACT_ID"]
    assert span["text"] == text[span["start"]:span["end"]] == variant


@pytest.mark.parametrize("different", [
    "T5④:13", "T53:13", "T5③:013", "T5③:13-1", "T5③:13①", "T5③a:13",
    "T5③A:13", "T5:13", "T6③:13", "T5③:\n13",
])
def test_never_drop_layer_suffix_unit_or_rejoin_lines(different):
    assert specimen_identity_key(different) != "T5③:13"
    assert specimen_identity_key("T5③a:13") != specimen_identity_key("T5③A:13")


def test_import_combines_format_aliases_but_keeps_raw_pages_and_separate_reports(tmp_path):
    pdf = tmp_path / "specimens.pdf"
    with pymupdf.open() as doc:
        for _ in range(2):
            doc.new_page(width=400, height=600)
        doc.save(pdf)

    def prepared():
        lines = [["标本T5③：13，陶瓶。", "标本T5④:13。"],
                 ["标本Ｔ５③ ∶ １３。", "标本T5③:13-1。", "标本T5③:013。"]]
        return [ExtractedPageData(
            i+1, i, str(i+1), 400, 600, 0,
            lines=[ExtractedLine(txt, 60, 120 + j*35, 260, 16, 12)
                   for j, txt in enumerate(texts)],
            detected_page_no_raw=str(i+1),
        ) for i, texts in enumerate(lines)]

    engine = init_db(f"sqlite:///{(tmp_path / 'library.db').as_posix()}")
    try:
        for slug in ("report-a", "report-b"):
            with get_session(engine) as session:
                stats = DigitalPdfIngestor(session).ingest_pdf(pdf, slug, slug, prepared_pages=prepared())
                assert stats["artifacts_count"] == stats["index_entries_count"] == 4
                assert stats["artifact_occurrences_count"] == 5
                indexed = list(session.scalars(select(IndexEntry).where(
                    IndexEntry.manifest_id == stats["manifest_id"],
                    IndexEntry.index_type == "artifact",
                )))
                card = session.get(Artifact, next(i.target_id for i in indexed if i.key == "T5③：13"))
                assert card.artifact_no == "T5③：13"
                assert card.excavation_unit == "T5③"
                occ = list(session.execute(
                    select(ArtifactOccurrence, Canvas.scan_index).join(Canvas)
                    .where(ArtifactOccurrence.artifact_id == card.id).order_by(Canvas.scan_index)
                ))
                assert [i for _, i in occ] == [1, 2]
                assert all(o.target_xywh for o, _ in occ)
                assert "T5③：13" in occ[0][0].context_snippet
                assert "Ｔ５③ ∶ １３" in occ[1][0].context_snippet
        with get_session(engine) as session:
            cards = list(session.scalars(select(Artifact).where(Artifact.artifact_no == "T5③：13")))
            assert len(cards) == 2
            assert len({c.work_id for c in cards}) == 2
    finally:
        engine.dispose()
