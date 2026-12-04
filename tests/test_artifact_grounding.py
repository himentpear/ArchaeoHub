"""Grounding provenance, coordinate conversion and table context regressions."""
import json
from PIL import Image, ImageDraw

import pytest
from PIL import Image
from sqlalchemy import func, select

from test_ocr_review import library
from src.artifact_grounding import ground_artifacts, grounding_profile, locate_candidates, suppress_panel_boxes
from src.db.models import AltoBlock, Canvas, Manifest, ReviewTask, Work
from src.db.session import get_session
from src.ingest.page_pipeline import file_hash
from src.local_boundary import comparable_ocr_text, image_panels, mask_outside_panels, refine_text_edges
from src.model_api import OpenAIEndpoint
from src.numbered_figure import caption_entries, match_numbered_views, numbered_scope
from src.region_models import ArtifactImageRegion
from src.review_workbench import review_detail, review_queue
from src.table_alignment import align_unit_contexts

SETTINGS = {'GROUNDING_BASE_URL': 'http://127.0.0.1:18083/v1', 'GROUNDING_MODEL': 'grounding-dino-tiny'}


def test_layout_panels_are_source_bound_and_mask_only_the_inference_copy(tmp_path):
    image_path = tmp_path / "images" / "00001.jpg"
    (tmp_path / "pages").mkdir()
    (tmp_path / "pages" / "00001.json").write_text(json.dumps({
        "image_sha256": "source", "page": {
            "width_pt": 50, "height_pt": 75,
            "regions": [{"category": "image", "bbox_pt": [5, 10, 45, 60]}],
        },
    }))
    assert image_panels(image_path, "stale", 100, 150, [0, 0, 100, 150]) == []
    panels = image_panels(image_path, "source", 100, 150, [0, 0, 100, 150])
    assert panels == [(10, 20, 90, 120)]
    original = Image.new("RGB", (100, 150), "black")
    masked = mask_outside_panels(original, panels, (0, 0))
    assert masked.getpixel((0, 0)) == (255, 255, 255)
    assert masked.getpixel((10, 20)) == original.getpixel((0, 0)) == (0, 0, 0)


def test_spotting_preserves_polygon_and_keeps_disagreement_unconfirmed():
    class Spotter:
        def recognize(self, data, *, task, max_tokens):
            assert task == "spotting"
            return {"raw_result": {"spotting_res": {
                "rec_texts": ["第②层"], "rec_polys": [[[20, 16], [90, 16], [90, 31], [20, 31]]],
            }}}

    checks = refine_text_edges(Image.new("RGB", (200, 200)), (100, 100),
                              [((10, 11, 60, 35), "第 $ ^{①} $层")], [(20, 30, 60, 75)], Spotter())
    assert checks[0]["status"] == "review"
    assert checks[0]["lines"][0]["polygon"][0] == [10, 11]


def test_local_ocr_comparison_ignores_punctuation_width_and_preserves_layers():
    assert comparable_ocr_text("碗（BY24T5 ⑦∶1）") == comparable_ocr_text("碗 (BY24T5⑦:1)")
    assert comparable_ocr_text("碗（BY24T5⑦:1）") != comparable_ocr_text("碗（BY24T5⑧:1）")


def test_numbered_figure_uses_the_printed_digits_and_recovers_undetected_sections():
    image = Image.new("RGB", (1000, 900), "white")
    draw = ImageDraw.Draw(image)
    draw.ellipse((110, 130, 242, 265), outline="black", width=3)
    draw.rectangle((115, 283, 242, 338), outline="black", width=3)
    draw.rectangle((174, 352, 179, 363), fill="black")
    draw.ellipse((451, 133, 594, 265), outline="black", width=3)
    draw.rectangle((448, 283, 598, 343), outline="black", width=3)
    draw.rectangle((520, 357, 526, 369), fill="black")
    # A similarly sized scale digit immediately above its ruler stays outside the matching input.
    draw.rectangle((166, 460, 222, 495), outline="black", width=3)
    draw.rectangle((191, 507, 196, 520), fill="black")
    draw.line((113, 531, 325, 531), fill="black", width=2)
    lines = [
        ((390, 580, 610, 602), "图二三 窑炉采集品图"),
        ((88, 606, 780, 629), "1、2. 碗（BY15下：10、14）"),
    ]
    plan = numbered_scope(lines, [60, 105, 780, 454], image.size)
    assert plan["bounds"][-1] == 580
    raw = [((451, 133, 595, 266), {"score": .5, "label": "bowl", "xywh": [451, 133, 144, 133]}),
           ((110, 130, 243, 266), {"score": .4, "label": "bowl", "xywh": [110, 130, 133, 136]}),
           ((132, 157, 212, 227), {"score": .3, "label": "disc", "xywh": [132, 157, 80, 70]}),
           ((166, 460, 223, 496), {"score": .6, "label": "plate", "xywh": [166, 460, 57, 36]})]

    class NumberOCR:
        def recognize(self, strip, *, task, max_tokens):
            from io import BytesIO
            assert task == "text"
            assert Image.open(BytesIO(strip)).width == 140
            return {"markdown": "2 1"}

    first, second, unnumbered = match_numbered_views(image, plan, raw, NumberOCR())
    assert (first["figure_label"], first["artifact_no"], first["number_xywh"][0]) == ("1", "BY15下：10", 520)
    assert (second["figure_label"], second["artifact_no"], second["number_xywh"][0]) == ("2", "BY15下：14", 174)
    assert len(first["views"]) == len(second["views"]) == 2
    assert first["xywh"][1] + first["xywh"][3] < first["number_xywh"][1]
    assert "figure_label" not in unnumbered


