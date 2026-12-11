"""Source-bound visual grounding candidates for human specimen crop review."""
import base64
import io
import json
import math
import time
from itertools import combinations
from pathlib import Path
from urllib.parse import urlsplit

from httpx import HTTPError
from jsonschema import validate
from PIL import Image
from sqlalchemy import select, update

from src.artifact_regions import image_path
from src.db.models import AltoBlock, AltoLine, Canvas, ReviewTask
from src.db.session import get_session
from src.graphics.geometry import coverage
from src.ingest.page_pipeline import atomic_json, file_hash, job_lock
from src.local_boundary import MODES, image_panels, mask_outside_panels, overlaps_confirmed_text, refine_text_edges
from src.model_api import OpenAIEndpoint
from src.numbered_figure import match_numbered_views, numbered_scope
from src.ocr_api import PaddleOcrClient
from src.ocr_review import fingerprint

DETECTION_PROMPT = 'pottery. ceramic vessel. bowl. jar. vase. cup. plate. archaeological artifact. artifact drawing.'
LINE_DRAWING_PROMPT = ('pottery bowl. ceramic cup. porcelain vessel. bowl profile drawing. '
                       'pottery cross section drawing. ceramic base. pottery shard. artifact drawing.')
PROFILES = {
    'baseline': (DETECTION_PROMPT, None, False),
    'lower': (DETECTION_PROMPT, .15, False),
    'recall': (DETECTION_PROMPT, .15, False),
    'line': (LINE_DRAWING_PROMPT, .18, False),
    'line_strict': (LINE_DRAWING_PROMPT, .22, False),
    'tiled': (LINE_DRAWING_PROMPT, .18, True),
    'tiled_strict': (LINE_DRAWING_PROMPT, .22, True),
}
SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['regions'],
    'properties': {'regions': {'type': 'array', 'maxItems': 50, 'items': {
        'type': 'object', 'additionalProperties': False, 'required': ['label', 'bbox', 'score'],
        'properties': {'label': {'type': 'string', 'minLength': 1},
                       'bbox': {'type': 'array', 'minItems': 4, 'maxItems': 4,
                                'items': {'type': 'number', 'minimum': 0, 'maximum': 1000}},
                       'score': {'type': 'number', 'minimum': 0, 'maximum': 1}},
    }}},
}


def grounding_endpoint(settings):
    if not settings.get('GROUNDING_BASE_URL') or not settings.get('GROUNDING_MODEL'):
        raise ValueError('请配置GROUNDING_BASE_URL与GROUNDING_MODEL')
    return OpenAIEndpoint(settings['GROUNDING_BASE_URL'], settings['GROUNDING_MODEL'],
                          settings.get('GROUNDING_API_KEY'), timeout=float(settings.get('GROUNDING_TIMEOUT', '240')))


def grounding_configuration(settings):
    if not settings.get('GROUNDING_BASE_URL') or not settings.get('GROUNDING_MODEL'):
        return {'configured': False}
    return {'configured': True, **grounding_endpoint(settings).identity,
            'detection_profile': grounding_profile(settings),
            'boundary_mode': settings.get('LOCAL_BOUNDARY_MODE', 'guarded')}


def validate_scope(xywh, width, height):
    if xywh is None:
        return [0, 0, width, height]
    if (not isinstance(xywh, list) or len(xywh) != 4
            or any(type(value) is not int for value in xywh)):
        raise ValueError('定位范围应为整数x、y、宽、高')
    x, y, w, h = xywh
    if min(x, y) < 0 or min(w, h) < 2 or x + w > width or y + h > height:
        raise ValueError('定位范围超出原页')
    return xywh


def text_lines_for_page(session, canvas_id):
    lines = session.execute(
        select(AltoLine.x, AltoLine.y, AltoLine.w, AltoLine.h, AltoLine.content_text)
        .join(AltoBlock, AltoLine.block_id == AltoBlock.id)
        .where(AltoLine.canvas_id == canvas_id, AltoBlock.block_type != 'graphic_text',
               AltoLine.w > 0, AltoLine.h > 0)
    )
    return sorted({((x, y, x + w, y + h), text) for x, y, w, h, text in lines if text and text.strip()})


def spans_views_and_text(box, detected_boxes, text_boxes):
    if not any(coverage(text, box) >= .8 for text in text_boxes):
        return False
    contained = [view for view in detected_boxes if coverage(view, box) >= .85 and coverage(box, view) <= .65]
    return any(coverage(a, b) < .2 and coverage(b, a) < .2 for a, b in combinations(contained, 2))


