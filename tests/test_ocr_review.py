"""OCR review transport, provenance, resume and HTTP entry point regressions."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time

import httpx
from PIL import Image
import pytest
from sqlalchemy import select

from src.db.models import AltoBlock, AltoLine, Canvas, Manifest, ReviewTask, Work
from src.db.session import get_session, init_db
from src.graphics.models import GraphicCell, GraphicFragment, GraphicObject, GraphicRun
from src.ingest.page_pipeline import file_hash
from src.io_utils import read_json
from src.ocr_review import OCRReviewer, source_snapshot
from src.ocr_review_service import OCRReviewJobs
from src.server import make_server
from src.settings import load_settings


@pytest.fixture
def library(tmp_path):
    image = tmp_path / 'page.png'
    Image.new('RGB', (300, 400), 'white').save(image)
    engine = init_db('sqlite:///' + (tmp_path / 'library.db').as_posix())
    with get_session(engine) as session:
        work = Work(slug='ocr-review-test', title='OCR复审测试卷')
        session.add(work)
        session.flush()
        manifest = Manifest(work_id=work.id, volume_number=1, label='第一卷', total_pages=1)
        session.add(manifest)
        session.flush()
        canvas = Canvas(
            manifest_id=manifest.id, sequence_index=1, scan_index=1, width=300, height=400,
            iiif_image_service_id='test/page/1', image_storage_path=str(image),
        )
        session.add(canvas)
        session.flush()
        block = AltoBlock(
            canvas_id=canvas.id, alto_element_id='block-1', x=20, y=20, w=260, h=100,
            content_text='标本T1∶1，口径5厘米。',
        )
        session.add(block)
        session.flush()
        line = AltoLine(
            canvas_id=canvas.id, block_id=block.id, alto_element_id='line-1', line_index=0,
            x=20, y=20, w=240, h=30, raw_ocr=block.content_text, content_text=block.content_text,
        )
        session.add(line)
        run = GraphicRun(manifest_id=manifest.id, fingerprint='ocr-review-fixture', status='complete')
        session.add(run)
        session.flush()
        table = GraphicObject(run_id=run.id, manifest_id=manifest.id, category='table', label='附表一')
        session.add(table)
        session.flush()
        polygon = [[20, 150], [100, 150], [100, 180], [20, 180]]
        fragment = GraphicFragment(
            object_id=table.id, canvas_id=canvas.id, source_key='table-1', bbox=[20, 150, 260, 240],
            polygon=polygon, source_hash=file_hash(image), crop_path=str(image),
        )
        session.add(fragment)
        session.flush()
        cell = GraphicCell(
            fragment_id=fragment.id, row_index=0, column_index=0, raw_text='T1∶1',
            anchors=[{'scan_index': 1, 'polygon': polygon}], crop_path=str(image),
        )
        session.add(cell)
        session.flush()
        identifiers = {'canvas': canvas.id, 'line': line.id, 'table': table.id, 'cell': cell.id}
    yield engine, tmp_path, identifiers
    engine.dispose()


def settings(**overrides):
    return {
        'OCR_REVIEW_BASE_URL': 'http://127.0.0.1:18083/v1', 'OCR_REVIEW_MODEL': 'review-test',
        'OCR_REVIEW_API_KEY': 'review-test-secret', 'OCR_REVIEW_INPUT_MODE': 'text', **overrides,
    }


def review_value(payload, *, issue=True):
    observed = json.loads(payload['messages'][1]['content'][0]['text'])['sources']
    issues = []
    if issue:
        source = observed[0]
        issues.append({
            'source': source['source'], 'kind': 'number', 'quote': source['text'],
            'replacement': source['text'].replace('T1∶1', 'T1∶2'),
            'reason': '测试复审器号差异', 'confidence': .8,
        })
    return {'checked_sources': [source['source'] for source in observed], 'issues': issues}


def model_response(value):
    return httpx.Response(200, json={
        'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(value, ensure_ascii=False)}}],
        'usage': {'prompt_tokens': 30, 'completion_tokens': 20, 'total_tokens': 50},
    })


def wait_job(jobs, identifier):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = jobs.get(identifier)
        if state['status'] not in {'queued', 'running'}:
            return state
        time.sleep(.01)
    raise AssertionError('Review job did not finish')


@pytest.mark.parametrize('mode', ['text', 'vision'])
def test_review_preserves_ocr_and_queues_source_bound_proposal(library, monkeypatch, mode):
    engine, directory, identifiers = library
    requests = []

    def post(url, **kwargs):
        requests.append((url, kwargs))
        return model_response(review_value(kwargs['json']))

    monkeypatch.setattr(httpx, 'post', post)
    jobs = OCRReviewJobs(engine, directory, [directory], lambda: settings(OCR_REVIEW_INPUT_MODE=mode))
    try:
        first = jobs.start('canvas', identifiers['canvas'], 1)
        state = wait_job(jobs, first['id'])
        assert state['status'] == 'complete', state
        assert state['result']['vision_used'] == (mode == 'vision')
        assert state['result']['issues'][0]['source_id'] == identifiers['line']
        assert state['result']['issues'][0]['protected_change']
        assert state['result']['issues'][0]['proposed_text'] == '标本T1∶2，口径5厘米。'
        assert not state['result']['applied']
        assert (directory / 'ocr-review/sources' / (first['id'] + '.json')).is_file()
        assert requests[0][0].endswith('/v1/chat/completions')
        request = requests[0][1]
        assert request['headers']['Authorization'] == 'Bearer review-test-secret'
        assert request['json']['response_format']['type'] == 'json_schema'
        schema = request['json']['response_format']['json_schema']['schema']['properties']
        assert schema['checked_sources']['const'] == ['s0']
        assert schema['issues']['items']['oneOf'][0]['properties']['quote']['const'] == '标本T1∶1，口径5厘米。'
        content = request['json']['messages'][1]['content']
        assert len(content) == (2 if mode == 'vision' else 1)
        if mode == 'vision':
            assert content[1]['image_url']['url'].startswith('data:image/png;base64,')
        with get_session(engine) as session:
            line = session.get(AltoLine, identifiers['line'])
            assert line.raw_ocr == line.content_text == '标本T1∶1，口径5厘米。'
            assert session.get(Canvas, identifiers['canvas']).revision_no == 1
            task = session.get(ReviewTask, state['result']['review_tasks'][0]['task_id'])
            assert task.status == 'pending' and task.risk_type == 'ocr_model_review'
        assert jobs.start('canvas', identifiers['canvas'], 1)['id'] == first['id']
        assert len(requests) == 1
        assert 'review-test-secret' not in json.dumps(state)
        assert 'review-test-secret' not in json.dumps(jobs.configuration())
    finally:
        jobs.close()


def test_table_review_carries_physical_cell_provenance(library, monkeypatch):
    engine, directory, identifiers = library
    monkeypatch.setattr(httpx, 'post', lambda url, **kwargs: model_response(review_value(kwargs['json'])))
    jobs = OCRReviewJobs(engine, directory, [directory], lambda: settings())
    try:
        state = wait_job(jobs, jobs.start('graphic_object', identifiers['table'], 1)['id'])
        assert state['status'] == 'complete', state
        issue = state['result']['issues'][0]
        assert issue['source_id'] == identifiers['cell'] and issue['source_kind'] == 'cell'
        assert issue['scan_index'] == 1 and issue['bbox'] == [20, 150, 100, 180]
        with get_session(engine) as session:
            assert session.get(GraphicCell, identifiers['cell']).corrected_text is None
    finally:
        jobs.close()


@pytest.mark.parametrize('invalid', ['quote', 'coverage', 'unknown_source', 'confidence'])
def test_invalid_model_proposals_fail_without_queue_writes(library, monkeypatch, invalid):
    engine, directory, identifiers = library

    def post(url, **kwargs):
        value = review_value(kwargs['json'])
        if invalid == 'quote':
            value['issues'][0]['quote'] = '凭空补写'
        elif invalid == 'coverage':
            value['checked_sources'] = []
        elif invalid == 'unknown_source':
            value['issues'][0]['source'] = 'unknown'
        else:
            value['issues'][0]['confidence'] = float('nan')
        return model_response(value)

    monkeypatch.setattr(httpx, 'post', post)
    jobs = OCRReviewJobs(engine, directory, [directory], lambda: settings())
    try:
        state = wait_job(jobs, jobs.start('canvas', identifiers['canvas'], 1)['id'])
        assert state['status'] == 'failed'
        assert not list((directory / 'ocr-review/batch-cache').glob('*.json'))
        with get_session(engine) as session:
            assert session.scalar(select(ReviewTask)) is None
    finally:
        jobs.close()


def test_review_stales_if_source_changes_during_inference(library, monkeypatch):
    engine, directory, identifiers = library

    def post(url, **kwargs):
        with get_session(engine) as session:
            session.get(Canvas, identifiers['canvas']).revision_no += 1
        return model_response(review_value(kwargs['json']))

    monkeypatch.setattr(httpx, 'post', post)
    jobs = OCRReviewJobs(engine, directory, [directory], lambda: settings())
    try:
        state = wait_job(jobs, jobs.start('canvas', identifiers['canvas'], 1)['id'])
        assert state['status'] == 'stale'
        with get_session(engine) as session:
            assert session.scalar(select(ReviewTask)) is None
    finally:
        jobs.close()


def test_completed_review_detects_image_changes(library, monkeypatch):
    engine, directory, identifiers = library
    monkeypatch.setattr(httpx, 'post', lambda url, **kwargs: model_response(review_value(kwargs['json'])))
    jobs = OCRReviewJobs(engine, directory, [directory], lambda: settings())
    try:
        first = jobs.start('canvas', identifiers['canvas'], 1)
        assert wait_job(jobs, first['id'])['status'] == 'complete'
        Image.new('RGB', (300, 400), 'black').save(directory / 'page.png')
        assert jobs.get(first['id'])['status'] == 'stale'
        assert jobs.start('canvas', identifiers['canvas'], 1)['id'] != first['id']
    finally:
        jobs.close()


def test_failed_review_resumes_completed_batches(library, monkeypatch):
    engine, directory, identifiers = library
    with get_session(engine) as session:
        first = session.get(AltoLine, identifiers['line'])
        session.add(AltoLine(
            canvas_id=first.canvas_id, block_id=first.block_id, alto_element_id='line-2', line_index=1,
            x=20, y=60, w=240, h=30, content_text='第二行文字', raw_ocr='第二行文字',
        ))
    calls = []

    def post(url, **kwargs):
        calls.append(kwargs['json'])
        value = review_value(kwargs['json'], issue=False)
        if len(calls) == 2:
            value['checked_sources'] = []
        return model_response(value)

    monkeypatch.setattr(httpx, 'post', post)
    jobs = OCRReviewJobs(engine, directory, [directory], lambda: settings(OCR_REVIEW_BATCH_SIZE='1'))
    try:
        first = jobs.start('canvas', identifiers['canvas'], 1)
        assert wait_job(jobs, first['id'])['status'] == 'failed'
        retry = jobs.start('canvas', identifiers['canvas'], 1)
        assert retry['id'] == first['id']
        state = wait_job(jobs, retry['id'])
        assert state['status'] == 'complete' and state['result']['cached_batches'] == 1
        assert state['attempt'] == 2 and len(calls) == 3
    finally:
        jobs.close()


def test_long_lines_are_fully_segmented_and_checked(library):
    engine, directory, identifiers = library
    with get_session(engine) as session:
        line = session.get(AltoLine, identifiers['line'])
        line.content_text = line.raw_ocr = '长段OCR原文' * 200
    with get_session(engine) as session:
        snapshot = source_snapshot(session, 'canvas', identifiers['canvas'], [directory])
    reviewer = OCRReviewer(settings(OCR_REVIEW_BATCH_CHARS='128'))
    segments = [unit for batch in reviewer.batches(snapshot) for unit in batch]
    assert ''.join(unit['text'] for unit in segments) == snapshot['units'][0]['text']
    assert segments[-1]['offset'] + len(segments[-1]['text']) == len(snapshot['units'][0]['text'])


def test_review_settings_are_independent_and_environment_configurable(tmp_path, monkeypatch):
    monkeypatch.setenv('OCR_REVIEW_BASE_URL', 'http://localhost:12345/v1')
    monkeypatch.setenv('OCR_REVIEW_MODEL', 'review-vision')
    monkeypatch.setenv('OCR_REVIEW_INPUT_MODE', 'vision')
    configured = load_settings(tmp_path / 'absent.env')
    assert configured['OCR_REVIEW_MODEL'] == 'review-vision'
    assert OCRReviewer(configured).input_mode == 'vision'
    with pytest.raises(ValueError, match='Configure OCR_REVIEW'):
        OCRReviewer({'LOCAL_LLM_BASE_URL': 'http://localhost:18081/v1', 'LOCAL_LLM_MODEL': 'unrelated'})


def test_json_reader_retries_windows_replacement_lock(tmp_path, monkeypatch):
    path = tmp_path / 'state.json'
    path.write_text('{"status":"complete"}', encoding='utf8')
    original = Path.read_text
    attempts = []

    def read(current, **kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            raise PermissionError('temporary Windows sharing lock')
        return original(current, **kwargs)

    monkeypatch.setattr(Path, 'read_text', read)
    assert read_json(path)['status'] == 'complete'
    assert len(attempts) == 2


def test_repeated_submission_reconnects_to_running_review(library, monkeypatch):
    engine, directory, identifiers = library
    entered = threading.Event()
    finish = threading.Event()
    requests = []

    def post(url, **kwargs):
        requests.append(True)
        entered.set()
        finish.wait(3)
        return model_response(review_value(kwargs['json']))

    monkeypatch.setattr(httpx, 'post', post)
    jobs = OCRReviewJobs(engine, directory, [directory], lambda: settings())
    try:
        first = jobs.start('canvas', identifiers['canvas'], 1)
        assert entered.wait(2)
        second = jobs.start('canvas', identifiers['canvas'], 1)
        assert first['id'] == second['id']
        assert second['status'] == 'running' and len(requests) == 1
        finish.set()
        assert wait_job(jobs, first['id'])['status'] == 'complete'
    finally:
        finish.set()
        jobs.close()


def test_source_line_proposals_can_use_existing_manual_review(library, monkeypatch):
    from src.review import resolve_review

    engine, directory, identifiers = library
    monkeypatch.setattr(httpx, 'post', lambda url, **kwargs: model_response(review_value(kwargs['json'])))
    jobs = OCRReviewJobs(engine, directory, [directory], lambda: settings())
    try:
        state = wait_job(jobs, jobs.start('canvas', identifiers['canvas'], 1)['id'])
        task_id = state['result']['review_tasks'][0]['task_id']
        issue = state['result']['issues'][0]
        with get_session(engine) as session:
            resolve_review(
                session, task_id, actor='test-reviewer', note='依据原始图像核对器号并确认本次文字更正',
                status='approved', expected_revision=1, line_id=identifiers['line'], text=issue['proposed_text'],
            )
        with get_session(engine) as session:
            line = session.get(AltoLine, identifiers['line'])
            assert line.raw_ocr == '标本T1∶1，口径5厘米。'
            assert line.content_text == '标本T1∶2，口径5厘米。'
            assert session.get(ReviewTask, task_id).status == 'approved'
        assert jobs.get(state['id'])['status'] == 'stale'
    finally:
        jobs.close()


def test_each_source_gets_an_independent_review_task(library, monkeypatch):
    engine, directory, identifiers = library
    with get_session(engine) as session:
        first = session.get(AltoLine, identifiers['line'])
        second = AltoLine(
            canvas_id=first.canvas_id, block_id=first.block_id, alto_element_id='line-2', line_index=1,
            x=20, y=60, w=240, h=30, content_text='另一件T2∶1', raw_ocr='另一件T2∶1',
        )
        session.add(second)
        session.flush()
        second_id = second.id

    def post(url, **kwargs):
        sources = json.loads(kwargs['json']['messages'][1]['content'][0]['text'])['sources']
        return model_response({
            'checked_sources': [source['source'] for source in sources],
            'issues': [{
                'source': source['source'], 'kind': 'unresolved', 'quote': source['text'],
                'replacement': None, 'reason': '逐行核对来源', 'confidence': .5,
            } for source in sources],
        })

    monkeypatch.setattr(httpx, 'post', post)
    jobs = OCRReviewJobs(engine, directory, [directory], lambda: settings())
    try:
        state = wait_job(jobs, jobs.start('canvas', identifiers['canvas'], 1)['id'])
        assert state['status'] == 'complete', state
        tasks = state['result']['review_tasks']
        assert {item['source_id'] for item in tasks} == {identifiers['line'], second_id}
        assert len({item['task_id'] for item in tasks}) == 2
        with get_session(engine) as session:
            for item in tasks:
                task = session.get(ReviewTask, item['task_id'])
                assert task.target_id == item['source_id'] and task.target_type == 'alto_line'
                assert len(task.candidates_snapshot[0]['issues']) == 1
    finally:
        jobs.close()


def test_http_review_uses_a_real_openai_compatible_endpoint(library, monkeypatch):
    engine, directory, identifiers = library
    requests = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append((self.path, self.headers.get('Authorization'), payload))
            response = model_response(review_value(payload))
            data = response.content
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    provider = ThreadingHTTPServer(('127.0.0.1', 0), Provider)
    provider_thread = threading.Thread(target=provider.serve_forever, daemon=True)
    provider_thread.start()
    for key, value in settings(OCR_REVIEW_BASE_URL=f'http://127.0.0.1:{provider.server_port}/v1').items():
        monkeypatch.setenv(key, value)
    server = make_server(directory, port=0)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        with httpx.Client(base_url=f'http://127.0.0.1:{server.server_port}', trust_env=False) as client:
            configuration = client.get('/api/ocr_review').json()
            assert configuration['configured']
            assert 'review-test-secret' not in json.dumps(configuration)
            response = client.post('/api/ocr_review', json={
                'target_type': 'canvas', 'target_id': identifiers['canvas'], 'expected_revision': 1,
            })
            assert response.status_code == 202, response.text
            identifier = response.json()['id']
            state = wait_job(server.ocr_review_jobs, identifier)
            assert state['status'] == 'complete', state
            fetched = client.get('/api/ocr_review', params={'id': identifier}).json()
            assert fetched['result']['review_tasks'][0]['task_id']
            assert requests[0][0] == '/v1/chat/completions'
            assert requests[0][1] == 'Bearer review-test-secret'
            stale = client.post('/api/ocr_review', json={
                'target_type': 'canvas', 'target_id': identifiers['canvas'], 'expected_revision': 0,
            })
            assert stale.status_code == 409
    finally:
        server.shutdown()
        server_thread.join()
        server.server_close()
        server.engine.dispose()
        provider.shutdown()
        provider_thread.join()
        provider.server_close()
