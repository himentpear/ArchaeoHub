"""Service recovery regressions without starting inference processes."""
import io
import json
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from scripts import start_table_services


@pytest.mark.parametrize('port', [18000, 18081, 18082])
def test_health_uses_the_service_endpoint(monkeypatch, port):
    payload = {'object': 'list', 'data': [{'id': 'local-model'}]}
    if port != 18081:
        payload = {'status': 'ok'}
    urlopen = Mock(return_value=io.BytesIO(json.dumps(payload).encode()))
    monkeypatch.setattr(start_table_services.urllib.request, 'urlopen', urlopen)
    monkeypatch.setattr(start_table_services, 'load_settings', lambda: {'LOCAL_LLM_API_KEY': 'test-key'})

    assert start_table_services.healthy(port)
    request = urlopen.call_args.args[0]
    expected_path = '/v1/models' if port == 18081 else '/health'
    assert request.full_url == f'http://127.0.0.1:{port}{expected_path}'
    assert urlopen.call_args.kwargs['timeout'] == 3
    if port == 18081:
        assert request.get_header('Authorization') == 'Bearer test-key'


@pytest.mark.parametrize('payload', [[], {'object': 'list', 'data': []}, {'status': 'ok'}])
def test_model_health_rejects_missing_model(monkeypatch, payload):
    monkeypatch.setattr(start_table_services, 'load_settings', lambda: {})
    monkeypatch.setattr(
        start_table_services.urllib.request, 'urlopen',
        lambda *args, **kwargs: io.BytesIO(json.dumps(payload).encode()),
    )
    assert not start_table_services.healthy(18081)


def test_health_handles_unavailable_endpoint(monkeypatch):
    urlopen = Mock(side_effect=HTTPError('http://127.0.0.1:18000/health', 503, 'starting', {}, None))
    monkeypatch.setattr(start_table_services.urllib.request, 'urlopen', urlopen)
    assert not start_table_services.healthy(18000)


def test_recovery_reuses_healthy_model(monkeypatch):
    monkeypatch.setattr(start_table_services, 'healthy', lambda port: True)
    popen = Mock()
    find_process = Mock()
    monkeypatch.setattr(start_table_services.subprocess, 'Popen', popen)
    monkeypatch.setattr(start_table_services, 'existing_process', find_process)

    result = start_table_services.launch(
        'model', Path('python.exe'), Path('serve_model.py'), [], '--port 18081', 18081,
    )

    assert result == {'name': 'model', 'status': 'running'}
    popen.assert_not_called()
    find_process.assert_not_called()


def test_recovery_reuses_existing_worker(monkeypatch):
    monkeypatch.setattr(start_table_services, 'existing_process', lambda script, marker: [123, 456])
    popen = Mock()
    monkeypatch.setattr(start_table_services.subprocess, 'Popen', popen)

    result = start_table_services.launch(
        'tables-deploy', Path('python.exe'), Path('deploy_table_batch.py'), [], 'staging',
    )

    assert result['pids'] == [123, 456]
    popen.assert_not_called()
