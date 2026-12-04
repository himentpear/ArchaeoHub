"""Run the bounded local LLM document review after rule-based ingestion."""

import argparse
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.db.session import get_session, init_db
from src.ingest.page_pipeline import atomic_json, file_hash
from src.local_document_review import run_local_followups
from src.model_api import OpenAIEndpoint
from src.toc_structure import collect_snapshot, export_toc_structure, run_local_toc_review


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", type=Path, required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--endpoint", default="http://127.0.0.1:18081/v1")
    parser.add_argument("--toc-budget", type=int, default=6)
    parser.add_argument("--per-family", type=int, default=2)
    args = parser.parse_args()
    if urlsplit(args.endpoint).hostname not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("The model endpoint must be local")
    if not 1 <= args.toc_budget <= 8:
        parser.error("The TOC budget must be between one and eight units")
    library = args.library.resolve()
    output = library / "llm-round"
    engine = init_db("sqlite:///" + (library / "library.db").as_posix())
    endpoint = OpenAIEndpoint(args.endpoint, args.model.name)
    identity = {**endpoint.identity, "sha256": file_hash(args.model)}
    os.environ["LOCAL_TOC_BASE_URL"] = args.endpoint
    os.environ["LOCAL_TOC_RESPONSE_FORMAT"] = "json_schema"
    os.environ["LOCAL_TOC_ENABLED"] = "true"
    report_path = output / "run.json"
    report = {"manifest_id": args.manifest, "model": identity, "status": "running",
              "approval": "pending_human_review", "cloud_calls": 0}
    atomic_json(report_path, report)
    try:
        with get_session(engine) as session:
            snapshot = collect_snapshot(session, args.manifest)
        atomic_json(output / "toc-source.json", snapshot)
        report["toc"] = run_local_toc_review(
            engine, args.manifest, output, model_path=args.model, max_nodes=args.toc_budget,
            batch_size=args.toc_budget, max_batches=1,
        )
        atomic_json(report_path, report)
        print("TOC:", report["toc"]["status"], report["toc"]["processed"], flush=True)
        report["followups"] = run_local_followups(
            engine, args.manifest, output, endpoint, model_identity=identity, per_family=args.per_family,
        )
        with get_session(engine) as session:
            export_toc_structure(session, args.manifest, output)
        report["status"] = ("completed" if
                            report["toc"]["status"] in {"completed", "completed_with_review", "no_candidates"}
                            and not report["toc"].get("errors") else "partial")
    except Exception as error:
        report["status"] = "partial" if "toc" in report else "failed"
        report["error"] = type(error).__name__
        raise
    finally:
        atomic_json(report_path, report)
        engine.dispose()
    print(json.dumps({"status": report["status"], "approval": report["approval"],
                      "archive": str(report_path)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
