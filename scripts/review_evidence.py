"""Run evidence-only extraction. No connection to the production library."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import fitz
import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.evidence_layout import read_page
from src.evidence_review import review
from src.ingest.page_pipeline import atomic_json, file_hash, job_lock
from src.io_utils import read_json
from src.model_api import OpenAIEndpoint
from src.settings import load_settings

MODEL = "deepseek-v4-pro"
API = "https://api.deepseek.com"
LOCK = threading.Lock()


def utc():
    return datetime.now(UTC).isoformat()


def versions():
    return {
        f: file_hash(ROOT / f)
        for f in (
            "src/evidence_layout.py",
            "src/evidence_review.py",
            "src/model_api.py",
            "scripts/review_evidence.py",
        )
    }


class Meter:
    """Reserve before dispatch. No unmetered retries or credential-bearing artifacts."""

    def __init__(self, ledger, limit):
        self.path, self.limit = ledger, limit
        self.entries = read_json(ledger) if ledger.exists() else []

    def reserve(self, name, stage, amount):
        with LOCK:
            if sum(e["charged"] for e in self.entries) + amount > self.limit:
                return None
            row = dict(job=name, stage=stage, charged=amount, started=utc())
            self.entries.append(row)
            atomic_json(self.path, self.entries)
            return row

    def finish(self, row, result):
        with LOCK:
            total = result.get("usage", {}).get("total_tokens")
            if type(total) is int and total > 0:
                row.update(tokens=total, charged=total)
            row.update(status=result["status"], finished=utc())
            atomic_json(self.path, self.entries)


class Caller:
    def __init__(self, name, key, meter, dest):
        self.name, self.meter, self.dest = name, meter, dest
        self.client = OpenAIEndpoint(API, MODEL, key, "json_object", timeout=190, trust_env=False)
        self.receipts = []

    def __call__(self, stage, system, data, limit):
        user = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        digest = hashlib.sha256(
            (self.client.model + stage + system + user + str(limit)).encode()
        ).hexdigest()
        path = self.dest / "calls" / (digest + ".json")
        if path.exists():
            result = read_json(path)
        else:
            entry = self.meter.reserve(self.name, stage, len((system + user).encode()) + limit + 512)
            if entry is None:
                result = dict(status="NeedsReview", reason="budget", data={})
            else:
                result = self.request(system, user, limit)
                self.meter.finish(entry, result)
                if result["status"] != "Failed":
                    atomic_json(path, result)
        self.receipts.append(
            dict(stage=stage, digest=digest, **{k: v for k, v in result.items() if k != "data"})
        )
        return result

    def request(self, system, user, limit):
        usage = {}
        try:
            envelope = self.client.complete(
                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                schema={},
                max_tokens=limit,
                extra={"thinking": {"type": "disabled"}},
                on_response=lambda e: usage.update(e.get("usage") or {}),
            )
            data = json.loads(envelope["choices"][0]["message"]["content"])
            if not isinstance(data, dict):
                raise ValueError("Expected object")
            return dict(status="Completed", usage=usage, data=data, model=envelope.get("model"))
        except (RuntimeError, TimeoutError, httpx.HTTPError) as exc:
            return dict(
                status="Failed",
                reason=str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__,
                usage=usage,
                data={},
            )
        except (ValueError, KeyError, TypeError, IndexError):
            return dict(status="NeedsReview", reason="unusable_response", usage=usage, data={})


def run_page(name, src, sha, args, meter, key):
    dest = args.out / name
    client = Caller(name, key, meter, dest)
    result = review(src, client)
    result.update(sha=sha, receipts=list(client.receipts), finished=utc())
    atomic_json(dest / "targeted.json", result)
    print(
        name,
        "targeted",
        result["counts"],
        sum(r.get("usage", {}).get("total_tokens", 0) for r in client.receipts),
        flush=True,
    )
    if args.compare:
        client.receipts = []
        ab = review(src, client, mode="full", first=result["first"])
        ab.update(sha=sha, receipts=client.receipts, finished=utc())
        atomic_json(dest / "full.json", ab)
        print(name, "full", ab["counts"], flush=True)


def plans(args):
    if args.plan:
        for name, case in read_json(args.plan).items():
            if not name.isidentifier():
                raise ValueError("Invalid case name")
            yield name, Path(case["pdf"]), int(case["page"]), case.get("sha")
    else:
        with fitz.open(args.pdf) as doc:
            pages = args.pages or range(1, len(doc) + 1)
        for number in pages:
            yield f"page_{number}", args.pdf, number, None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--pdf", type=Path)
    group.add_argument(
        "--plan", type=Path, help="JSON of case name to pdf, page, optional sha. No labels."
    )
    parser.add_argument("--pages", type=int, nargs="+")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--compare", action="store_true", help="Also run whole-page second read")
    parser.add_argument("--ledger", type=Path)
    parser.add_argument("--max-tokens", type=int, default=100000)
    parser.add_argument("--cloud", action="store_true", help="Send page text to DeepSeek")
    args = parser.parse_args()
    if not args.cloud:
        parser.error("Pass --cloud to authorize sending selected PDF text to DeepSeek")
    key = load_settings().get("DEEPSEEK_API_KEY") or getpass.getpass("DeepSeek key (hidden): ").strip()
    if not key:
        parser.error("DEEPSEEK_API_KEY is missing")
    ledger = args.ledger or args.out / "usage.json"
    args.out.mkdir(parents=True, exist_ok=True)
    with job_lock(ledger.with_suffix(".lock")):
        meter = Meter(ledger, args.max_tokens)
        tasks = list(plans(args))
        hashes = {pdf: file_hash(pdf) for pdf in {t[1] for t in tasks}}
        manifest = dict(code=versions(), model=MODEL, cases={k: [hashes[p], n] for k, p, n, _ in tasks})
        record = args.out / "manifest.json"
        if record.exists():
            if read_json(record)["input"] != manifest:
                parser.error("Existing output has different input or code. Use another directory.")
        else:
            atomic_json(record, dict(input=manifest, started=utc()))
        engine = None

        def ocr(image, **kwargs):
            nonlocal engine
            if engine is None:
                from rapidocr import RapidOCR

                engine = RapidOCR()
            return engine(image, **kwargs)

        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = []
            for name, path, page, sha in tasks:
                if sha and hashes[path] != sha:
                    raise ValueError("Input hash mismatch")
                with fitz.open(path) as doc:
                    if not 1 <= page <= len(doc):
                        raise ValueError("Pages start at 1")
                    source = read_page(doc[page - 1], engine=ocr)
                jobs.append(pool.submit(run_page, name, source, hashes[path], args, meter, key))
            for job in jobs:
                job.result()


if __name__ == "__main__":
    main()