def test_ambiguous_caption_does_not_assign_a_specimen_number():
    assert caption_entries("1、2. 碗（BY15下：10）") == {
        "1": {"artifact_no": None, "caption": "1、2. 碗（BY15下：10）"},
        "2": {"artifact_no": None, "caption": "1、2. 碗（BY15下：10）"},
    }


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


def test_detection_profile_invalidates_cache(library, monkeypatch):
    engine, directory, ids = library
    thresholds = []

    def complete(self, messages, *, extra, **options):
        thresholds.append(extra.get('box_threshold'))
        return {'choices': [{'message': {'content': '{"regions":[]}'}}]}

    monkeypatch.setattr(OpenAIEndpoint, 'complete', complete)
    parameters = {'canvas_id': ids['canvas'], 'expected_image_hash': file_hash(directory / 'page.png')}
    baseline = ground_artifacts(engine, directory, [directory], {**SETTINGS, 'GROUNDING_PROFILE': 'baseline'},
                                **parameters)
    settings = {**SETTINGS, 'GROUNDING_PROFILE': 'line'}
    changed = ground_artifacts(engine, directory, [directory], settings, **parameters)
    assert changed['id'] != baseline['id']
    assert changed['detection_profile']['name'] == 'line'
    assert ground_artifacts(engine, directory, [directory], settings, **parameters)['cached']
    assert thresholds == [None, .18]


def test_only_local_grounding_dino_uses_lower_threshold_by_default():
    profile = grounding_profile(SETTINGS)
    assert profile['box_threshold'] == .15 and profile['suppress_panel_boxes']
    remote = {**SETTINGS, 'GROUNDING_BASE_URL': 'https://vision.example.org/v1'}
    assert grounding_profile(remote)['box_threshold'] is None


def test_suppressing_panel_does_not_remove_a_single_large_specimen():
    scope = [0, 0, 100, 100]
    large, first, second, third = [
        {'xywh': box} for box in ([2, 2, 96, 96], [10, 10, 20, 20], [35, 15, 18, 20], [30, 60, 15, 15])
    ]
    assert suppress_panel_boxes([large, first, second], scope) == [large, first, second]
    assert suppress_panel_boxes([large, first, second, third], scope) == [first, second, third]


def test_tiled_detection_deduplicates_and_discards_cut_boxes(monkeypatch):
    def region(coords, score):
        return {'label': 'bowl', 'bbox': coords, 'score': score}

    batches = iter([
        [region([100, 100, 300, 200], .7)],
        [region([100, 250, 300, 500], .6), region([500, 750, 700, 1000], .9)],
        [region([500, 400, 700, 600], .65)],
        [],
    ])

    def complete(self, messages, **options):
        return {'choices': [{'message': {'content': json.dumps({'regions': next(batches)})}}]}

    monkeypatch.setattr(OpenAIEndpoint, 'complete', complete)
    endpoint = OpenAIEndpoint(SETTINGS['GROUNDING_BASE_URL'], SETTINGS['GROUNDING_MODEL'])
    candidates = locate_candidates(endpoint, Image.new('RGB', (900, 1200)), [100, 100, 600, 1000],
                                   grounding_profile(SETTINGS, 'tiled'))
    assert [item['xywh'] for item in candidates] == [[160, 200, 120, 100], [400, 555, 120, 85]]


def test_grounding_expands_a_text_only_scope_and_excludes_text_detections(library, monkeypatch):
    engine, directory, ids = library
    monkeypatch.setattr(OpenAIEndpoint, 'complete', lambda *args, **kwargs: {
        'choices': [{'message': {'content': json.dumps({'regions': [
            {'label': 'artifact', 'bbox': [200, 75, 400, 110], 'score': .9},
            {'label': 'bowl', 'bbox': [250, 100, 750, 650], 'score': .7},
        ]})}}],
    })
    parameters = {'canvas_id': ids['canvas'], 'expected_image_hash': file_hash(directory / 'page.png')}
    result = ground_artifacts(engine, directory, [directory], SETTINGS, **parameters, xywh=[20, 20, 240, 30])
    assert result['xywh'] == [0, 0, 300, 400]
    assert [(candidate['label'], candidate['xywh']) for candidate in result['candidates']] == [
        ('bowl', [75, 40, 150, 220]),
    ]
    assert ground_artifacts(engine, directory, [directory], SETTINGS, **parameters)['cached']


def test_grounding_excludes_a_box_combining_disjoint_views_and_text(library, monkeypatch):
    engine, directory, ids = library
    monkeypatch.setattr(OpenAIEndpoint, 'complete', lambda *args, **kwargs: {
        'choices': [{'message': {'content': json.dumps({'regions': [
            {'label': 'pottery', 'bbox': [0, 40, 970, 880], 'score': .9},
            {'label': 'bowl', 'bbox': [100, 200, 400, 450], 'score': .7},
            {'label': 'plate', 'bbox': [550, 500, 870, 800], 'score': .6},
        ]})}}],
    })
    result = ground_artifacts(engine, directory, [directory], SETTINGS, canvas_id=ids['canvas'],
                              expected_image_hash=file_hash(directory / 'page.png'))
    assert [candidate['label'] for candidate in result['candidates']] == ['bowl', 'plate']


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
