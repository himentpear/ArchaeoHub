"""Bounded, evidence-only local second reads of suspicious source text lines."""
from dataclasses import replace
import hashlib
import io
import json
import math
from pathlib import Path
import re
from urllib.parse import urlsplit

from PIL import Image

from src.io_utils import atomic_write
from src.ocr_api import PaddleOcrClient


VERSION = 1
MAX_TRIES_PER_PAGE = 2
MAX_TRIES_PER_REPORT = 24
MAX_REVIEW_LINES_PER_PAGE = 5
TIMEOUT_SECONDS = 15
_CAPTION = {'figure_title', 'chart_title', 'caption'}
_TEXT = _CAPTION | {'text', 'textline', 'paragraph_title', 'footnote', 'vision_footnote'}
_VISIBLE_NOISE = re.compile(r'[\ufffd\u25a1\u25a0]')


def _compact(value):
    return ''.join(value.split())


def _reason(line):
    if line.layout_label not in _TEXT or not 2 <= len(_compact(line.text)) <= 72 or len(line.text.splitlines()) != 1:
        return None
    if _VISIBLE_NOISE.search(line.text):
        return 'unclear_glyph'
    if line.layout_label in _CAPTION:
        return 'short_caption'
    return None


class LocalTextRetry:
    """Return review evidence; never correct or replace source text automatically."""

    def __init__(self, settings, run_dir):
        self.client = None
        self.attempts = sum(1 for _ in (Path(run_dir) / 'ocr-retry').glob('*/*.json'))
        self.unavailable = False
        self.enabled = str(settings.get('OCR_LOCAL_RETRY', '0')).lower() in {'1', 'true', 'yes', 'on'}
        if self.enabled:
            try:
                endpoint = urlsplit(settings.get('OCR_BASE_URL', 'http://127.0.0.1:18082/v1'))
                port = endpoint.port
            except (TypeError, ValueError):
                # A broken optional fallback endpoint must not abort primary extraction.
                return
            if (endpoint.hostname in {'127.0.0.1', '::1', 'localhost'} and endpoint.scheme in {'http', 'https'}
                    and endpoint.username is None and endpoint.password is None and not endpoint.query
                    and not endpoint.fragment):
                if endpoint.hostname == 'localhost':
                    netloc = '127.0.0.1' + (f':{port}' if port is not None else '')
                    settings = {**settings, 'OCR_BASE_URL': endpoint._replace(netloc=netloc).geturl()}
                self.client = PaddleOcrClient(settings)
                self.client.endpoint = replace(self.client.endpoint, trust_env=False, attempts=1)

    def annotate(self, page):
        """Add stable evidence to OCR lines, with a separate source-bound retry cache."""
        if not self.enabled or not page.method.startswith('PaddleOCR') or not page.image_path:
            return page
        targets = [(i, line, reason) for i, line in enumerate(page.lines) if (reason := _reason(line))]
        targets.sort(key=lambda item: (item[2] != 'unclear_glyph', item[0]))
        if not targets:
            return page
        path = Path(page.image_path)
        # Keep the amount of evidence and inference bounded even on noisy pages.
        evidence_dir = path.parent.parent / 'ocr-retry' / path.stem
        if self.client is None:
            for _, line, reason in targets[:MAX_TRIES_PER_PAGE]:
                line.retry_evidence = {'reason': reason, 'status': 'disabled_endpoint'}
            return page
        try:
            self._read_targets(page, path, evidence_dir, targets)
        except OSError:
            # A missing image or unwritable evidence cache must not fail the primary OCR.
            self.unavailable = True
            for _, line, reason in targets[:MAX_REVIEW_LINES_PER_PAGE]:
                if not line.retry_evidence:
                    line.retry_evidence = {'reason': reason, 'status': 'unavailable'}
        return page

    def _read_targets(self, page, path, evidence_dir, targets):
        current_attempts = 0
        source_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        with Image.open(path) as source:
            sw, sh = source.size
            sx, sy = sw / page.width_pt, sh / page.height_pt
            for _, line, reason in targets[:MAX_REVIEW_LINES_PER_PAGE]:
                x, y, w, h = line.x_pt * sx, line.y_top_pt * sy, line.w_pt * sx, line.h_pt * sy
                if (not all(map(math.isfinite, (x,y,w,h))) or w < 12 or h < 7
                        or h > 112 or w < h * 1.55 or w > 1024):
                    line.retry_evidence = {'reason': reason, 'status': 'not_single_line'}
                    continue
                pad = min(10, max(2, math.ceil(h * .14)))
                x0,y0,x1,y1 = max(0, math.floor(x)-pad), max(0, math.floor(y)-pad), min(sw, math.ceil(x+w)+pad), min(sh, math.ceil(y+h)+pad)
                if x1 <= x0 or y1 <= y0 or (x1-x0)*(y1-y0) > sw*sh*.06:
                    line.retry_evidence = {'reason': reason, 'status': 'not_single_line'}
                    continue
                if current_attempts >= MAX_TRIES_PER_PAGE:
                    line.retry_evidence = {'reason': reason, 'status': 'budget_limited'}
                    continue
                current_attempts += 1
                signature = {'version': VERSION, 'source_hash': source_hash, 'bbox_px': [x0,y0,x1,y1],
                             'coordinate_space': 'original_page_image_pixels', 'source_size': [sw,sh],
                             'text': line.text, 'reason': reason, 'ocr': self.client.identity}
                key = hashlib.sha256(json.dumps(signature,sort_keys=True).encode()).hexdigest()
                cache = evidence_dir / (key + '.json')
                try:
                    result = json.loads(cache.read_text(encoding='utf-8'))
                    if result.get('signature') == signature and result.get('status') in {'agree','disagree','ambiguous','unavailable'}:
                        line.retry_evidence = result
                        continue
                    raise ValueError('Invalid local crop receipt')
                except FileNotFoundError:
                    pass
                except (OSError, ValueError, AttributeError):
                    # A damaged existing receipt still counts as an attempted crop.
                    line.retry_evidence = {'signature': signature, 'reason': reason, 'status': 'unavailable'}
                    continue
                if self.unavailable or self.attempts >= MAX_TRIES_PER_REPORT:
                    line.retry_evidence = {'signature': signature, 'reason': reason,
                                           'status': 'unavailable' if self.unavailable else 'budget_limited'}
                    continue
                self.attempts += 1
                result = {'signature': signature, 'reason': reason}
                # Reserve the attempt before the call so interruption/restart cannot expand the cap.
                atomic_write(cache, (json.dumps({**result, 'status': 'unavailable'},ensure_ascii=False)+'\n').encode('utf-8'))
                try:
                    crop = source.crop((x0,y0,x1,y1)).convert('RGB')
                    buf = io.BytesIO(); crop.save(buf,format='PNG'); data = buf.getvalue()
                    result['crop_sha256'] = hashlib.sha256(data).hexdigest()
                    payload = self.client.recognize(data, task='text', max_tokens=128, timeout_cap=TIMEOUT_SECONDS)
                    alternatives = [block['text'].strip() for block in payload['blocks'][:4]
                                    if 1 <= len(block['text'].strip()) <= 144]
                    result['alternatives'] = alternatives
                    if (len(payload['blocks']) != 1 or len(alternatives) != 1
                            or len(alternatives[0].splitlines()) != 1 or _VISIBLE_NOISE.search(alternatives[0])):
                        result['status'] = 'ambiguous'
                    else:
                        result['status'] = 'agree' if _compact(alternatives[0]) == _compact(line.text) else 'disagree'
                except (OSError, TimeoutError, ValueError, RuntimeError) as exc:
                    # A timed-out worker can still be processing. Don't enqueue more work.
                    self.unavailable = True
                    result.update(status='unavailable', error_type=type(exc).__name__)
                atomic_write(cache, (json.dumps(result,ensure_ascii=False,indent=2)+'\n').encode('utf-8'))
                line.retry_evidence = result


