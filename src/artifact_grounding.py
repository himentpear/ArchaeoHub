"""Source-bound visual grounding candidates for human specimen crop review."""
import base64
import io
import json
import math
import time
from pathlib import Path

from jsonschema import validate
from PIL import Image
from sqlalchemy import select, update

from src.artifact_regions import image_path
from src.db.models import Canvas, ReviewTask
from src.db.session import get_session
from src.ingest.page_pipeline import atomic_json, file_hash, job_lock
from src.model_api import OpenAIEndpoint
from src.ocr_review import fingerprint

DETECTION_PROMPT = 'pottery. ceramic vessel. bowl. jar. vase. cup. plate. archaeological artifact. artifact drawing.'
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
    return {'configured': True, **grounding_endpoint(settings).identity}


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


def ground_artifacts(engine, library, roots, settings, *, canvas_id, expected_image_hash, xywh=None):
    endpoint = grounding_endpoint(settings)
    with get_session(engine) as session:
        page = session.get(Canvas, canvas_id)
        if page is None:
            raise LookupError('Page not found')
        source = image_path(page, roots)
        source_hash = file_hash(source)
        if expected_image_hash != source_hash:
            raise ValueError('原页图像已更新，请刷新后重新定位')
        scope = validate_scope(xywh, page.width, page.height)
        identity = {'canvas_id': canvas_id, 'image_hash': source_hash,
                    'width': page.width, 'height': page.height, 'xywh': scope,
                    'model': endpoint.identity, 'model_revision': settings.get('GROUNDING_MODEL_REVISION', ''),
                    'prompt': DETECTION_PROMPT}
        manifest_id = page.manifest_id
    identifier = fingerprint(identity)[:32]
    cache = Path(library) / 'artifact-grounding' / (identifier + '.json')
    with job_lock(cache.with_suffix('.lock')):
        if cache.is_file():
            result = json.loads(cache.read_text(encoding='utf8'))
            return {**result, 'cached': True}
        with Image.open(source) as original:
            image = original.convert('RGB').resize((identity['width'], identity['height']))
        x, y, width, height = scope
        image = image.crop((x, y, x + width, y + height))
        image.thumbnail((1600, 1600))
        stream = io.BytesIO()
        image.save(stream, 'PNG')
        image_url = 'data:image/png;base64,' + base64.b64encode(stream.getvalue()).decode()
        started = time.monotonic()
        response = endpoint.complete([{'role': 'user', 'content': [
            {'type': 'text', 'text': DETECTION_PROMPT},
            {'type': 'image_url', 'image_url': {'url': image_url}},
        ]}], schema=SCHEMA, max_tokens=4096)
        value = json.loads(response['choices'][0]['message']['content'])
        validate(value, SCHEMA)
        candidates = []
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
            candidates.append({'xywh': [left, top, right - left, bottom - top],
                               'label': detected['label'], 'score': detected['score'],
                               'reason': '视觉模型定位候选，请对照原页确认器物范围与器号'})
        if file_hash(source) != source_hash:
            raise ValueError('定位期间原页图像已更新，请重新运行')
        result = {'id': identifier, **identity, 'model': endpoint.model, 'endpoint': endpoint.base_url,
                  'candidates': candidates, 'issues': candidates, 'cached': False,
                  'seconds': round(time.monotonic() - started, 2), 'applied': False}
        with get_session(engine) as session:
            current = session.get(Canvas, canvas_id)
            claimed = session.execute(update(Canvas).where(
                Canvas.id == canvas_id, Canvas.width == identity['width'], Canvas.height == identity['height'],
            ).values(revision_no=Canvas.revision_no))
            if claimed.rowcount != 1 or image_path(current, roots) != source or file_hash(source) != source_hash:
                raise ValueError('定位来源已有更新，请刷新后重试')
            if candidates:
                task = session.scalar(select(ReviewTask).where(
                    ReviewTask.canvas_id == canvas_id, ReviewTask.risk_type == 'artifact_grounding_candidate',
                    ReviewTask.target_id == identifier))
                if task is None:
                    task = ReviewTask(manifest_id=manifest_id, canvas_id=canvas_id,
                                      target_type='artifact_grounding', target_id=identifier,
                                      risk_type='artifact_grounding_candidate', priority_score=.65,
                                      description=f'视觉模型返回{len(candidates)}个器物裁框，待核对范围与器号。',
                                      candidates_snapshot=[result])
                    session.add(task)
                    session.flush()
                result['review_task_id'] = task.id
        atomic_json(cache, result)
        return result
