"""Crop type rules and numbered-caption evidence must preserve source identity."""

from types import SimpleNamespace

import numpy as np
from PIL import Image, ImageDraw
import pytest

from test_ocr_review import library
from src.artifact_crop_context import caption_entries, crop_context, match_number, media_evidence, numbered_entries
from src.artifact_regions import list_regions, save_region
from src.db.models import AltoLine, Artifact, Canvas, PlateFigure
from src.db.session import get_session
from src.ingest.page_pipeline import file_hash
from src.numbered_crops import guided_line_candidates
from src.figure_scale import ruler_labels, ruler_lines


def test_media_rules_keep_empty_evidence_uncertain():
    drawing = Image.new('RGB', (100, 100), 'white')
    ImageDraw.Draw(drawing).rectangle((10, 10, 90, 90), outline='black', width=2)
    assert media_evidence(drawing)['type'] == 'line_drawing'
    assert media_evidence(Image.new('RGB', (100, 100), '#95593b'))['type'] == 'photo'
    assert media_evidence(Image.new('RGB', (100, 100), 'white'), 'line_drawing')['type'] is None


def test_caption_ranges_and_geometry_do_not_guess_between_numbers():
    items = numbered_entries('1～3. 灰陶盘（T1∶2） 4. 白瓷碗（T1∶3）')
    assert [item['number'] for item in items] == ['1', '2', '3', '4']
    assert items[2]['text'] == '灰陶盘（T1∶2）'
    anchors = [{'point': [142, 130], 'number': '1'}, {'point': [157, 130], 'number': '2'}]
    assert match_number([100, 50, 100, 70], anchors) is None
    assert match_number([100, 50, 100, 70], anchors[:1]) == '1'


def test_caption_evidence_survives_crop_revision(library):
    engine, directory, ids = library
    image_hash = file_hash(directory / 'page.png')
    with get_session(engine) as session:
        canvas = session.get(Canvas, ids['canvas'])
        block_id = session.get(AltoLine, ids['line']).block_id
        figure = PlateFigure(manifest_id=canvas.manifest_id, canvas_id=canvas.id, figure_number='图3.2.25',
                             caption_text='图3.2.25 青花杯', crop_x=20, crop_y=75, crop_w=245, crop_h=150)
        artifact = Artifact(work_id=canvas.manifest.work_id, artifact_no='T1∶1')
        session.add_all([figure, artifact])
        for index, (text, y) in enumerate([
            ('1', 200), ('图3.2.25 青花杯', 230), ('1. 口沿（T1∶1） 2. 杯底（T1∶2）', 249),
            ('图3.2.26 下一张图', 272), ('3. 不属于当前图（T3∶1）', 291),
        ], 1):
            session.add(AltoLine(canvas_id=canvas.id, block_id=block_id, alto_element_id=f'fig-line-{index}',
                                 line_index=index, x=135, y=y, w=15 if index == 1 else 120, h=15, content_text=text))
        session.flush()
        figure_id, artifact_id = figure.id, artifact.id
        assert [entry['number'] for entry in caption_entries(session, figure)] == ['1', '2']
    payload = {'artifact_id': artifact_id, 'canvas_id': ids['canvas'], 'expected_image_hash': image_hash,
               'xywh': [95, 115, 100, 75], 'view_label': '正视', 'media_type': 'line_drawing',
               'actor': '测试员', 'note': '核对图注', 'caption_figure_id': figure_id, 'caption_number': '1'}
    with get_session(engine) as session:
        region = save_region(session, [directory], **payload)
        assert region['caption_link']['text'] == '口沿（T1∶1）'
    with get_session(engine) as session:
        assert list_regions(session, canvas_id=ids['canvas'])[0]['caption_link']['figure_id'] == figure_id
        result = crop_context(session, [directory], canvas_id=ids['canvas'], figure_id=figure_id,
                              expected_image_hash=image_hash, xywh=payload['xywh'])
        assert result['entries'][0]['line_id'] == region['caption_link']['line_id']
        with pytest.raises(ValueError, match='图注条目'):
            save_region(session, [directory], **{**payload, 'caption_number': '3'})
        updated = save_region(session, [directory], **{
            **payload, 'region_id': region['id'], 'expected_revision': 1, 'xywh': [96, 115, 100, 75]})
        assert updated['revision'] == 2 and updated['caption_link'] == region['caption_link']


