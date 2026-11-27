"""Grounding provenance, coordinate conversion and table context regressions."""
import json

import pytest
from sqlalchemy import func, select

from test_ocr_review import library
from src.artifact_grounding import ground_artifacts
from src.db.models import AltoBlock, Canvas, Manifest, ReviewTask, Work
from src.db.session import get_session
from src.ingest.page_pipeline import file_hash
from src.model_api import OpenAIEndpoint
from src.region_models import ArtifactImageRegion
from src.review_workbench import review_detail, review_queue
from src.table_alignment import align_unit_contexts

SETTINGS = {'GROUNDING_BASE_URL': 'http://127.0.0.1:18083/v1', 'GROUNDING_MODEL': 'grounding-dino-tiny'}


def test_grounding_maps_source_coordinates_and_reuses_candidate_task(library, monkeypatch):
    engine, directory, ids = library
    calls = []

    def complete(self, messages, **options):
        calls.append(messages)
        return {'choices': [{'message': {'content': json.dumps({'regions': [
            {'label': 'bowl', 'bbox': [100, 200, 900, 800], 'score': .7},
        ]})}}]}

    monkeypatch.setattr(OpenAIEndpoint, 'complete', complete)
    parameters = {'canvas_id': ids['canvas'], 'expected_image_hash': file_hash(directory / 'page.png'),
                  'xywh': [20, 40, 200, 300]}
    result = ground_artifacts(engine, directory, [directory], SETTINGS, **parameters)
    assert result['candidates'][0]['xywh'] == [40, 100, 160, 180]
    assert not result['applied']
    assert ground_artifacts(engine, directory, [directory], SETTINGS, **parameters)['cached']
    assert len(calls) == 1
    with get_session(engine) as session:
        assert session.scalar(select(func.count()).select_from(ArtifactImageRegion)) == 0
        queue = review_queue(session, scope='figures', origin='ai')
        assert queue['total'] == 1
        detail = review_detail(session, result['review_task_id'])
        assert detail['special_action']['type'] == 'grounding'
        assert detail['source_available']
        assert detail['snapshot'][0]['candidates'][0]['xywh'] == [40, 100, 160, 180]


@pytest.mark.parametrize('scope', [[-1, 0, 40, 40], [0, 0, 301, 400], [1.5, 0, 50, 50]])
def test_grounding_rejects_out_of_page_requests(library, scope):
    engine, directory, ids = library
    with pytest.raises(ValueError):
        ground_artifacts(engine, directory, [directory], SETTINGS, canvas_id=ids['canvas'],
                         expected_image_hash=file_hash(directory / 'page.png'), xywh=scope)


def test_grounding_rejects_stale_source_and_invalid_model_bounds(library, monkeypatch):
    engine, directory, ids = library
    with pytest.raises(ValueError, match='原页图像已更新'):
        ground_artifacts(engine, directory, [directory], SETTINGS, canvas_id=ids['canvas'], expected_image_hash='stale')
    monkeypatch.setattr(OpenAIEndpoint, 'complete', lambda *args, **kwargs: {
        'choices': [{'message': {'content': json.dumps({'regions': [
            {'label': 'bowl', 'bbox': [900, 200, 100, 800], 'score': .7},
        ]})}}],
    })
    with pytest.raises(ValueError, match='无效裁框'):
        ground_artifacts(engine, directory, [directory], SETTINGS, canvas_id=ids['canvas'],
                         expected_image_hash=file_hash(directory / 'page.png'))
    with get_session(engine) as session:
        assert session.scalar(select(func.count()).select_from(ReviewTask)) == 0


def test_unit_contexts_keep_document_scope_and_exact_unit_boundaries(library):
    engine, _, ids = library
    with get_session(engine) as session:
        page = session.get(Canvas, ids['canvas'])
        page.manifest.work.metadata_json = {'source_namespace': 'context-test'}
        for order, kind, text in [(2, 'paragraph', '探方T10出土瓷片。'), (3, 'caption', 'T10器物图注'),
                                  (4, 'paragraph', 'T10地层剖面图')]:
            session.add(AltoBlock(canvas_id=page.id, alto_element_id='unit-' + str(order), block_type=kind,
                                  reading_order=order, x=20, y=80, w=200, h=30, content_text=text))
        other_work = Work(slug='unrelated-report', title='其他报告', metadata_json={'source_namespace': 'other'})
        session.add(other_work)
        session.flush()
        other_report = Manifest(work_id=other_work.id, volume_number=1, label='其他报告')
        session.add(other_report)
        session.flush()
        other_page = Canvas(manifest_id=other_report.id, sequence_index=1, scan_index=1,
                            width=300, height=400, iiif_image_service_id='other')
        session.add(other_page)
        session.flush()
        session.add(AltoBlock(canvas_id=other_page.id, alto_element_id='foreign-unit', block_type='paragraph',
                              reading_order=1, x=20, y=80, w=200, h=30, content_text='T10来自另一报告'))
    with get_session(engine) as session:
        detail = {'cells': [{'id': 'unit-1', 'text': 'T1', 'anchors': []},
                            {'id': 'unit-10', 'text': 'T10', 'anchors': []}]}
        result = align_unit_contexts(session, detail, 'context-test')
        by_unit = {item['unit']: item for item in result}
        assert by_unit['T1']['body_evidence_count'] == 1
        assert by_unit['T10']['body_evidence_count'] == 1
        assert by_unit['T10']['body_evidence'][0]['quote'] == '探方T10出土瓷片。'
        assert by_unit['T10']['match_level'] == 'excavation_unit'
