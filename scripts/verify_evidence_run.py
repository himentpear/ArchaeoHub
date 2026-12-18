"""Replay frozen extraction and both grading passes offline, checking every saved response."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.evaluate_evidence import score, validate, verify_file
from scripts.review_evidence import Caller, read_json
from src.evidence_review import review


class OfflineOnly:
    def reserve(self, job, stage, amount):
        raise ValueError(f"Missing cached answer in {job}/{stage}. Network disabled.")


def match(actual, expected, label):
    if actual != expected:
        raise ValueError(f"Replay mismatch: {label}")


def replay(frozen, run):
    jobs = validate(frozen, run)
    freeze = read_json(frozen / "version.json")
    lock = read_json(frozen / "run-lock.json")
    verify_file(frozen / "history.json", freeze["history"])
    seen = set(read_json(frozen / "history.json"))
    if len(seen) != read_json(frozen / "lock.json")["historical_hashes"]:
        raise ValueError("Historical corpus mismatch")
    if not freeze["locked"] < read_json(frozen / "gold.json")["locked"] <= lock["locked"]:
        raise ValueError("Invalid freeze order")
    if len(jobs) != 4:
        raise ValueError("Expected four new reports")
    for name, job in jobs.items():
        case = job["case"]
        if case["sha"] in seen or len(case["positive"]) != 12 or len(case["negative"]) != 4:
            raise ValueError("Reused document or inconsistent test size")
        seen.add(case["sha"])
        path = run / name
        saved = read_json(path / "targeted.json")
        client = Caller(name, "", OfflineOnly(), path)
        actual = review(saved["source"], client)
        for k, v in actual.items():
            match(v, saved[k], f"{name}/{k}")
        match(client.receipts, saved["receipts"], f"{name}/receipts")
        if any(
            t["status"] == "Failed" for stage in ["first", "second"] for t in saved[stage]["outcomes"]
        ):
            raise ValueError(f"Failed model call in {name}")
    passed = []
    for seed, model in zip(lock["seeds"], lock["models"], strict=True):
        dest = run / "assessment" / model
        stored = read_json(dest / "results.json")
        match(stored["model"], model, "model")
        match(stored["seed"], seed, "seed")
        total = dict(positive=0, negative=0, total=0, controls=0, incomplete=0)
        for name, job in jobs.items():
            client = Caller(name, "", OfflineOnly(), dest / name)
            client.client.model = model
            result = score(job, client, seed)
            if any(r["status"] != "Completed" for r in client.receipts):
                raise ValueError("Missing grade")
            match(dict(result, receipts=client.receipts), stored["cases"][name], f"{name}/{model}")
            for k in total:
                total[k] += result[k]
        total["pass"] = (
            100 * total["positive"] >= 85 * total["total"]
            and not total["negative"]
            and not total["incomplete"]
        )
        match(total, stored["summary"], f"{model}/summary")
        print(model, total)
        passed.append(total["pass"])
    return len(passed) == 2 and all(passed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frozen", type=Path, default=Path("experiments/evidence_validation"))
    parser.add_argument("--run", type=Path, required=True)
    args = parser.parse_args()
    sys.exit(0 if replay(args.frozen, args.run) else 1)