def grounding_profile(settings, name=None):
    name = name or settings.get('GROUNDING_PROFILE')
    if not name:
        host = urlsplit(settings.get('GROUNDING_BASE_URL', '')).hostname
        local_detector = (settings.get('GROUNDING_MODEL') == 'grounding-dino-tiny'
                          and host in {'localhost', '127.0.0.1', '::1'})
        name = 'recall' if local_detector else 'baseline'
    if name not in PROFILES:
        raise ValueError(f'未知器物定位配置：{name}')
    prompt, threshold, tiled = PROFILES[name]
    return {'name': name, 'prompt': prompt, 'box_threshold': threshold, 'tiled': tiled,
            'suppress_panel_boxes': name == 'recall'}


def detection_windows(scope, tiled):
    x, y, width, height = scope
    yield scope
    if tiled and height >= 480:
        for top, bottom in ((0, .40), (.285, .71), (.577, 1)):
            offset = round(height * top)
            yield [x, y + offset, width, round(height * bottom) - offset]


def intersection_over_union(first, second):
    ax, ay, aw, ah = first
    bx, by, bw, bh = second
    width = max(0, min(ax + aw, bx + bw) - max(ax, bx))
    height = max(0, min(ay + ah, by + bh) - max(ay, by))
    overlap = width * height
    return overlap / (aw * ah + bw * bh - overlap)


def frame_edges(rectangle):
    x, y, width, height = rectangle
    return x, y, x + width, y + height


def locate_candidates(endpoint, image, scope, profile):
    candidates = []
    extra = {}
    if profile['box_threshold'] is not None:
        extra['box_threshold'] = profile['box_threshold']
    for window in detection_windows(scope, profile['tiled']):
        candidates.extend(locate_window(endpoint, image, scope, window, profile['prompt'], extra))
    if profile['suppress_panel_boxes']:
        candidates = suppress_panel_boxes(candidates, scope)
    if not profile['tiled']:
        return candidates
    selected = []
    for candidate in sorted(candidates, key=lambda item: item['score'], reverse=True):
        if not any(intersection_over_union(candidate['xywh'], other['xywh']) >= .5 for other in selected):
            selected.append(candidate)
    return selected[:50]


def suppress_panel_boxes(candidates, scope):
    panel_area = scope[2] * scope[3]
    small_boxes = [item['xywh'] for item in candidates if item['xywh'][2] * item['xywh'][3] <= .2 * panel_area]
    selected = []
    for item in candidates:
        box = item['xywh']
        if box[2] * box[3] >= .8 * panel_area:
            left, top, right, bottom = frame_edges(box)
            distinct = []
            for small in small_boxes:
                x1, y1, x2, y2 = frame_edges(small)
                if left <= x1 and top <= y1 and x2 <= right and y2 <= bottom:
                    if all(intersection_over_union(small, other) < .1 for other in distinct):
                        distinct.append(small)
            if len(distinct) >= 3:
                continue
        selected.append(item)
    return selected


def locate_window(endpoint, image, scope, window, prompt, extra):
    x, y, width, height = window
    tile = image.crop(frame_edges(window))
    tile.thumbnail((1600, 1600))
    stream = io.BytesIO()
    tile.save(stream, 'PNG')
    image_url = 'data:image/png;base64,' + base64.b64encode(stream.getvalue()).decode()
    response = endpoint.complete([{'role': 'user', 'content': [
        {'type': 'text', 'text': prompt},
        {'type': 'image_url', 'image_url': {'url': image_url}},
    ]}], schema=SCHEMA, max_tokens=4096, extra=extra)
    value = json.loads(response['choices'][0]['message']['content'])
    validate(value, SCHEMA)
    candidates = []
    clip_margin = max(2, round(height * .014))
    for detected in value['regions']:
        box = detected['bbox']
        if not all(math.isfinite(number) for number in [*box, detected['score']]):
            raise ValueError('视觉定位返回无效坐标')
        if box[0] >= box[2] or box[1] >= box[3]:
            raise ValueError('视觉定位返回无效裁框')
        left, top = round(x + box[0] / 1000 * width), round(y + box[1] / 1000 * height)
        right, bottom = round(x + box[2] / 1000 * width), round(y + box[3] / 1000 * height)
        if min(right - left, bottom - top) < 2:
            continue
        if ((y != scope[1] and top - y <= clip_margin)
                or (y + height != scope[1] + scope[3] and y + height - bottom <= clip_margin)):
            continue
        candidates.append({'xywh': [left, top, right - left, bottom - top],
                           'label': detected['label'], 'score': detected['score'],
                           'reason': '视觉模型定位候选，请对照原页确认器物范围与器号'})
    return candidates


