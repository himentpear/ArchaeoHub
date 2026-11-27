"""Unified human/AI review queue and atomic correction regressions."""
import threading

import httpx
import pytest
from sqlalchemy import select

from test_ocr_review import library
from src.db.models import AltoLine, Canvas, ReviewTask, Revision
from src.db.session import get_session
from src.graphics.models import GraphicCell, GraphicObject
from src.review_workbench import create_manual_task, review_detail, review_queue, resolve_workbench
from src.server import make_server


def test_manual_creation_is_idempotent_and_queue_is_paginated(library):
    engine, _, identifiers = library
    with get_session(engine) as session:
        first = create_manual_task(session, 'canvas', identifiers['canvas'])
        assert create_manual_task(session, 'canvas', identifiers['canvas']) == first
        page = session.get(Canvas, identifiers['canvas'])
        session.add(ReviewTask(manifest_id=page.manifest_id, canvas_id=page.id,
                               target_type='alto_line', target_id=identifiers['line'], risk_type='ocr_model_review',
                               priority_score=.9, description='AI核对器号'))
    with get_session(engine) as session:
        queue = review_queue(session, limit=1)
        assert queue['total'] == 2 and queue['counts']['pending'] == 2
        assert queue['items'][0]['origin'] == 'ai'
        assert queue['items'][0]['document'] == 'OCR复审测试卷'
        assert review_detail(session, first['id'])['document'] == 'OCR复审测试卷'
        assert review_queue(session, origin='manual')['items'][0]['id'] == first['id']
        assert review_queue(session, q='AI核对')['total'] == 1
        assert review_queue(session, offset=1, limit=1)['items'][0]['id'] == first['id']


def test_workbench_line_correction_updates_audit_and_keeps_raw_ocr(library):
    engine, _, identifiers = library
    with get_session(engine) as session:
        task = create_manual_task(session, 'canvas', identifiers['canvas'])
        detail = review_detail(session, task['id'])
    with get_session(engine) as session:
        result = resolve_workbench(
            session, task_id=task['id'], token=detail['token'], actor='审校测试',
            note='对照原页逐字核对并确认本次标本编号更正', status='approved',
            expected_revision=1, source_id=identifiers['line'], text='标本T1∶2，口径5厘米。',
        )
        assert result['revision'] == 2
    with get_session(engine) as session:
        line = session.get(AltoLine, identifiers['line'])
        assert line.raw_ocr == '标本T1∶1，口径5厘米。'
        assert line.content_text == '标本T1∶2，口径5厘米。'
        refreshed = review_detail(session, task['id'])
        assert refreshed['status'] == 'approved' and refreshed['history'][0]['actor'] == '审校测试'
        assert refreshed['token'] != detail['token']


def test_cell_correction_and_task_resolution_share_one_transaction(library):
    engine, _, identifiers = library
    with get_session(engine) as session:
        task = create_manual_task(session, 'graphic_object', identifiers['table'])
        detail = review_detail(session, task['id'])
    body = dict(task_id=task['id'], token=detail['token'], actor='审校测试', note='根据原图核对当前表格单元格',
                status='approved', expected_revision=1, source_id=identifiers['cell'], text='T1∶2')
    with pytest.raises(ValueError, match='revision conflict'):
        with get_session(engine) as session:
            resolve_workbench(session, **body, expected_object_revision=99)
    with get_session(engine) as session:
        assert session.get(GraphicCell, identifiers['cell']).corrected_text is None
        assert session.get(ReviewTask, task['id']).status == 'pending'
        assert session.get(Canvas, identifiers['canvas']).revision_no == 1
    with get_session(engine) as session:
        result = resolve_workbench(session, **body, expected_object_revision=1)
        assert result['graphic']['revision'] == 2
    with get_session(engine) as session:
        assert session.get(GraphicObject, identifiers['table']).revision_no == 2
        assert session.get(GraphicCell, identifiers['cell']).corrected_text == 'T1∶2'
        assert session.get(ReviewTask, task['id']).status == 'approved'
        task_revision = session.scalar(select(Revision).where(Revision.entity_type == 'review_task'))
        assert task_revision.after_state['graphic_correction']['revision_id']


def test_changed_task_snapshot_rejects_stale_ui_decision(library):
    engine, _, identifiers = library
    with get_session(engine) as session:
        task = create_manual_task(session, 'canvas', identifiers['canvas'])
        detail = review_detail(session, task['id'])
    with get_session(engine) as session:
        session.get(ReviewTask, task['id']).description = '后台更新了待审依据'
    with pytest.raises(ValueError, match='已有更新'):
        with get_session(engine) as session:
            resolve_workbench(session, task_id=task['id'], token=detail['token'], actor='审校测试',
                              note='应阻止过期的复审页面提交', status='approved', expected_revision=1)
    with get_session(engine) as session:
        assert session.get(ReviewTask, task['id']).status == 'pending'


def test_document_level_task_can_record_a_human_resolution(library):
    engine, _, identifiers = library
    with get_session(engine) as session:
        page = session.get(Canvas, identifiers['canvas'])
        task = ReviewTask(manifest_id=page.manifest_id, target_type='document', target_id=page.manifest_id,
                          risk_type='manual_document_review', description='文献级复审')
        session.add(task)
        session.flush()
        identifier = task.id
        detail = review_detail(session, identifier)
        assert detail['pages'] == []
    with get_session(engine) as session:
        resolve_workbench(session, task_id=identifier, token=detail['token'], actor='审校测试',
                          note='核对文献登记信息后确认', status='approved')
    with get_session(engine) as session:
        assert session.get(ReviewTask, identifier).resolved_at


@pytest.mark.parametrize('export_fails', [False, True])
def test_workbench_http_assets_queue_and_resolution(library, monkeypatch, export_fails):
    _, directory, identifiers = library
    if export_fails:
        def export(*args):
            raise OSError('Simulated derived export failure')
        monkeypatch.setattr('src.pipeline._export', export)
    server = make_server(directory, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=f'http://127.0.0.1:{server.server_port}', trust_env=False) as client:
            assert '复审工作台' in client.get('/').text
            assert client.get('/static/review.js').headers['Content-Type'].startswith('text/javascript')
            assert client.get('/static/review.css').status_code == 200
            task = client.post('/api/review_workbench/create', json={
                'target_type':'canvas', 'target_id':identifiers['canvas'],
            }).json()
            queue = client.get('/api/review_workbench').json()
            assert queue['items'][0]['id'] == task['id']
            detail = client.get('/api/review_workbench', params={'id':task['id']}).json()
            response = client.post('/api/review_workbench/resolve', json={
                'task_id':task['id'], 'token':detail['token'], 'actor':'HTTP审校测试',
                'note':'通过统一界面核对原图并确认本次结果', 'status':'approved', 'expected_revision':1,
            })
            assert response.status_code == 200, response.text
            assert bool(response.json().get('export_errors')) == export_fails
            history = client.get('/api/review_workbench', params={'id':task['id']}).json()['history']
            assert history[0]['actor'] == 'HTTP审校测试'
            assert client.get('/api/reviews', params={'manifest':detail['manifest_id']}).json()[0]['status'] == 'approved'
            assert client.get('/api/ocr_review', params={'target_type':'canvas','target_id':identifiers['canvas']}).json() == []
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
        server.engine.dispose()