def test_photo_plate_uses_its_printed_subcaptions(library):
    engine, directory, ids = library
    with get_session(engine) as session:
        canvas = session.get(Canvas, ids['canvas'])
        block_id = session.get(AltoLine, ids['line']).block_id
        figure = PlateFigure(manifest_id=canvas.manifest_id, canvas_id=canvas.id, figure_number='图版1.2',
                             caption_text='图版1.2', crop_x=10, crop_y=5, crop_w=30, crop_h=15)
        session.add(figure)
        session.add(AltoLine(canvas_id=canvas.id, block_id=block_id, alto_element_id='plate-line', line_index=1,
                             x=88, y=220, w=130, h=16, content_text='1. 青花碗（T1∶1）'))
        session.flush()
        result = crop_context(session, [directory], canvas_id=canvas.id, figure_id=figure.id,
                              expected_image_hash=file_hash(directory / 'page.png'),
                              xywh=[50, 60, 160, 150], read_numbers=True)
        assert result['entries'][0]['text'] == '青花碗（T1∶1）'
        assert result['anchors'][0]['method'] == 'caption_line'
        assert result['suggested_number'] == '1'


def test_number_guidance_needs_ink_and_recovers_a_connected_upper_view():
    image = Image.new('RGB', (210, 270), 'white')
    draw = ImageDraw.Draw(image)
    draw.rectangle((69, 57, 143, 99), outline='black', width=2)
    draw.rectangle((85, 136, 127, 176), outline='black', width=2)
    draw.line((106, 107, 106, 127), fill='black', width=2)
    anchors = [{'number': '8', 'point': [106, 192]}]
    detected = [{'xywh': [85, 136, 43, 41]}]
    found = guided_line_candidates(image, [0, 0, 210, 270], anchors, detected)
    assert len(found) == 1
    assert found[0]['number'] == '8'
    assert found[0]['verification'] == 'number_outline_and_connector'
    assert found[0]['xywh'] == [67, 55, 79, 47]
    assert not guided_line_candidates(image, [0, 0, 210, 270],
                                      [{'number': '2', 'point': [175, 192]}], [])


def test_ruler_requires_both_ticks_and_printed_units():
    image = Image.new('RGB', (180, 150), 'white')
    draw = ImageDraw.Draw(image)
    draw.line((40, 130, 120, 130), fill='black', width=2)
    draw.line((40, 123, 40, 131), fill='black', width=2)
    assert not list(ruler_lines(np.asarray(image.convert('L')), [0, 0, 180, 150]))
    draw.line((120, 123, 120, 130), fill='black', width=2)
    left, right, row = next(ruler_lines(np.asarray(image.convert('L')), [0, 0, 180, 150]))
    assert abs(right - left - 80) <= 1
    recognized = np.array([[[48, 45], [60, 45], [60, 93], [48, 93]],
                           [[282, 45], [357, 45], [357, 93], [282, 93]]])
    reader = lambda *_args, **_kwargs: SimpleNamespace(boxes=recognized, txts=('0', '10厘米'), scores=(.99, .99))
    scale = ruler_labels(image, left, right, row, reader)
    assert scale['millimeters'] == 100
    assert scale['label'] == '0–10厘米'
    missing_unit = lambda *_args, **_kwargs: SimpleNamespace(boxes=recognized, txts=('0', '10'), scores=(.99, .99))
    assert ruler_labels(image, left, right, row, missing_unit) is None
