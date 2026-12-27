"""Durable work queue for pull request reviews."""

import copy
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path

from ralph import progress, stats_changes
from . import db as db_util
from . import delivery, evidence


def _profile_name(identity):
    if identity and identity.get("name") == "current":
        profile = (identity.get("config") or {}).get("profile")
        if isinstance(profile, dict):
            return profile.get("name")
    return None


def _result_metadata(result):
    if not isinstance(result, dict):
        return None, None
    run = result.get("run")
    review_status = None
    if isinstance(run, dict):
        if run.get("skipped"):
            review_status = "skipped"
        elif isinstance(run.get("status"), str):
            review_status = run["status"]
    output = result.get("output")
    exports = output.get("exports") if isinstance(output, dict) else None
    findings = exports.get("findings") if isinstance(exports, dict) else None
    if not isinstance(findings, list):
        return review_status, None
    counts = {}
    for item in findings:
        if isinstance(item, dict) and isinstance(item.get("severity"), str):
            severity = item["severity"]
            counts[severity] = counts.get(severity, 0) + 1
    return review_status, json.dumps(counts, sort_keys=True)


_STAGE_COMPACT_DROP_KEYS = (
    "instructions",
    "challenges",
    "decisions",
    "verifier_decisions",
    "stage_outputs",
    "historical_context",
)
_DATA_COMPACT_DROP_KEYS = (
    "judge_decisions",
    "verifier_decisions",
    "stage_outputs",
    "historical_context",
)


def compact_review_result(result):
    """Drop duplicated and trace-only blobs already archived in report files."""
    if not isinstance(result, dict):
        return result
    compact = dict(result)
    run = compact.get("run")
    if isinstance(run, dict) and "review_feedback" in run:
        run_copy = dict(run)
        run_copy.pop("review_feedback", None)
        compact["run"] = run_copy
    engine = compact.get("engine")
    if isinstance(engine, dict) and isinstance(engine.get("config"), dict):
        config = engine["config"]
        if "prompts" in config:
            config_copy = dict(config)
            config_copy.pop("prompts", None)
            compact["engine"] = {**engine, "config": config_copy}
    output = compact.get("output")
    if isinstance(output, dict) and isinstance(output.get("data"), dict):
        exports = output.get("exports")
        data = dict(output["data"])
        if isinstance(exports, dict) and "review_memory" in exports:
            data.pop("review_memory", None)
        for key in _DATA_COMPACT_DROP_KEYS:
            data.pop(key, None)
        stages = data.get("stages")
        if isinstance(stages, dict):
            compact_stages = {}
            for name, stage in stages.items():
                if isinstance(stage, dict):
                    stage_copy = {
                        key: value
                        for key, value in stage.items()
                        if key not in _STAGE_COMPACT_DROP_KEYS
                    }
                    compact_stages[name] = stage_copy
                else:
                    compact_stages[name] = stage
            data["stages"] = compact_stages
        compact["output"] = {**output, "data": data}
    return compact


SCHEMA_VERSION = 2
DELIVERY_RETRY_SECONDS = (60, 300, 900, 3600)
MAX_DELIVERY_ATTEMPTS = 28


def _provider_delay(error):
    """Return an HTTP error's numeric Retry-After, if it has one."""
    headers = getattr(error, "headers", None)
    value = headers.get("Retry-After") if headers is not None else None
    return int(value) if value and value.isdecimal() else 0


def _repository_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", value):
        raise ValueError("repository ID must be a lowercase configuration key")
    return value