def queue_review(session, manifest, canvas, line, evidence):
    """Use the existing line/source/revision-controlled review editor."""
    from src.db.models import ReviewTask
    from src.ingest.digital_pdf_ingestor import normalize_layer_markup

    statuses = {
        'disagree': '同一原图小框复读与首次 OCR 不一致；请放大原图确认，不默认采纳。',
        'ambiguous': '小框复读没有唯一可用读法；请核对原图。',
        'not_single_line': '来源不是安全可重读的小框；保留首次识别，待核对原图。',
        'budget_limited': '本次局部复读已达上限；保留首次识别，待核对原图。',
        'disabled_endpoint': '局部复读只允许运行在本机的 OCR 服务；请核对原图。',
        'unavailable': '本机 OCR 未在限定时间内返回有效读法；待核对原图。',
    }
    if evidence.get('status') not in statuses:
        return
    if line.id is None:
        session.flush()
    alternatives = evidence.get('alternatives', [])
    issue = {'source_id': line.id, 'reason': statuses[evidence['status']], 'quote': line.content_text}
    if evidence['status'] == 'disagree' and len(alternatives) == 1:
        issue['replacement'] = normalize_layer_markup(alternatives[0])
    elif alternatives:
        issue['reason'] += ' 候选：' + ' / '.join(alternatives)
    snapshot = {'source_id': line.id, 'source_text': line.content_text, 'revision': canvas.revision_no,
                'raw_ocr': line.raw_ocr, 'local_retry': evidence, 'issues': [issue]}
    if model := evidence.get('signature', {}).get('ocr', {}).get('model'):
        snapshot['model'] = model
    session.add(ReviewTask(manifest_id=manifest.id, canvas_id=canvas.id, target_id=line.id,
                           target_type='alto_line', risk_type='ocr_model_review', priority_score=.75,
                           description='局部 OCR 复读：保留原识别，待核对来源。', candidates_snapshot=[snapshot]))
