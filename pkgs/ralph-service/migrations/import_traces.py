"""One-time import of complete, identified Ralph diagnostics into a private ledger."""

from collections import Counter
import json
from pathlib import Path
import sys
import uuid

from ralph import artifacts, trace, usage
from ralph_service import db, evidence


def jobs_by_review(path):
    jobs = {}
    with db.readonly(path) as conn:
        for row in conn.execute(
            "SELECT repo_id,number,id,generation,head,merge_sha,review_result IS NOT NULL AS saved FROM jobs"
        ):
            repo = row["repo_id"]
            key = f"{row['number']}:{row['id']}:{row['generation']}"
            jobs[f"pr:{repo}:{key}"] = row
            if repo == "core":
                jobs[f"pr:{key}"] = row
    return jobs


def migrate(state, reports):
    ledger = state / "usage.sqlite3"
    if not ledger.is_file():
        raise FileNotFoundError(ledger)
    jobs = jobs_by_review(state / "jobs.sqlite3")
    usage.Ledger(ledger)
    counts = Counter()
    paths = sorted(state.glob("review-traces/*.json")) + sorted(
        state.glob("repos/*/review-traces/*.json")
    )
    linked = set()
    for path in paths:
        try:
            result = json.loads(path.read_bytes())
        except ValueError:
            counts["invalid_json"] += 1
            continue
        if not trace.current_diagnostics(result):
            counts["unsupported"] += 1
            continue
        run = result["run"]
        job = jobs.get(run["review_id"])
        repo = "core" if path.parent.parent == state else path.parent.parent.name
        if (
            not job
            or job["repo_id"] != repo
            or job["number"] != result["pr"]
            or job["head"] != result["head_sha"]
            or job["merge_sha"] != result.get("merge_sha")
        ):
            raise ValueError(f"Job mismatch for {path.name}")
        # Strip the old clipped public projection. Full diagnostics are in result.
        result.pop("trace", None)
        report_id = f"{job['number']}-{job['head']}-{job['id']}-{job['generation']}"
        directory = reports if repo == "core" else reports / repo
        public = directory / f"{report_id}.json"
        if job["saved"] and public.is_file():
            report = json.loads(public.read_bytes())
            if report["report_id"] != report_id or report["head"] != job["head"]:
                raise ValueError(f"Report mismatch for {path.name}")
            if report.get("status") == run["status"]:
                if (
                    report_id in linked
                    or run.setdefault("report_id", report_id) != report_id
                ):
                    raise ValueError(f"Ambiguous attempt for {report_id}")
                linked.add(report_id)
        # A source file identifies an attempt. A review ID can span retries.
        attempt = str(
            uuid.uuid5(uuid.NAMESPACE_URL, f"ralph:{path.relative_to(state)}")
        )
        digest = evidence.save(ledger, attempt, result)
        if artifacts.get(state / "evidence" / "objects", digest) != result:
            raise ValueError(f"Artifact mismatch for {path.name}")
        counts["verified"] += 1
        if counts["verified"] % 500 == 0:
            print(dict(counts), flush=True)
    with db.readonly(ledger) as conn:
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Broken reference")
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Ledger integrity check failed")
    return counts


if __name__ == "__main__":
    print(dict(migrate(Path(sys.argv[1]), Path(sys.argv[2]))))
