"""Index review attempts while keeping the full private result in object storage."""

import json
import sqlite3
import zlib
from contextlib import closing
from pathlib import Path

from ralph import artifacts, trace, usage
from ralph.refusals import failure_kind

from .db import connect_rw, readonly


def install(db):
    """Create the index within the caller's transaction, including during migration."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS review_attempts (
            attempt_id TEXT PRIMARY KEY NOT NULL,
            review_id TEXT NOT NULL,
            report_id TEXT,
            head_sha TEXT,
            merge_sha TEXT,
            base_sha TEXT,
            status TEXT NOT NULL,
            skipped INTEGER NOT NULL,
            review_completed_at TEXT,
            elapsed_seconds REAL,
            engine TEXT,
            stage_count INTEGER,
            finding_count INTEGER,
            challenge_count INTEGER,
            verifier_decision_count INTEGER,
            final_decision_count INTEGER,
            result_sha256 TEXT NOT NULL
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS review_attempts_review ON review_attempts(review_id)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS review_attempts_report ON review_attempts(report_id)"
    )
    db.execute("""
        CREATE TABLE IF NOT EXISTS review_stages (
            attempt_id TEXT NOT NULL REFERENCES review_attempts,
            name TEXT NOT NULL,
            status TEXT,
            model TEXT,
            failure_kind TEXT,
            error_type TEXT,
            model_turns INTEGER,
            tool_calls INTEGER,
            PRIMARY KEY (attempt_id, name)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS review_findings (
            attempt_id TEXT NOT NULL REFERENCES review_attempts,
            position INTEGER NOT NULL,
            finding_id TEXT,
            title TEXT,
            kind TEXT,
            severity TEXT,
            path TEXT,
            line INTEGER,
            side TEXT,
            summary TEXT,
            PRIMARY KEY (attempt_id, position)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS review_challenges (
            attempt_id TEXT NOT NULL REFERENCES review_attempts,
            candidate_id TEXT NOT NULL,
            source TEXT,
            title TEXT,
            outcome TEXT,
            reason TEXT,
            finding_id TEXT,
            PRIMARY KEY (attempt_id, candidate_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS review_decisions (
            attempt_id TEXT NOT NULL REFERENCES review_attempts,
            phase TEXT NOT NULL,
            position INTEGER NOT NULL,
            candidate_ids TEXT NOT NULL,
            disposition TEXT,
            reason TEXT,
            finding_id TEXT,
            PRIMARY KEY (attempt_id, phase, position)
        )
    """)


def _count(records):
    # NULL means not recorded or unsupported. Zero means an explicit empty set.
    return None if records is None else len(records)


def insert(db, attempt_id, result, digest):
    """Index a stored artifact, once, within the caller's write transaction."""
    existing = db.execute(
        "SELECT result_sha256 FROM review_attempts WHERE attempt_id = ?", (attempt_id,)
    ).fetchone()
    if existing:
        if existing[0] != digest:
            raise ValueError(f"Conflicting result for attempt {attempt_id}")
        return

    run = result.get("run") or {}
    if not attempt_id or not run.get("review_id") or not run.get("status"):
        raise ValueError("Missing attempt ID, review ID or run status")
    debug = trace.current_diagnostics(result)
    stages = debug.get("stages")
    findings = trace.findings_export(result)
    challenges = trace.challenge_records(debug)
    verifier = (
        (stages or {})
        .get("verifier", {})
        .get("decisions", debug.get("verifier_decisions"))
    )
    # The pipeline finalizes decisions even when the judge was skipped. If it
    # was interrupted, decisions may still be a copy of the verifier's work.
    final = debug.get("judge_decisions")
    if final is None and debug.get("decisions") != verifier:
        final = debug.get("decisions")
    db.execute(
        """INSERT INTO review_attempts (
            attempt_id, review_id, report_id, head_sha, merge_sha, base_sha,
            status, skipped, review_completed_at, elapsed_seconds, engine,
            stage_count, finding_count, challenge_count, verifier_decision_count,
            final_decision_count, result_sha256
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            attempt_id,
            run["review_id"],
            run.get("report_id"),
            result.get("head_sha"),
            result.get("merge_sha"),
            result.get("base_sha"),
            run["status"],
            bool(run.get("skipped")),
            run.get("review_completed_at"),
            run.get("elapsed_seconds"),
            trace.result_engine(result).get("name"),
            _count(stages),
            _count(findings),
            _count(challenges),
            _count(verifier),
            _count(final),
            digest,
        ),
    )
    for name, stage in (stages or {}).items():
        db.execute(
            """INSERT INTO review_stages (
                attempt_id, name, status, model, failure_kind, error_type,
                model_turns, tool_calls
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                attempt_id,
                name,
                stage.get("status"),
                stage.get("model"),
                failure_kind(stage),
                stage.get("error_type"),
                _count(stage.get("turns")),
                _count(stage.get("tools")),
            ),
        )
    for position, finding in enumerate(findings or [], 1):
        db.execute(
            """INSERT INTO review_findings (
                attempt_id, position, finding_id, title, kind, severity, path,
                line, side, summary
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                attempt_id,
                position,
                finding.get("id"),
                finding.get("title"),
                finding.get("kind"),
                finding.get("severity"),
                finding.get("path"),
                finding.get("line"),
                finding.get("side"),
                finding.get("summary"),
            ),
        )
    for challenge in challenges or []:
        db.execute(
            """INSERT INTO review_challenges (
                attempt_id, candidate_id, source, title, outcome, reason, finding_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                attempt_id,
                challenge["candidate_id"],
                challenge["source"],
                challenge["title"],
                challenge["outcome"],
                challenge["reason"],
                challenge["finding_id"],
            ),
        )
    for phase, decisions in (("verifier", verifier), ("final", final)):
        for position, decision in enumerate(decisions or [], 1):
            db.execute(
                """INSERT INTO review_decisions (
                    attempt_id, phase, position, candidate_ids, disposition,
                    reason, finding_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    attempt_id,
                    phase,
                    position,
                    json.dumps(decision["candidate_ids"]),
                    decision.get("disposition"),
                    decision.get("reason"),
                    (decision.get("finding") or {}).get("id"),
                ),
            )


def save(ledger_path: Path, attempt_id: str, result: dict) -> str:
    """Store the object before exposing its digest, even for zero-request runs."""
    digest = artifacts.put(Path(ledger_path).parent / "evidence" / "objects", result)
    with closing(connect_rw(ledger_path)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        install(db)
        insert(db, attempt_id, result, digest)
    return digest


class EvidenceError(ValueError):
    """The referenced review could not be safely retrieved."""


def receipt(result):
    """Keep delivery metadata and the immutable attempt binding in the queue."""
    run = result.get("run") or {}
    if "attempt_id" not in run:
        # An uncaptured review must still be deliverable after a storage failure.
        return result
    return {
        "schema_version": 1,
        "head_sha": result["head_sha"],
        "base_sha": result.get("base_sha"),
        "merge_sha": result.get("merge_sha"),
        "run": {
            key: run[key]
            for key in (
                "review_id",
                "attempt_id",
                "report_id",
                "report_url",
                "status",
                "skipped",
                "review_completed_at",
            )
            if key in run
        },
    }


def resolve_job(state_dir, job, saved):
    """Use the queue row for identity, independently of the saved payload."""
    return resolve(
        state_dir,
        saved,
        repo_id=job["repo_id"],
        number=job["number"],
        job_id=job["id"],
        generation=job["generation"],
        head=job["head"],
    )


def resolve(
    state_dir, saved, *, repo_id, number, job_id, generation, head, indexed=False
):
    """Resolve a delivery receipt. Offline recovery may also use a unique import."""
    if not isinstance(saved, dict) or not isinstance(saved.get("run", {}), dict):
        raise EvidenceError("invalid review receipt")
    run = saved.get("run", {})
    ledger = Path(state_dir) / "usage.sqlite3"
    bound = "attempt_id" in run
    if not bound and not (indexed and ledger.is_file()):
        return saved
    report_id = f"{number}-{head}-{job_id}-{generation}"
    review_id = f"pr:{repo_id}:{number}:{job_id}:{generation}"
    try:
        with readonly(ledger) as db:
            if bound:
                rows = db.execute(
                    "SELECT * FROM review_attempts WHERE attempt_id = ?",
                    (run["attempt_id"],),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM review_attempts WHERE report_id = ? LIMIT 2",
                    (report_id,),
                ).fetchall()
                if not rows:
                    return saved
                # Imported core reviews can predate repository-qualified IDs.
                original = f"pr:{number}:{job_id}:{generation}"
                if repo_id == "core" and run.get("review_id") == original:
                    review_id = original
            if len(rows) != 1:
                raise EvidenceError("missing or ambiguous review attempt")
            row = rows[0]
            attempt_id = row["attempt_id"]
            if (
                row["review_id"] != review_id
                or row["report_id"] != report_id
                or row["head_sha"] != head
                or saved.get("head_sha") != head
                or row["merge_sha"] != saved.get("merge_sha")
                or row["base_sha"] != saved.get("base_sha")
                or row["status"] != run.get("status")
                or run.get("review_id", review_id) != review_id
                or run.get("report_id", report_id) != report_id
            ):
                raise EvidenceError("review receipt does not match the job")
            summary = (
                usage.attempt_summary(db, review_id, attempt_id) if bound else None
            )

        result = artifacts.get(
            ledger.parent / "evidence" / "objects", row["result_sha256"]
        )
        source = result["run"]
        if (
            source["review_id"] != review_id
            or source["report_id"] != report_id
            or source.get("attempt_id", attempt_id) != attempt_id
            or (bound and "attempt_id" not in source)
            or source.get("repository_id", repo_id) != repo_id
            or source["status"] != row["status"]
            or result["head_sha"] != head
            or result.get("merge_sha") != row["merge_sha"]
            or result.get("base_sha") != row["base_sha"]
        ):
            raise EvidenceError("review object does not match its index")
    except EvidenceError:
        raise
    except (
        OSError,
        EOFError,
        zlib.error,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        sqlite3.Error,
    ):
        raise EvidenceError("unreadable review evidence") from None

    # Failed runs retain private diagnostics here. Public diagnostics can only
    # come from validated output.data. Links belong to the delivery, not the run.
    source.pop("attempt", None)
    source.pop("review_feedback", None)
    config = (result.get("engine") or {}).get("config")
    if isinstance(config, dict):
        config.pop("prompts", None)
    source.pop("report_url", None)
    if run.get("report_url"):
        source["report_url"] = run["report_url"]
    if bound:
        source["usage"] = summary
    return result
