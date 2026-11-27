"""Verify every table in the current deployment inventory and its exports."""
import argparse
from collections import Counter
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openpyxl import load_workbook
from src.ingest.page_pipeline import atomic_json, file_hash


def verify_table(item, get):
    object_id = item['id']
    directory = Path(item['directory'])
    for attempt in range(3):
        detail = json.loads(get('/api/graphics?id=' + object_id))
        table = detail['table']
        export_url = '/api/graphic_export?id=' + object_id + '&format='
        exported_detail = json.loads(get(export_url + 'json'))
        record_export = json.loads(get(export_url + 'records'))
        csv_bytes = get(export_url + 'csv')
        csv_rows = list(csv.reader(io.StringIO(csv_bytes.decode('utf-8-sig'))))
        html_bytes = get(export_url + 'html')
        xlsx_bytes = get(export_url + 'xlsx')
        stored_detail = json.loads((directory / 'table.json').read_text(encoding='utf8'))
        alignment = json.loads((directory / 'body-alignment.json').read_text(encoding='utf8'))
        stored_csv = (directory / 'records.csv').read_bytes()
        stored_html = (directory / 'table.html').read_bytes()
        stored_xlsx = (directory / 'table.xlsx').read_bytes()
        semantic = json.loads(get('/api/table_semantic_result?id=' + object_id))
        after = json.loads(get('/api/graphics?id=' + object_id))
        if after['revision'] != detail['revision']:
            continue
        if stored_detail['revision'] != detail['revision']:
            raise ValueError('Stored exports have not reached the current table revision')
        assert detail['published'], 'Table is not published'
        assert exported_detail == detail, 'JSON export differs'
        assert record_export == table, 'Record JSON differs'
        assert stored_detail == detail, 'Stored JSON differs'
        assert stored_csv == csv_bytes, 'Stored CSV differs'
        assert stored_html == html_bytes, 'Stored HTML differs'
        assert len(csv_rows) == len(table['records']) + 1, 'CSV row count differs'
        assert all(len(row) == table['column_count'] + 2 for row in csv_rows), 'CSV column count differs'
        assert alignment['table_revision'] == detail['revision'], 'Body alignment revision differs'
        assert alignment['remaining_rows'] == 0, 'Body alignment has unprocessed rows'
        assert alignment['processed_rows'] == alignment['identifier_rows'], 'Body alignment coverage differs'
        assert len(alignment['rows']) == alignment['processed_rows'], 'Body alignment row count differs'
        known = {cell['id'] for cell in detail['cells']}
        html = html_bytes.decode('utf8')
        visible = [cell for cell in detail['cells'] if not cell['repeated_header'] and not cell.get('joined_into')]
        assert all(cell['id'] in html for cell in visible), 'HTML source cell missing'
        for row, record in zip(csv_rows[1:], table['records']):
            values = [record['values'][column['key']] for column in table['columns']]
            assert row[:-2] == [value['text'] or '' for value in values], 'CSV text differs'
            assert row[-2] == ','.join(map(str, record['pages'])), 'CSV source pages differ'
            source_ids = json.loads(row[-1])
            assert source_ids == [value.get('source_cell_ids', []) for value in values], 'CSV source cells differ'
            assert all(source_id in known for group in source_ids for source_id in group), 'Unknown CSV source cell'
        for content in (xlsx_bytes, stored_xlsx):
            workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
            try:
                excel_rows = [
                    ['' if value is None else str(value) for value in row]
                    for row in workbook['Records'].values
                ]
                assert excel_rows == csv_rows, 'Excel record values or sources differ'
                expected_sources = [
                    [cell['id'], anchor.get('scan_index'), json.dumps(anchor.get('polygon')), cell['text'],
                     cell['value_kind'], detail['status'], cell['source_row'], cell['column'],
                     cell['row_span'], cell['column_span']]
                    for cell in detail['cells'] for anchor in cell['anchors']
                ]
                excel_sources = list(workbook['Sources'].values)[1:]
                normalized_excel = [tuple('' if value is None else value for value in row) for row in excel_sources]
                normalized_sources = [tuple('' if value is None else value for value in row) for row in expected_sources]
                assert normalized_excel == normalized_sources, 'Excel source values differ'
            finally:
                workbook.close()
        quotes = 0
        required = table['semantic_review']['recommended']
        if semantic['status'] == 'complete':
            result = semantic['result']
            assert result['revision'] == detail['revision'], 'Semantic review revision differs'
            assert result['applied'] is False, 'Semantic suggestions have an unexpected application status'
            by_id = {cell['id']: cell['text'] for cell in detail['cells']}
            assert set(result['reviewed_cell_ids']) <= known, 'Unknown reviewed source cell'
            for suggestion in result['issues']:
                assert suggestion['cell_id'] in by_id, 'Unknown semantic source cell'
                assert suggestion['quote'] and suggestion['quote'] in by_id[suggestion['cell_id']], 'Semantic quote differs'
                quotes += 1
        return {
            'id': object_id, 'label': detail['label'], 'revision': detail['revision'],
            'pages': [part['scan_index'] for part in detail['fragments']],
            'records': len(table['records']), 'physical_cells': len(detail['cells']),
            'exports_passed': True, 'semantic_status': semantic['status'],
            'semantic_required': required, 'semantic_quotes_verified': quotes,
            'issue_counts': table['issue_counts'],
            'geometry_counts': dict(Counter(cell['geometry_level'] for cell in detail['cells'])),
            'body_checked_rows': alignment['processed_rows'], 'body_conflicts': alignment['conflicts'],
            'context_matched_units': alignment.get('context_matched_units', 0),
            'context_reference_count': alignment.get('context_reference_count', 0),
        }
    raise ValueError('Revision changed repeatedly during verification')


