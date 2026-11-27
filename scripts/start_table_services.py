"""Restore the local table services and resume the registered full-report batch."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.ingest.page_pipeline import atomic_json, job_lock
from src.settings import load_settings

LIBRARY = ROOT / 'data/processed/library'
STAGING = ROOT / 'data/processed/benchmarks/tables-reprocessed-20261115'
SERVICES = ROOT / 'data/processed/services'


def existing_process(script, marker):
    def literal(value):
        return "'" + str(value).replace("'", "''") + "'"

    expression = (
        "Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and "
        f"$_.CommandLine -match [regex]::Escape({literal(script.name)}) -and "
        f"$_.CommandLine -match [regex]::Escape({literal(marker)}) }} "
        "| Select-Object -ExpandProperty ProcessId"
    )
    powershell = (
        Path(os.environ.get('SystemRoot', 'C:/Windows'))
        / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    )
    result = subprocess.run(
        [str(powershell), '-NoProfile', '-NonInteractive', '-Command', expression],
        capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW, check=True,
    )
    return [int(line.strip()) for line in result.stdout.splitlines() if line.strip().isdigit()]


def healthy(port):
    headers = {}
    path = '/health'
    if port == 18081:
        path = '/v1/models'
        key = load_settings().get('LOCAL_LLM_API_KEY')
        if key:
            headers['Authorization'] = 'Bearer ' + key
    try:
        request = urllib.request.Request(f'http://127.0.0.1:{port}{path}', headers=headers)
        with urllib.request.urlopen(request, timeout=3) as response:
            result = json.load(response)
        if not isinstance(result, dict):
            return False
        if port == 18081:
            return result.get('object') == 'list' and bool(result.get('data'))
        return result.get('status') == 'ok'
    except (OSError, ValueError):
        return False


def launch(name, interpreter, script, arguments, marker, port=None):
    if port and healthy(port):
        return {'name': name, 'status': 'running'}
    pids = existing_process(script, marker)
    process = None
    if not pids:
        if port:
            with socket.socket() as probe:
                if probe.connect_ex(('127.0.0.1', port)) == 0:
                    raise RuntimeError(f'Port {port} is occupied by an unhealthy service')
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_BREAKAWAY_FROM_JOB
        command = [str(interpreter), '-u', str(script), *arguments]
        environment = {**os.environ, 'OCR_TIMEOUT': '14400'}
        with (
            (SERVICES / f'{name}.stdout.log').open('ab') as out,
            (SERVICES / f'{name}.stderr.log').open('ab') as err,
        ):
            try:
                process = subprocess.Popen(
                    command, cwd=ROOT, stdout=out, stderr=err, env=environment, creationflags=flags,
                )
            except OSError as error:
                if error.winerror != 5:
                    raise
                process = subprocess.Popen(
                    command, cwd=ROOT, stdout=out, stderr=err, env=environment,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
        pids = [process.pid]
        (SERVICES / f'{name}.pid').write_text(str(process.pid), encoding='utf8')
    if port:
        deadline = time.monotonic() + 120
        while not healthy(port):
            if process is not None and process.poll() is not None:
                raise RuntimeError(f'{name} exited during startup with code {process.returncode}')
            if time.monotonic() >= deadline:
                raise RuntimeError(f'{name} startup exceeded its time limit')
            time.sleep(1)
    return {'name': name, 'status': 'running', 'pids': pids}


def main():
    if os.name != 'nt':
        raise RuntimeError('This launcher targets the deployed Windows workstation')
    SERVICES.mkdir(parents=True, exist_ok=True)
    python = ROOT / '.venv/Scripts/python.exe'
    runtime = ROOT / 'data/processed/models/graphics-runtime/Scripts/python.exe'
    specifications = [
        ('ocr', runtime, ROOT / 'scripts/serve_ocr.py', ['--port', '18082'], '--port 18082', 18082),
        ('model', python, ROOT / 'scripts/serve_model.py', [
            '--model', str(ROOT / 'data/processed/models/Qwen3-4B-Q4_K_M.gguf'),
            '--port', '18081',
        ], '--port 18081', 18081),
        ('grounding', ROOT / 'data/processed/models/grounding-runtime/Scripts/python.exe',
         ROOT / 'scripts/serve_grounding.py', ['--port', '18083'], '--port 18083', 18083),
        ('library', python, ROOT / 'scripts/serve_library.py', [
            '--library', str(LIBRARY), '--port', '18000',
        ], '--port 18000', 18000),
        ('tables-deploy', python, ROOT / 'scripts/deploy_table_batch.py', [
            '--staging', str(STAGING), '--library', str(LIBRARY), '--watch',
        ], str(STAGING), None),
        ('tables-semantic', python, ROOT / 'scripts/review_table_jobs.py', [
            '--library', str(LIBRARY), '--watch',
        ], str(LIBRARY), None),
    ]
    results = []
    with job_lock(SERVICES / 'table-service-start.lock'):
        for specification in specifications:
            result = launch(*specification)
            results.append(result)
            print(json.dumps(result), flush=True)
        atomic_json(SERVICES / 'table-services.json', {'updated_at': time.time(), 'services': results})


if __name__ == '__main__':
    main()
