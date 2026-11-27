"""Regressions for complete table export and source verification."""
import json
from pathlib import Path
import hashlib
import sqlite3

import pytest

from scripts.verify_table_deployment import verify_database, verify_table
from src.graphics.service import render_csv, render_html, render_xlsx
from src.graphics.tables import build_table, infer_header_rows
from src.graphics.vision import parse_structure


@pytest.fixture
def deployed_table(tmp_path):
    cells = parse_structure('<table><tr><th>编号</th><th>数量</th></tr><tr><td>T1</td><td>2</td></tr></table>')
    for index, cell in enumerate(cells):
        cell.update(
            id=f'cell-{index}', fragment_id='part', source_row=cell['row'], raw_text=cell['text'],
            anchors=[{'scan_index': 535, 'polygon': [[0, 0], [1, 0], [1, 1], [0, 1]]}],
            repeated_header=False, geometry_level='cell', value_kind='text',
        )
    detail = {
        'id': 'table', 'revision': 1, 'category': 'table', 'title': '数量表', 'label': '附表一',
        'status': 'candidate', 'published': True, 'structure': {}, 'cells': cells,
        'fragments': [{'id': 'part', 'scan_index': 535, 'table_header_rows': infer_header_rows(cells)}],
    }
    detail['table'] = build_table(detail)
    alignment = {
        'table_revision': 1, 'remaining_rows': 0, 'processed_rows': 0, 'identifier_rows': 0,
        'rows': [], 'conflicts': 0,
    }
    payloads = {
        '/api/graphics?id=table': json.dumps(detail).encode(),
        '/api/graphic_export?id=table&format=json': json.dumps(detail).encode(),
        '/api/graphic_export?id=table&format=records': json.dumps(detail['table']).encode(),
        '/api/graphic_export?id=table&format=csv': render_csv(detail),
        '/api/graphic_export?id=table&format=html': render_html(detail),
        '/api/graphic_export?id=table&format=xlsx': render_xlsx(detail),
        '/api/table_semantic_result?id=table': json.dumps({'status': 'pending', 'revision': 1}).encode(),
    }
    (tmp_path / 'table.json').write_text(json.dumps(detail), encoding='utf8')
    (tmp_path / 'body-alignment.json').write_text(json.dumps(alignment), encoding='utf8')
    for filename, format_name in [('records.csv', 'csv'), ('table.html', 'html'), ('table.xlsx', 'xlsx')]:
        (tmp_path / filename).write_bytes(payloads['/api/graphic_export?id=table&format=' + format_name])
    return {'id': 'table', 'directory': str(tmp_path)}, payloads


def test_verification_checks_stored_and_http_exports(deployed_table):
    item, payloads = deployed_table
    result = verify_table(item, payloads.__getitem__)
    assert result['exports_passed']
    assert result['records'] == 1
    assert result['physical_cells'] == 4


def test_verification_rejects_incomplete_body_alignment(deployed_table):
    item, payloads = deployed_table
    alignment_path = Path(item['directory']) / 'body-alignment.json'
    alignment = json.loads(alignment_path.read_text(encoding='utf8'))
    alignment.update(identifier_rows=1, remaining_rows=1)
    alignment_path.write_text(json.dumps(alignment), encoding='utf8')
    with pytest.raises(AssertionError, match='Body alignment has unprocessed rows'):
        verify_table(item, payloads.__getitem__)


def test_verification_rejects_semantic_quote_mismatch(deployed_table):
    item, payloads = deployed_table
    payloads['/api/table_semantic_result?id=table'] = json.dumps({
        'status': 'complete', 'result': {
            'revision': 1, 'applied': False, 'reviewed_cell_ids': ['cell-3'],
            'issues': [{'cell_id': 'cell-3', 'quote': '99'}],
        },
    }).encode()
    with pytest.raises(AssertionError, match='Semantic quote differs'):
        verify_table(item, payloads.__getitem__)


@pytest.mark.parametrize('source_changed', [False, True])
def test_verification_checks_pdf_identity_without_tables(tmp_path, source_changed):
    source_path = tmp_path / 'source.pdf'
    source_path.write_bytes(b'original document')
    expected_hash = hashlib.sha256(source_path.read_bytes()).hexdigest()
    if source_changed:
        source_path.write_bytes(b'changed document')
    with sqlite3.connect(tmp_path / 'library.db') as connection:
        connection.execute('create table manifests (id text primary key, source_pdf_path text, source_pdf_sha256 text)')
        connection.execute('insert into manifests values (?, ?, ?)', ('manifest', str(source_path), expected_hash))
    jobs = [{'id': 'job', 'status': 'complete', 'runs': {}, 'documents': [
        {'manifest_id': 'manifest', 'table_pages': []},
    ]}]

    result = verify_database(tmp_path, jobs)

    assert result['source_pdfs_verified'] == 1
    assert bool(result['errors']) == source_changed
    if source_changed:
        assert result['errors'][0] == {'source_hash_mismatch': str(source_path)}