def verify_database(library, jobs):
    connection = sqlite3.connect((library / 'library.db').resolve().as_uri() + '?mode=ro', uri=True)
    errors = []
    assets = set()
    source_images = set()
    source_pdfs = set()
    try:
        integrity = connection.execute('pragma integrity_check').fetchone()[0]
        foreign_keys = connection.execute('pragma foreign_key_check').fetchall()
        queries = [
            'select c.crop_path from graphic_cells c join graphic_fragments f on c.fragment_id=f.id '
            'join graphic_objects o on f.object_id=o.id where o.run_id=?',
            'select f.crop_path from graphic_fragments f join graphic_objects o on f.object_id=o.id where o.run_id=?',
        ]
        for job in jobs:
            for document in job.get('documents', []):
                source = connection.execute(
                    'select source_pdf_path, source_pdf_sha256 from manifests where id=?',
                    (document['manifest_id'],),
                ).fetchone()
                if source is None or not source[0] or not source[1]:
                    errors.append({'manifest': document['manifest_id'], 'error': 'Source PDF identity missing'})
                else:
                    source_pdfs.add((source[0], source[1]))
                run_id = job.get('runs', {}).get(document['manifest_id'])
                if run_id is None:
                    if job['status'] == 'complete' and document['table_pages']:
                        errors.append({'job': job['id'], 'error': 'Completed document has no imported table run'})
                    continue
                run = connection.execute('select config, published from graphic_runs where id=?', (run_id,)).fetchone()
                if run is None:
                    errors.append({'run': run_id, 'error': 'Table run missing'})
                    continue
                config = json.loads(run[0])
                if not run[1]:
                    errors.append({'run': run_id, 'error': 'Table run is not published'})
                if job['status'] == 'complete' and set(config['pages']) != set(document['table_pages']):
                    errors.append({'run': run_id, 'error': 'Completed table page coverage differs'})
                for query in queries:
                    assets.update(Path(row[0]) for row in connection.execute(query, (run_id,)))
                source_images.update(connection.execute(
                    'select c.image_storage_path, f.source_hash from graphic_fragments f '
                    'join graphic_objects o on f.object_id=o.id join canvases c on f.canvas_id=c.id '
                    'where o.run_id=?', (run_id,),
                ))
        for source_path, expected_hash in source_pdfs | source_images:
            path = Path(source_path)
            if not path.is_file():
                errors.append({'missing_source': str(path)})
            elif file_hash(path) != expected_hash:
                errors.append({'source_hash_mismatch': str(path)})
        for path in assets:
            if not path.is_file():
                errors.append({'missing_asset': str(path)})
                continue
            with path.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            if path.stem != digest:
                errors.append({'asset_hash_mismatch': str(path)})
    finally:
        connection.close()
    return {
        'database_integrity': integrity, 'foreign_key_errors': len(foreign_keys),
        'unique_assets_verified': len(assets), 'source_pdfs_verified': len(source_pdfs),
        'source_images_verified': len(source_images), 'errors': errors,
    }