def ground_artifacts(engine, library, roots, settings, *, canvas_id, expected_image_hash, xywh=None, figure_id=None):
    from src.artifact_crop_context import caption_entries, crop_context, crop_figure

    endpoint = grounding_endpoint(settings)
    profile = grounding_profile(settings)
    mode = settings.get('LOCAL_BOUNDARY_MODE', 'guarded')
    if mode not in MODES:
        raise ValueError('无效的本地边界处理模式')
    ocr = PaddleOcrClient({**settings, 'OCR_TIMEOUT': '60'}) if mode == 'refine' else None
    number_guide = None
    numbered = None
    number_ocr = None
    with get_session(engine) as session:
        page = session.get(Canvas, canvas_id)
        if page is None:
            raise LookupError('Page not found')
        source = image_path(page, roots)
        source_hash = file_hash(source)
        if expected_image_hash != source_hash:
            raise ValueError('原页图像已更新，请刷新后重新定位')
        scope = validate_scope(xywh, page.width, page.height)
        text_lines = text_lines_for_page(session, canvas_id)
        text_boxes = sorted({bounds for bounds, _ in text_lines})
        x, y, w, h = scope
        if any(coverage((x, y, x + w, y + h), box) >= .8 for box in text_boxes):
            scope = [0, 0, page.width, page.height]
        identity = {'canvas_id': canvas_id, 'image_hash': source_hash,
                    'width': page.width, 'height': page.height, 'xywh': scope,
                    'model': endpoint.identity, 'model_revision': settings.get('GROUNDING_MODEL_REVISION', ''),
                    'prompt': profile['prompt']}
        if profile['name'] != 'baseline':
            identity['detection_profile'] = profile
        identity.update(candidate_filter='ocr-text-v2', text_geometry=fingerprint(text_boxes))
        panels = image_panels(source, source_hash, page.width, page.height, scope) if mode != 'guarded' else []
        if mode != 'guarded':
            identity.update(boundary_mode=mode, image_panels=panels, boundary_policy='1')
        if ocr:
            identity.update(local_ocr=ocr.identity, source_text_fingerprint=fingerprint(text_lines), text_match_policy='2')
        numbered = numbered_scope(text_lines, scope, (page.width, page.height))
        number_ocr = None
        if numbered:
            number_settings = {**settings, 'OCR_TIMEOUT': '45'}
            number_endpoint = urlsplit(number_settings.get('OCR_BASE_URL', 'http://127.0.0.1:18082/v1'))
            if number_endpoint.hostname in {'127.0.0.1', 'localhost', '::1'}:
                number_ocr = PaddleOcrClient(number_settings)
            identity.update(numbered_figure=numbered, numbered_figure_policy='1',
                            number_ocr=number_ocr.identity if number_ocr else None)
        figure = crop_figure(session, canvas_id, figure_id) if profile['name'] == 'recall' and figure_id else None
        if figure and figure.figure_category == 'line_drawing' and not (figure.figure_number or '').startswith('图版'):
            entries = caption_entries(session, figure)
            if entries:
                number_guide = {'figure_id': figure.id, 'method': 'above_number_v4', 'caption': fingerprint(entries)}
                identity['number_guidance'] = number_guide
        manifest_id = page.manifest_id
    identifier = fingerprint(identity)[:32]
    cache = Path(library) / 'artifact-grounding' / (identifier + '.json')
    with job_lock(cache.with_suffix('.lock')):
        if cache.is_file():
            result = json.loads(cache.read_text(encoding='utf8'))
            return {**result, 'cached': True}
        with Image.open(source) as original:
            original_image = original.convert('RGB')
        page_size = (identity['width'], identity['height'])
        source_pixels = original_image.resize(page_size)
        started = time.monotonic()
        candidates = locate_candidates(endpoint, source_pixels, scope, profile)
        detections = [(tuple(frame_edges(candidate['xywh'])), candidate) for candidate in candidates]
        if panels:
            detections = [(box, candidate) for box, candidate in detections
                          if any(coverage(box, panel) >= .8 for panel in panels)]
        refinements = refine_text_edges(source_pixels, page_size, text_lines,
                                        [box for box, _ in detections], ocr) if ocr else []
        replaced = {check['source'] for check in refinements if check['status'] == 'agrees'}
        remaining_text = [box for box in text_boxes if box not in replaced]
        detections = [(box, candidate) for box, candidate in detections
                      if not any(coverage(box, text) >= .6 for text in remaining_text)
                      and not overlaps_confirmed_text(box, refinements)]
        boxes = [box for box, _ in detections]
        detections = [(box, candidate) for box, candidate in detections
                      if not spans_views_and_text(box, boxes, text_boxes)]
        candidates = [candidate for _, candidate in detections]
        number_error = None
        if numbered and number_ocr and detections:
            try:
                candidates = match_numbered_views(source_pixels, numbered, detections, number_ocr)
            except (HTTPError, TimeoutError, RuntimeError, ValueError, KeyError) as error:
                number_error = type(error).__name__
        supplemental = []
        number_warning = None
        if number_guide:
            from src.numbered_crops import apply_inferred_first, guided_line_candidates
            with get_session(engine) as session:
                context = crop_context(session, roots, canvas_id=canvas_id, expected_image_hash=source_hash,
                                       figure_id=number_guide['figure_id'], read_numbers=True)
            if fingerprint(context['entries']) != number_guide['caption']:
                raise ValueError('图注已更新，请重新定位')
            number_warning = context.get('number_warning')
            supplemental = guided_line_candidates(source_pixels, scope, context['anchors'], candidates)
            candidates.extend(supplemental)
            candidates = apply_inferred_first(candidates, context['anchors'], scope)
        if file_hash(source) != source_hash:
            raise ValueError('定位期间原页图像已更新，请重新运行')
        result = {'id': identifier, **identity, 'model': endpoint.model, 'endpoint': endpoint.base_url,
                  'candidates': candidates, 'issues': candidates, 'cached': False,
                  'seconds': round(time.monotonic() - started, 2), 'applied': False,
                  'number_guided_count': len(supplemental)}
        if number_warning:
            identifier = fingerprint({**identity, 'number_unavailable': True})[:32]
            result.update(id=identifier, number_warning=number_warning)
        if ocr:
            result['text_refinements'] = refinements
        if numbered:
            located = {candidate['figure_label'] for candidate in candidates if 'figure_label' in candidate}
            result['detector_candidates'] = [candidate for _, candidate in detections]
            result['number_matching'] = {
                'status': 'unavailable' if number_error or number_ocr is None else
                          'complete' if located == numbered['entries'].keys() else 'partial',
                'matched': len(located), 'expected': len(numbered['entries']),
                'unmatched': sorted(numbered['entries'].keys() - located, key=int),
            }
            # Transient OCR failure should not freeze a detector-only result in the cache.
            if number_error:
                return result
        with get_session(engine) as session:
            current = session.get(Canvas, canvas_id)
            claimed = session.execute(update(Canvas).where(
                Canvas.id == canvas_id, Canvas.width == identity['width'], Canvas.height == identity['height'],
            ).values(revision_no=Canvas.revision_no))
            if claimed.rowcount != 1 or image_path(current, roots) != source or file_hash(source) != source_hash:
                raise ValueError('定位来源已有更新，请刷新后重试')
            if text_lines_for_page(session, canvas_id) != text_lines:
                raise ValueError('定位期间原页文字范围已更新，请重新运行')
            if mode != 'guarded' and image_panels(source, source_hash, *page_size, scope) != panels:
                raise ValueError('定位期间图像区域已更新，请重新运行')
            if candidates:
                task = session.scalar(select(ReviewTask).where(
                    ReviewTask.canvas_id == canvas_id, ReviewTask.risk_type == 'artifact_grounding_candidate',
                    ReviewTask.target_id == identifier))
                if task is None:
                    task = ReviewTask(manifest_id=manifest_id, canvas_id=canvas_id,
                                      target_type='artifact_grounding', target_id=identifier,
                                      risk_type='artifact_grounding_candidate', priority_score=.65,
                                      description=(
                                          f'已按图下数字匹配{result["number_matching"]["matched"]}组器物，待核对裁框与器号。'
                                          if numbered and result['number_matching']['matched'] else
                                          f'定位返回{len(candidates)}个器物裁框，待核对范围与器号。'
                                      ),
                                      candidates_snapshot=[result])
                    session.add(task)
                    session.flush()
                result['review_task_id'] = task.id
        if not number_warning:
            atomic_json(cache, result)
        return result
