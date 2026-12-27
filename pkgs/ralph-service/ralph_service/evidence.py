"""Index review attempts while keeping the full private result in object storage."""

import json
from contextlib import closing
from pathlib import Path

from ralph import artifacts, trace
from ralph.refusals import failure_kind

from .db import connect_rw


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