class JobStore:
    def __init__(
        self,
        path,
        *,
        repo_id="core",
        global_limit=None,
        repository_limits=None,
        max_attempts=2,
        retry_base_seconds=30,
        retry_max_seconds=300,
        initialize=True,
    ):
        if max_attempts < 1 or retry_base_seconds < 0 or retry_max_seconds < 0:
            raise ValueError("retry limits must be non-negative")
        self.path = path
        self.repo_id = _repository_id(repo_id)
        self._scoped = False
        self.global_limit = global_limit
        self.repository_limits = dict(repository_limits or {})
        if global_limit is not None and global_limit < 1:
            raise ValueError("global concurrency must be positive")
        for key, limit in self.repository_limits.items():
            _repository_id(key)
            if limit < 1:
                raise ValueError("repository concurrency must be positive")
        self.max_attempts = max_attempts
        self.retry_base_seconds = retry_base_seconds
        self.retry_max_seconds = retry_max_seconds
        if not initialize:
            if not os.path.isfile(path):
                raise FileNotFoundError(path)
            with self._connection() as db:
                if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                    raise RuntimeError("unsupported job database schema version")
            return
        with self._connection(write=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            existing = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
            if version not in {0, 1, SCHEMA_VERSION}:
                raise RuntimeError("unsupported job database schema version")
            if existing and "repo_id" not in existing:
                raise RuntimeError(
                    "job database requires explicit repository migration"
                )
            if existing and version != SCHEMA_VERSION:
                if db.execute(
                    "SELECT 1 FROM jobs WHERE status = 'running' LIMIT 1"
                ).fetchone():
                    raise RuntimeError(
                        "drain legacy review workers before upgrading the job database"
                    )
            db.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY,
                    repo_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    generation INTEGER NOT NULL,
                    base_ref TEXT NOT NULL,
                    head TEXT NOT NULL,
                    action TEXT NOT NULL,
                    force INTEGER NOT NULL,
                    engine_identity TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt REAL NOT NULL DEFAULT 0,
                    review_result TEXT,
                    token TEXT,
                    error TEXT,
                    created_at INTEGER,
                    completed_at INTEGER,
                    review_status TEXT,
                    finding_counts TEXT,
                    UNIQUE(repo_id, number, generation)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS execution_attempts (
                    job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
                    token TEXT NOT NULL UNIQUE,
                    unit_name TEXT NOT NULL UNIQUE
                )
            """)
            delivery.initialize(db)
            columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
            if "engine_identity" not in columns:
                raise RuntimeError("unsupported legacy job database schema")
            for column, definition in (
                ("base_sha", "TEXT"),
                ("merge_sha", "TEXT"),
                ("created_at", "INTEGER"),
                ("completed_at", "INTEGER"),
                ("review_status", "TEXT"),
                ("finding_counts", "TEXT"),
            ):
                if column not in columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {column} {definition}")
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS jobs_one_pending_per_pr
                    ON jobs(repo_id, number) WHERE status = 'pending'
            """)
            stats_changes.install(db, "jobs", "id")
            db.execute(
                "CREATE TABLE IF NOT EXISTS review_requests (repo_id TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY(repo_id, id))"
            )
            db.execute("""
                CREATE TABLE IF NOT EXISTS reconciliation (
                    repo_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    epoch INTEGER NOT NULL,
                    base_override TEXT,
                    action TEXT NOT NULL,
                    force INTEGER NOT NULL,
                    engine_identity TEXT NOT NULL,
                    token TEXT,
                    next_attempt REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY(repo_id, number)
                )
            """)
            db.execute("DROP INDEX IF EXISTS jobs_one_running")
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS jobs_one_running_per_pr
                    ON jobs(repo_id, number) WHERE status = 'running'
            """)

            db.execute(
                "CREATE TABLE IF NOT EXISTS scheduler (id INTEGER PRIMARY KEY CHECK(id = 1), last_repo TEXT)"
            )
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def for_repository(self, repo_id):
        """Return a PR-scoped view without opening or migrating the shared store."""
        view = copy.copy(self)
        view.repo_id = _repository_id(repo_id)
        view._scoped = True
        return view

    def _check_job(self, job):
        if self._scoped and job["repo_id"] != self.repo_id:
            raise ValueError("job belongs to another repository")

    def _connection(self, *, write=False):
        return db_util.connection(self.path, write=write)

    @staticmethod
    def _job(row):
        if row is None:
            return None
        job = dict(row)
        job["force"] = bool(job["force"])
        job["review_result"] = (
            json.loads(job["review_result"])
            if job["review_result"] is not None
            else None
        )
        job["engine_identity"] = (
            json.loads(job["engine_identity"])
            if job["engine_identity"] is not None
            else None
        )
        job["finding_counts"] = (
            json.loads(job["finding_counts"])
            if job.get("finding_counts") is not None
            else None
        )
        return job

    def enqueue(
        self,
        number,
        base_ref,
        head,
        action,
        force=False,
        *,
        engine_identity,
        request_id=None,
    ):
        """Enqueue already resolved input, coalescing equivalent desired work."""
        with self._connection(write=True) as db:
            return self._enqueue(
                db, number, base_ref, head, action, force, engine_identity, request_id
            )

    def _enqueue(
        self,
        db,
        number,
        base_ref,
        head,
        action,
        force,
        engine_identity,
        request_id=None,
    ):
        if request_id is not None:
            if not db.execute(
                "INSERT OR IGNORE INTO review_requests VALUES (?, ?)",
                (self.repo_id, request_id),
            ).rowcount:
                return False
        identity = json.dumps(engine_identity, sort_keys=True)
        pending = db.execute(
            "SELECT * FROM jobs WHERE repo_id = ? AND number = ? AND status = 'pending'",
            (self.repo_id, number),
        ).fetchone()
        latest = db.execute(
            "SELECT * FROM jobs WHERE repo_id = ? AND number = ? ORDER BY generation DESC LIMIT 1",
            (self.repo_id, number),
        ).fetchone()
        # Retargeting changes the review, ordinary movement of the branch does not.
        if (
            latest
            and latest["head"] == head
            and latest["base_ref"] == base_ref
            and not force
        ):
            return False
        # An ordinary update must retain an explicitly requested high review.
        active = pending or latest
        if active and active["status"] in {"pending", "running", "retry"}:
            previous = (
                (json.loads(active["engine_identity"]) or {})
                if active["engine_identity"]
                else {}
            )
            if (
                not force
                and _profile_name(previous) == "high"
                and _profile_name(engine_identity) == "default"
            ):
                identity = active["engine_identity"]
                if pending or active["head"] != head or active["base_ref"] != base_ref:
                    force = force or bool(active["force"])
        if pending:
            if (
                pending["head"] == head
                and pending["base_ref"] == base_ref
                and pending["engine_identity"] == identity
            ):
                if force and not pending["force"]:
                    db.execute(
                        "UPDATE jobs SET force = 1 WHERE id = ?", (pending["id"],)
                    )
                    return True
                return False
            generation = latest["generation"] + 1
            db.execute(
                """
                UPDATE jobs SET generation = ?, base_ref = ?, head = ?,
                    action = ?, force = ?, engine_identity = ?,
                    attempts = 0, error = NULL, created_at = ?
                WHERE id = ?
            """,
                (
                    generation,
                    base_ref,
                    head,
                    action,
                    int(force),
                    identity,
                    int(time.time()),
                    pending["id"],
                ),
            )
            return True

        now = int(time.time())
        if latest and latest["status"] == "retry":
            db.execute(
                """
                UPDATE jobs SET status = 'superseded', next_attempt = 0,
                    completed_at = ?
                WHERE id = ?
            """,
                (now, latest["id"]),
            )
        generation = latest["generation"] + 1 if latest else 1
        db.execute(
            """
            INSERT INTO jobs (repo_id, number, generation, base_ref, head, action,
                              force, engine_identity, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
        """,
            (
                self.repo_id,
                number,
                generation,
                base_ref,
                head,
                action,
                int(force),
                identity,
                now,
            ),
        )
        return True

    def reconcile_hint(
        self, number, base_ref, action, force=False, *, engine_identity, request_id=None
    ):
        """Durably request an authoritative read without invalidating running work."""
        with self._connection(write=True) as db:
            if (
                request_id is not None
                and not db.execute(
                    "INSERT OR IGNORE INTO review_requests VALUES (?, ?)",
                    (self.repo_id, request_id),
                ).rowcount
            ):
                return False
            previous = db.execute(
                "SELECT * FROM reconciliation WHERE repo_id = ? AND number = ?",
                (self.repo_id, number),
            ).fetchone()
            override = base_ref if base_ref.startswith("sha:") else None
            if previous:
                old_identity = json.loads(previous["engine_identity"])
                if (
                    not force
                    and _profile_name(old_identity) == "high"
                    and _profile_name(engine_identity) == "default"
                ):
                    engine_identity = old_identity
                if not force:
                    override = previous["base_override"]
                force = force or bool(previous["force"])
            identity = json.dumps(engine_identity, sort_keys=True)
            db.execute(
                """
                INSERT INTO reconciliation (repo_id, number, epoch, base_override, action, force, engine_identity, next_attempt)
                VALUES (?, ?, 1, ?, ?, ?, ?, ?)
                ON CONFLICT(repo_id, number) DO UPDATE SET epoch = epoch + 1,
                    base_override = excluded.base_override, action = excluded.action,
                    force = excluded.force, engine_identity = excluded.engine_identity,
                    next_attempt = excluded.next_attempt
            """,
                (
                    self.repo_id,
                    number,
                    override,
                    action,
                    int(force),
                    identity,
                    time.time(),
                ),
            )
            return True

    def claim_reconciliation(self):
        with self._connection(write=True) as db:
            row = db.execute(
                "SELECT * FROM reconciliation WHERE repo_id = ? AND token IS NULL AND next_attempt <= ? ORDER BY next_attempt, number LIMIT 1",
                (self.repo_id, time.time()),
            ).fetchone()
            if row is None:
                return None
            hint = dict(row)
            hint["token"] = uuid.uuid4().hex
            hint["engine_identity"] = json.loads(hint["engine_identity"])
            db.execute(
                "UPDATE reconciliation SET token = ? WHERE repo_id = ? AND number = ?",
                (hint["token"], self.repo_id, hint["number"]),
            )
            return hint

    def finish_reconciliation(self, hint, base_ref=None, head=None):
        if hint["repo_id"] != self.repo_id:
            raise ValueError("reconciliation belongs to another repository")
        with self._connection(write=True) as db:
            row = db.execute(
                "SELECT * FROM reconciliation WHERE repo_id = ? AND number = ? AND token = ?",
                (self.repo_id, hint["number"], hint["token"]),
            ).fetchone()
            if row is None:
                return False
            if row["epoch"] != hint["epoch"]:
                db.execute(
                    "UPDATE reconciliation SET token = NULL WHERE repo_id = ? AND number = ?",
                    (self.repo_id, hint["number"]),
                )
                return False
            queued = False
            reason = "pr_closed"
            if head is not None:
                queued = self._enqueue(
                    db,
                    hint["number"],
                    hint["base_override"] or base_ref,
                    head,
                    hint["action"],
                    bool(hint["force"]),
                    hint["engine_identity"],
                )
                reason = (
                    "enqueued"
                    if queued
                    else ("already_pending" if hint["force"] else "head_unchanged")
                )
            db.execute(
                "DELETE FROM reconciliation WHERE repo_id = ? AND number = ?",
                (self.repo_id, hint["number"]),
            )
        logging.info(
            "review enqueue repo_id=%s pr=%d action=%s head=%s force=%s queued=%s reason=%s",
            self.repo_id,
            hint["number"],
            hint["action"],
            head[:12] if head else "-",
            bool(hint["force"]),
            queued,
            reason,
        )
        return True

    def retry_reconciliation(self, hint):
        if hint["repo_id"] != self.repo_id:
            raise ValueError("reconciliation belongs to another repository")
        with self._connection(write=True) as db:
            db.execute(
                """
                UPDATE reconciliation SET token = NULL,
                    next_attempt = CASE WHEN epoch = ? THEN ? ELSE next_attempt END
                WHERE repo_id = ? AND number = ? AND token = ?
            """,
                (
                    hint["epoch"],
                    time.time() + self.retry_base_seconds,
                    self.repo_id,
                    hint["number"],
                    hint["token"],
                ),
            )

    def recover_reconciliation(self):
        """Release hints owned by the previous singleton coordinator."""
        with self._connection(write=True) as db:
            return db.execute(
                "UPDATE reconciliation SET token = NULL WHERE ? OR repo_id = ?",
                (not self._scoped, self.repo_id),
            ).rowcount

    def active_attempts(self):
        """Return execution ownership, including workers recording final outcomes."""
        with self._connection() as db:
            return [
                self._job(row)
                for row in db.execute(
                    """
                    SELECT jobs.*, execution_attempts.token AS attempt_token,
                        execution_attempts.unit_name
                    FROM jobs JOIN execution_attempts ON jobs.id = execution_attempts.job_id
                    WHERE ? OR jobs.repo_id = ?
                    ORDER BY jobs.id
                    """,
                    (not self._scoped, self.repo_id),
                )
            ]

    def get_claim(self, job_id, token):
        """Read an existing claim without creating or changing database state."""
        with self._connection() as db:
            return self._job(
                db.execute(
                    """
                SELECT jobs.* FROM jobs JOIN execution_attempts
                    ON jobs.id = execution_attempts.job_id
                WHERE jobs.id = ? AND jobs.token = ? AND jobs.status = 'running'
                    AND execution_attempts.token = jobs.token
                    AND (? OR jobs.repo_id = ?)
                """,
                    (job_id, token, not self._scoped, self.repo_id),
                ).fetchone()
            )

    def release_attempt(self, job_id, token):
        """Release capacity only after the caller confirms this unit has stopped."""
        with self._connection(write=True) as db:
            job = db.execute(
                """
                SELECT jobs.* FROM jobs JOIN execution_attempts
                    ON jobs.id = execution_attempts.job_id
                WHERE jobs.id = ? AND execution_attempts.token = ?
                    AND (? OR jobs.repo_id = ?)
                """,
                (job_id, token, not self._scoped, self.repo_id),
            ).fetchone()
            if job is None:
                return False
            if job["status"] == "running":
                # Failed launches count too: a broken worker must not be
                # restarted forever, potentially repeating paid requests.
                self._retry(
                    db, job, RuntimeError("review unit exited without an outcome")
                )
            db.execute(
                "DELETE FROM execution_attempts WHERE job_id = ? AND token = ?",
                (job_id, token),
            )
            return True

    def claim(self):
        """Admit runnable repositories fairly under transactional concurrency caps.

        The caps limit reviews. A saved result only needs publishing, so it neither
        waits for capacity nor uses any.
        """
        with self._connection(write=True) as db:
            running = dict(
                db.execute(
                    "SELECT jobs.repo_id, count(*) FROM execution_attempts JOIN jobs "
                    "ON jobs.id = execution_attempts.job_id "
                    "WHERE jobs.review_result IS NULL GROUP BY jobs.repo_id"
                ).fetchall()
            )
            global_full = (
                self.global_limit is not None
                and sum(running.values()) >= self.global_limit
            )
            eligible = (
                [self.repo_id]
                if self._scoped or not self.repository_limits
                else sorted(self.repository_limits)
            )
            last = db.execute("SELECT last_repo FROM scheduler WHERE id = 1").fetchone()
            if last and last[0] in eligible:
                offset = eligible.index(last[0]) + 1
                eligible = eligible[offset:] + eligible[:offset]
            row = None
            for repo_id in eligible:
                limit = self.repository_limits.get(repo_id)
                full = global_full or (
                    limit is not None and running.get(repo_id, 0) >= limit
                )
                row = db.execute(
                    """
                    SELECT * FROM jobs AS candidate
                    WHERE candidate.repo_id = ?
                        AND (NOT ? OR candidate.review_result IS NOT NULL)
                        AND (candidate.status = 'pending'
                            OR (candidate.status = 'retry' AND candidate.next_attempt <= ?))
                        AND NOT EXISTS (
                            SELECT 1 FROM jobs AS running JOIN execution_attempts
                                ON running.id = execution_attempts.job_id
                            WHERE running.repo_id = candidate.repo_id
                                AND running.number = candidate.number
                        )
                    ORDER BY candidate.review_result IS NULL, candidate.id LIMIT 1
                    """,
                    (repo_id, full, time.time()),
                ).fetchone()
                if row is not None:
                    break
            if row is None:
                return None
            token = uuid.uuid4().hex
            db.execute(
                "UPDATE jobs SET status = 'running', token = ? WHERE id = ?",
                (token, row["id"]),
            )
            db.execute(
                "INSERT INTO execution_attempts VALUES (?, ?, ?)",
                (row["id"], token, f"ralph-job@{row['id']}-{token}.service"),
            )
            db.execute(
                "INSERT INTO scheduler VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET last_repo = excluded.last_repo",
                (row["repo_id"],),
            )
            return self._job(
                db.execute("SELECT * FROM jobs WHERE id = ?", (row["id"],)).fetchone()
            )

    def is_current(self, job):
        self._check_job(job)
        with self._connection() as db:
            return bool(
                db.execute(
                    """
                SELECT 1 FROM jobs AS current
                WHERE current.id = ? AND current.token = ?
                    AND current.status = 'running'
                    AND NOT EXISTS (
                        SELECT 1 FROM jobs AS newer
                        WHERE newer.repo_id = current.repo_id
                            AND newer.number = current.number
                            AND newer.generation > current.generation
                            AND newer.status = 'pending'
                    )
            """,
                    (job["id"], job["token"]),
                ).fetchone()
            )

    def pin_merge(self, job, base_sha, merge_sha):
        """Preserve the first resolved target and merge across worker retries."""
        self._check_job(job)
        with self._connection(write=True) as db:
            cursor = db.execute(
                """
                UPDATE jobs SET base_sha = ?, merge_sha = ?
                WHERE id = ? AND token = ? AND status = 'running'
                    AND merge_sha IS NULL
                """,
                (base_sha, merge_sha, job["id"], job["token"]),
            )
            return cursor.rowcount == 1

    def save_result(self, job, result):
        """Commit the attempt reference before attempting to publish it."""
        self._check_job(job)
        payload = json.dumps(evidence.receipt(result))
        review_status, finding_counts = _result_metadata(result)
        with self._connection(write=True) as db:
            cursor = db.execute(
                """
                UPDATE jobs SET review_result = ?, review_status = ?,
                    finding_counts = ?
                WHERE id = ? AND token = ? AND status = 'running'
            """,
                (payload, review_status, finding_counts, job["id"], job["token"]),
            )
            return cursor.rowcount == 1

    def bind_engine(self, job, identity):
        """Bind an unfinished claimed review to the engine that will run it."""
        self._check_job(job)
        encoded = json.dumps(identity, sort_keys=True)
        with self._connection(write=True) as db:
            cursor = db.execute(
                """
                UPDATE jobs SET engine_identity = ?
                WHERE id = ? AND token = ? AND status = 'running'
                    AND review_result IS NULL
            """,
                (encoded, job["id"], job["token"]),
            )
            if cursor.rowcount != 1:
                return False
            job["engine_identity"] = identity
            return True

    def complete(self, job):
        self._check_job(job)
        with self._connection(write=True) as db:
            row = db.execute(
                """
                SELECT review_result FROM jobs
                WHERE id = ? AND token = ? AND status = 'running'
                """,
                (job["id"], job["token"]),
            ).fetchone()
            if row is None:
                return False
            review_result = row["review_result"]
            if review_result is not None:
                try:
                    parsed = json.loads(review_result)
                except (TypeError, ValueError):
                    pass
                else:
                    review_result = json.dumps(compact_review_result(parsed))
            cursor = db.execute(
                """
                UPDATE jobs SET status = 'complete', token = NULL, error = NULL,
                    next_attempt = 0, completed_at = ?, review_result = ?
                WHERE id = ? AND token = ? AND status = 'running'
                """,
                (int(time.time()), review_result, job["id"], job["token"]),
            )
            return cursor.rowcount == 1

    def compact_completed_results(self):
        """Compact stored review_result JSON for all completed jobs."""
        updated = 0
        saved_bytes = 0
        with self._connection() as db:
            ids = [
                row["id"]
                for row in db.execute(
                    "SELECT id FROM jobs WHERE status = 'complete' AND review_result IS NOT NULL ORDER BY id"
                ).fetchall()
            ]
        for job_id in ids:
            with self._connection(write=True) as db:
                row = db.execute(
                    "SELECT review_result FROM jobs WHERE id = ? AND status = 'complete' AND review_result IS NOT NULL",
                    (job_id,),
                ).fetchone()
                if row is None:
                    continue
                raw = row["review_result"]
                try:
                    parsed = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                compacted = json.dumps(compact_review_result(parsed))
                if len(compacted) < len(raw):
                    db.execute(
                        "UPDATE jobs SET review_result = ? WHERE id = ?",
                        (compacted, job_id),
                    )
                    updated += 1
                    saved_bytes += len(raw) - len(compacted)
        return updated, saved_bytes

    def latest_completed_result(self, number):
        """Return the latest generation's result only after publication."""
        with self._connection() as db:
            row = db.execute(
                """
                SELECT id, repo_id, number, head, generation, status, review_result
                FROM jobs WHERE repo_id = ? AND number = ?
                ORDER BY generation DESC LIMIT 1
            """,
                (self.repo_id, number),
            ).fetchone()
            if (
                row is None
                or row["status"] != "complete"
                or row["review_result"] is None
            ):
                return None
        return evidence.resolve_job(
            Path(self.path).parent, row, json.loads(row["review_result"])
        )

    def completed_results_before(self, job):
        """Return older published results, newest first, within this PR."""
        self._check_job(job)
        with self._connection() as db:
            rows = db.execute(
                """
                SELECT id, repo_id, number, head, generation, review_result FROM jobs
                WHERE repo_id = ? AND number = ? AND generation < ?
                    AND status = 'complete' AND review_result IS NOT NULL
                ORDER BY generation DESC
                """,
                (job["repo_id"], job["number"], job["generation"]),
            ).fetchall()
        return [
            evidence.resolve_job(
                Path(self.path).parent, row, json.loads(row["review_result"])
            )
            for row in rows
        ]

    def supersede(self, job):
        return self._finish(job, "superseded")

    def fail(self, job, error):
        return self._finish(job, "failed", error)

    def _finish(self, job, status, error=None):
        self._check_job(job)
        with self._connection(write=True) as db:
            cursor = db.execute(
                """
                UPDATE jobs SET status = ?, token = NULL, error = ?,
                    next_attempt = 0, completed_at = ?
                WHERE id = ? AND token = ? AND status = 'running'
            """,
                (
                    status,
                    str(error) if error is not None else None,
                    int(time.time()),
                    job["id"],
                    job["token"],
                ),
            )
            return cursor.rowcount == 1

    def retry(self, job, error, *, engine_identity=None):
        """Schedule a retry, or record a terminal failure at the attempt cap."""
        self._check_job(job)
        with self._connection(write=True) as db:
            row = db.execute(
                """
                SELECT * FROM jobs WHERE id = ? AND token = ?
                    AND status = 'running'
            """,
                (job["id"], job["token"]),
            ).fetchone()
            if row is None:
                return None
            if engine_identity is not None and row["review_result"] is not None:
                return None
            status = self._retry(db, row, error)
            if status == "retry" and engine_identity is not None:
                db.execute(
                    "UPDATE jobs SET engine_identity = ? WHERE id = ?",
                    (json.dumps(engine_identity, sort_keys=True), job["id"]),
                )
            return status

    def _retry(self, db, job, error):
        """Record failure under the caller's claim/attempt transaction."""
        newer = db.execute(
            """
            SELECT 1 FROM jobs WHERE repo_id = ? AND number = ? AND generation > ?
                AND status = 'pending'
        """,
            (job["repo_id"], job["number"], job["generation"]),
        ).fetchone()
        attempts = job["attempts"] + 1
        publishing = job["review_result"] is not None
        limit = MAX_DELIVERY_ATTEMPTS if publishing else self.max_attempts
        if newer:
            status, next_attempt = "superseded", 0
        elif attempts >= limit:
            status, next_attempt = "failed", 0
        else:
            status = "retry"
            if publishing:
                step = min(attempts, len(DELIVERY_RETRY_SECONDS)) - 1
                delay = max(DELIVERY_RETRY_SECONDS[step], _provider_delay(error))
            else:
                delay = min(
                    self.retry_base_seconds * 2 ** (attempts - 1),
                    self.retry_max_seconds,
                )
            next_attempt = time.time() + delay
        completed_at = int(time.time()) if status != "retry" else None
        db.execute(
            """
            UPDATE jobs SET status = ?, attempts = ?, next_attempt = ?,
                error = ?, token = NULL, completed_at = ? WHERE id = ?
        """,
            (status, attempts, next_attempt, str(error), completed_at, job["id"]),
        )
        progress.emit(
            "job_retry",
            repo_id=job["repo_id"],
            pr=job["number"],
            job=job["id"],
            generation=job["generation"],
            attempt=attempts,
            status=status,
            delay_seconds=delay if status == "retry" else 0,
            error_type=type(error).__name__,
        )
        return status