def verify(library, base_url):
    def get(path):
        with urllib.request.urlopen(base_url.rstrip('/') + path, timeout=60) as response:
            return response.read()

    jobs = json.loads(get('/api/table_jobs'))
    errors = []
    checks = []
    issues = Counter()
    geometry = Counter()
    if not jobs:
        errors.append({'error': 'No registered table deployment jobs'})
    expected_tables = 0
    for job in jobs:
        if not job.get('inventory'):
            if job.get('tables', 0):
                errors.append({'job': job['id'], 'error': 'Table inventory missing'})
            continue
        inventory = json.loads(get(job['inventory']))
        expected_tables += len(inventory)
        for item in inventory:
            try:
                check = verify_table(item, get)
                checks.append(check)
                issues.update(check['issue_counts'])
                geometry.update(check['geometry_counts'])
            except Exception as error:
                errors.append({'id': item['id'], 'error_type': type(error).__name__, 'message': str(error)})
    database = verify_database(library, jobs)
    errors.extend(database.pop('errors'))
    semantic_required = sum(bool(check['semantic_required']) for check in checks)
    semantic_complete = sum(check['semantic_required'] and check['semantic_status'] == 'complete' for check in checks)
    passed = not errors and database['database_integrity'] == 'ok' and not database['foreign_key_errors']
    return {
        'verified_at': datetime.now(timezone(timedelta(hours=8))).isoformat(),
        'status': 'passed' if passed else 'failed', 'scope': 'all tables in the current deployment inventories',
        'processing_complete': bool(jobs) and all(
            job['status'] == 'complete' and job['deployed_pages'] == job['expected_pages'] for job in jobs
        ),
        'semantic_complete': len(checks) == expected_tables and semantic_complete == semantic_required,
        'semantic_tables': semantic_required, 'semantic_tables_verified': semantic_complete,
        'semantic_quotes_verified': sum(check['semantic_quotes_verified'] for check in checks),
        'tables': len(checks), 'records': sum(check['records'] for check in checks),
        'physical_cells': sum(check['physical_cells'] for check in checks), **database,
        'body_checked_rows': sum(check['body_checked_rows'] for check in checks),
        'body_conflicts': sum(check['body_conflicts'] for check in checks),
        'context_matched_units': sum(check.get('context_matched_units', 0) for check in checks),
        'context_reference_count': sum(check.get('context_reference_count', 0) for check in checks),
        'issue_counts': dict(issues), 'geometry_counts': dict(geometry),
        'errors': errors, 'tables_verified': checks,
        'jobs': [{key: job.get(key) for key in (
            'id', 'status', 'deployed_pages', 'expected_pages', 'deployed_regions', 'expected_regions',
        )} for job in jobs],
        'character_accuracy': 'not measured',
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--library', type=Path, default=ROOT / 'data/processed/library')
    parser.add_argument('--base-url', default='http://127.0.0.1:18000')
    parser.add_argument('--output', type=Path, default=ROOT / 'data/processed/services/table-deployment-verification.json')
    args = parser.parse_args()
    result = verify(args.library.resolve(), args.base_url)
    atomic_json(args.output, result)
    print(json.dumps({key: value for key, value in result.items() if key != 'tables_verified'}, ensure_ascii=False), flush=True)
    raise SystemExit(0 if result['status'] == 'passed' else 1)


if __name__ == '__main__':
    main()
