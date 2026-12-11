"""Durable, resumable OCR review jobs for the library HTTP interface."""
from pathlib import Path
import queue
import re
import threading
import time

from src.db.session import get_session
from src.ingest.page_pipeline import atomic_json, job_lock
from src.io_utils import read_json
from src.ocr_review import OCRReviewer, fingerprint, publish_review, source_snapshot
from src.settings import load_settings


class OCRReviewJobs:
    def __init__(self, engine, library, roots, settings_loader=load_settings):
        self.engine = engine
        self.directory = Path(library) / 'ocr-review'
        self.roots = roots
        self.settings_loader = settings_loader
        self._queue = queue.Queue()
        self._closed = threading.Event()
        self._submission_lock = threading.Lock()
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()

    def configuration(self):
        settings = self.settings_loader()
        if not settings.get('OCR_REVIEW_BASE_URL') or not settings.get('OCR_REVIEW_MODEL'):
            return {
                'configured': False, 'required_settings': ['OCR_REVIEW_BASE_URL', 'OCR_REVIEW_MODEL'],
                'input_modes': ['vision', 'text'], 'target_types': ['canvas', 'graphic_object'],
            }
        reviewer = OCRReviewer(settings)
        return {
            'configured': True, 'reviewer': reviewer.identity,
            'input_modes': ['vision', 'text'], 'target_types': ['canvas', 'graphic_object'],
        }

    def start(self, target_type, target_id, expected_revision):
        if self._closed.is_set():
            raise ValueError('OCR review service is closing')
        if not isinstance(target_id, str) or not target_id or type(expected_revision) is not int:
            raise ValueError('OCR review requires a target identifier and integer expected_revision')
        reviewer = OCRReviewer(self.settings_loader())
        with get_session(self.engine) as session:
            snapshot = source_snapshot(session, target_type, target_id, self.roots)
        if snapshot['revision'] != expected_revision:
            raise ValueError('OCR source revision conflict')
        identifier = fingerprint({'source': snapshot, 'reviewer': reviewer.identity})[:32]
        path = self.directory / (identifier + '.json')
        lease = job_lock(path.with_suffix('.lock'))
        try:
            lease.__enter__()
        except OSError:
            try:
                return self.get(identifier)
            except LookupError:
                return {'id': identifier, 'status': 'queued', 'target_type': target_type,
                        'target_id': target_id, 'expected_revision': expected_revision}
        queued = False
        try:
            previous = read_json(path) if path.is_file() else {}
            if previous.get('status') == 'complete':
                return self.get(identifier)
            state = {
                'id': identifier, 'target_type': target_type, 'target_id': target_id,
                'expected_revision': expected_revision, 'source_fingerprint': fingerprint(snapshot),
                'reviewer': reviewer.identity, 'status': 'queued', 'created_at': time.time(),
                'attempt': previous.get('attempt', 0) + 1, 'source_units': len(snapshot['units']),
                'total_batches': sum(1 for batch in reviewer.batches(snapshot)),
                'completed_batches': 0, 'checked_segments': 0, 'applied': False,
            }
            atomic_json(self.directory / 'sources' / (identifier + '.json'), snapshot)
            atomic_json(path, state)
            response = state.copy()
            with self._submission_lock:
                if self._closed.is_set():
                    raise ValueError('OCR review service is closing')
                self._queue.put((state, snapshot, reviewer, lease))
                queued = True
            return response
        finally:
            if not queued:
                lease.__exit__(None, None, None)

    def _worker(self):
        while True:
            item = self._queue.get()
            if item is None:
                return
            state, snapshot, reviewer, lease = item
            try:
                self._run(state, snapshot, reviewer)
            except OSError:
                # A failed state write leaves a resumable job once its lease is released.
                pass
            finally:
                lease.__exit__(None, None, None)
                self._queue.task_done()

    def _run(self, state, snapshot, reviewer):
        path = self.directory / (state['id'] + '.json')
        issues = []
        usage = {}
        cached_batches = 0
        try:
            state.update(status='running', started_at=time.time())
            atomic_json(path, state)
            for batch in reviewer.batches(snapshot):
                if self._closed.is_set():
                    raise InterruptedError('OCR review interrupted by service shutdown')
                result = reviewer.review_batch(snapshot, batch, self.directory / 'batch-cache')
                issues.extend(result['issues'])
                cached_batches += int(result['cached'])
                if not result['cached']:
                    for key, count in result['usage'].items():
                        usage[key] = usage.get(key, 0) + count
                state['completed_batches'] += 1
                state['checked_segments'] += result['checked_segments']
                atomic_json(path, state)
            if self._closed.is_set():
                raise InterruptedError('OCR review interrupted by service shutdown')
            by_id = {unit['id']: unit for unit in snapshot['units']}
            for issue in issues:
                text = by_id[issue['source_id']]['text']
                issue['proposed_text'] = None
                if issue['replacement'] is not None:
                    issue['proposed_text'] = text[:issue['char_start']] + issue['replacement'] + text[issue['char_end']:]
            result = {
                'job_id': state['id'], 'target_type': snapshot['target_type'],
                'target_id': snapshot['target_id'], 'revision': snapshot['revision'],
                'source_fingerprint': state['source_fingerprint'], 'issues': issues,
                'input_mode': reviewer.input_mode, 'vision_used': reviewer.input_mode == 'vision',
                'model': reviewer.endpoint.model, 'source_units': len(snapshot['units']),
                'checked_segments': state['checked_segments'], 'batches': state['total_batches'],
                'cached_batches': cached_batches, 'usage': usage, 'applied': False,
                'requires_review': bool(issues),
            }
            current, result['review_tasks'] = publish_review(self.engine, snapshot, result, self.roots)
            state.update(status='complete' if current else 'stale', result=result)
        except InterruptedError as error:
            state.update(status='interrupted', error=str(error))
        except Exception as error:
            state.update(status='failed', error_type=type(error).__name__, error=str(error)[:300])
        finally:
            state['finished_at'] = time.time()
            atomic_json(path, state)

    def get(self, identifier):
        if not isinstance(identifier, str) or not re.fullmatch(r'[a-f0-9]{32}', identifier):
            raise ValueError('Invalid OCR review job identifier')
        path = self.directory / (identifier + '.json')
        if not path.is_file():
            raise LookupError('OCR review job not found')
        state = read_json(path)
        if state['status'] in {'running', 'queued'}:
            try:
                with job_lock(path.with_suffix('.lock')):
                    state = read_json(path)
                    if state['status'] in {'running', 'queued'}:
                        state.update(status='interrupted', error='OCR review worker exited; resubmit the same source to resume')
                        atomic_json(path, state)
            except OSError:
                pass
        if state['status'] == 'complete':
            try:
                with get_session(self.engine) as session:
                    current = source_snapshot(session, state['target_type'], state['target_id'], self.roots)
                if fingerprint(current) != state['source_fingerprint']:
                    state.update(status='stale', stale_reason='OCR source or image changed after review')
            except (LookupError, ValueError, OSError):
                state.update(status='stale', stale_reason='OCR review source is no longer available')
        return state

    def list_jobs(self, target_type=None, target_id=None):
        jobs = []
        for path in self.directory.glob('*.json'):
            state = read_json(path)
            if target_type and state['target_type'] != target_type:
                continue
            if target_id and state['target_id'] != target_id:
                continue
            jobs.append({key: state.get(key) for key in (
                'id', 'status', 'target_type', 'target_id', 'created_at', 'completed_batches',
                'total_batches', 'source_units', 'finished_at',
            )})
        return sorted(jobs, key=lambda job: job['created_at'], reverse=True)

    def close(self):
        with self._submission_lock:
            self._closed.set()
            self._queue.put(None)
        self._thread.join(timeout=1)
