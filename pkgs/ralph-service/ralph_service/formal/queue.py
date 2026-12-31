"""Formal verification SQLite queue, scope matching, and systemd reconciliation."""

import json
import logging
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path

from ralph import model_router

from .. import config, db as db_util, evidence, job_units
from .report import _insert_telegram_notice

LOGGER = logging.getLogger(__name__)

DEFAULT_FORMAL_REPO = "https://github.com/sedited/bitcoin-core-formal-methods.git"
DEFAULT_PASS1_MODEL = model_router.resolve_service_target(
    "high", allowed_providers=("gemini",), agy_available=True
).model
DEFAULT_PASS2_MODEL = model_router.resolve_service_target(
    "xhigh", allowed_providers=("claude",)
).model
PASS1_TIMEOUT_SECONDS = 2400
PASS2_TIMEOUT_SECONDS = 900
MAX_PATCH_BYTES = 1024 * 1024
_POLL_SECONDS = 0.25


def _parse_diff_touched(diff_text):
    """Map changed repo paths to (has_code_change, touched_context_and_code)."""
    per_file = {}
    current = None
    for line in (diff_text or "").splitlines():
        if line.startswith("+++ b/"):
            current = line[6:].strip().lstrip("./")
            per_file.setdefault(current, [False, []])
            continue
        if line.startswith(("--- ", "diff --git ")):
            if line.startswith("diff --git "):
                current = None
            continue
        if current is None:
            continue
        if line.startswith("@@"):
            parts = line.split("@@", 2)
            if len(parts) == 3 and parts[2].strip():
                per_file[current][1].append(parts[2].strip())
            continue
        if line.startswith(("+", "-")):
            body = line[1:].strip()
            if not body:
                continue
            if body.startswith(("//", "/*", "*", "*/")):
                continue
            per_file[current][0] = True
            per_file[current][1].append(body)
    return {
        path: (flag, "\n".join(chunks)) for path, (flag, chunks) in per_file.items()
    }


MODEL_TREES = ("components", "lean", "models")


def _model_scopes(formal_repo):
    root = Path(formal_repo)
    for tree in MODEL_TREES:
        for scope in sorted((root / tree).glob("*/scope")):
            if scope.is_file():
                yield str(scope.parent.relative_to(root)), scope


def match_models_for_diff(formal_repo, diff_text):
    """Return sorted TLA+/Lean model names whose scoped symbols/headers are touched by diff_text."""
    touched = _parse_diff_touched(diff_text)
    code_files = {path for path, (has_code, _) in touched.items() if has_code}
    if not code_files:
        return []
    matched = []
    for name, scope_file in _model_scopes(formal_repo):
        hit = False
        for raw_line in scope_file.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            rel = parts[1].lstrip("./")
            symbols = parts[2:]
            candidates = {rel, f"src/{rel}"} if not rel.startswith("src/") else {rel}
            overlap = candidates & code_files
            if not overlap:
                continue
            if rel.endswith((".h", ".hpp")) or not symbols:
                hit = True
                break
            short_names = [
                sym.split("::")[-1] for sym in symbols if sym.split("::")[-1]
            ]
            pattern = re.compile(
                r"\b(?:" + "|".join(re.escape(name) for name in short_names) + r")\b"
            )
            if any(pattern.search(touched[path][1]) for path in overlap):
                hit = True
                break
        if hit:
            matched.append(name)
    return matched


def match_models(formal_repo, changed_paths):
    """Return sorted TLA+/Lean model names whose scope covers any changed path."""
    normalized = {
        path.strip().lstrip("./")
        for path in changed_paths
        if isinstance(path, str) and path.strip()
    }
    if not normalized:
        return []
    matched = []
    for name, scope_file in _model_scopes(formal_repo):
        for raw_line in scope_file.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            rel = parts[1].lstrip("./")
            candidates = {rel, f"src/{rel}"} if not rel.startswith("src/") else {rel}
            if candidates & normalized:
                matched.append(name)
                break
    return matched


class FormalQueue:
    """Durable SQLite queue enforcing at most one running formal job."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS formal_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    repo_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    head_sha TEXT NOT NULL,
                    base_sha TEXT NOT NULL,
                    merge_sha TEXT NOT NULL,
                    source_report_id TEXT NOT NULL,
                    pr_title TEXT NOT NULL,
                    matched_models_json TEXT NOT NULL,
                    source TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    verdict TEXT,
                    report_relpath TEXT,
                    error TEXT,
                    created_at INTEGER NOT NULL,
                    started_at INTEGER,
                    completed_at INTEGER
                );
                CREATE INDEX IF NOT EXISTS formal_jobs_status
                    ON formal_jobs(status, id);
                CREATE INDEX IF NOT EXISTS formal_jobs_pr
                    ON formal_jobs(repo_id, number, head_sha);
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {r[1] for r in db.execute("PRAGMA table_info(formal_jobs)")}
            if "merge_sha" not in columns:
                db.execute("ALTER TABLE formal_jobs ADD COLUMN merge_sha TEXT")
                db.execute("ALTER TABLE formal_jobs ADD COLUMN source_report_id TEXT")
                db.execute(
                    "UPDATE formal_jobs SET status = 'failed', completed_at = ?, "
                    "error = 'No pinned merge. Request a new Ralph review.' "
                    "WHERE status = 'pending'",
                    (int(time.time()),),
                )

    def _connect(self):
        return db_util.connect_rw(self.path, row_factory=None)

    def get_meta(self, key, default=None):
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT value FROM metadata WHERE key = ?", (key,)
            ).fetchone()
            return row[0] if row else default

    def set_meta(self, key, value):
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
                (key, str(value)),
            )

    def enqueue(
        self,
        *,
        repo_id,
        number,
        head_sha,
        base_sha,
        merge_sha,
        source_report_id,
        pr_title,
        matched_models,
        source="auto",
        force=False,
    ):
        now = int(time.time())
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not force:
                existing = db.execute(
                    "SELECT id FROM formal_jobs "
                    "WHERE repo_id = ? AND number = ? AND source_report_id = ? "
                    "AND status IN ('pending', 'running', 'complete')",
                    (repo_id, number, source_report_id),
                ).fetchone()
                if existing is not None:
                    return None
            db.execute(
                "UPDATE formal_jobs SET status = 'superseded', completed_at = ? "
                "WHERE repo_id = ? AND number = ? AND status = 'pending'",
                (now, repo_id, number),
            )
            cursor = db.execute(
                "INSERT INTO formal_jobs "
                "(repo_id, number, head_sha, base_sha, pr_title, matched_models_json, "
                "merge_sha, source_report_id, source, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                (
                    repo_id,
                    int(number),
                    head_sha,
                    base_sha,
                    pr_title or f"Pull request #{number}",
                    json.dumps(list(matched_models)),
                    merge_sha,
                    source_report_id,
                    source,
                    now,
                ),
            )
            return cursor.lastrowid

    def claim_next(self):
        now = int(time.time())
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                "SELECT id FROM formal_jobs WHERE status = 'running' LIMIT 1"
            ).fetchone()
            if active is not None:
                return None
            row = db.execute(
                "SELECT id, repo_id, number, head_sha, base_sha, pr_title, "
                "matched_models_json, source, merge_sha, source_report_id "
                "FROM formal_jobs WHERE status = 'pending' "
                "ORDER BY (source != 'telegram'), id ASC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE formal_jobs SET status = 'running', started_at = ? WHERE id = ?",
                (now, row[0]),
            )
            return {
                "id": row[0],
                "repo_id": row[1],
                "number": row[2],
                "head_sha": row[3],
                "base_sha": row[4],
                "pr_title": row[5],
                "matched_models": json.loads(row[6]),
                "source": row[7],
                "merge_sha": row[8],
                "source_report_id": row[9],
            }

    def complete(self, job_id, *, verdict, report_relpath, matched_models=None):
        now = int(time.time())
        with closing(self._connect()) as db, db:
            if matched_models:
                db.execute(
                    "UPDATE formal_jobs SET status = 'complete', verdict = ?, "
                    "report_relpath = ?, matched_models_json = ?, error = NULL, "
                    "completed_at = ? WHERE id = ?",
                    (
                        verdict,
                        report_relpath,
                        json.dumps(list(matched_models)),
                        now,
                        job_id,
                    ),
                )
            else:
                db.execute(
                    "UPDATE formal_jobs SET status = 'complete', verdict = ?, "
                    "report_relpath = ?, error = NULL, completed_at = ? WHERE id = ?",
                    (verdict, report_relpath, now, job_id),
                )

    def fail(self, job_id, error):
        now = int(time.time())
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE formal_jobs SET status = 'failed', error = ?, completed_at = ? "
                "WHERE id = ?",
                (str(error)[:1000], now, job_id),
            )

    def fail_if_running(self, job_id, error):
        now = int(time.time())
        with closing(self._connect()) as db, db:
            return (
                db.execute(
                    "UPDATE formal_jobs SET status = 'failed', error = ?, completed_at = ? "
                    "WHERE id = ? AND status = 'running'",
                    (str(error)[:1000], now, job_id),
                ).rowcount
                > 0
            )

    def running_job_ids(self):
        with closing(self._connect()) as db:
            return [
                row[0]
                for row in db.execute(
                    "SELECT id FROM formal_jobs WHERE status = 'running' ORDER BY id ASC"
                ).fetchall()
            ]

    def recover_interrupted(self):
        now = int(time.time())
        with closing(self._connect()) as db, db:
            return db.execute(
                "UPDATE formal_jobs SET status = 'failed', "
                "error = 'Interrupted by service restart', completed_at = ? "
                "WHERE status = 'running'",
                (now,),
            ).rowcount

    def get(self, job_id):
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT id, repo_id, number, head_sha, pr_title, matched_models_json, "
                "status, verdict, report_relpath, error, completed_at, "
                "base_sha, merge_sha, source_report_id FROM formal_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row[0],
            "repo_id": row[1],
            "number": row[2],
            "head_sha": row[3],
            "pr_title": row[4],
            "matched_models": json.loads(row[5]),
            "status": row[6],
            "verdict": row[7],
            "report_relpath": row[8],
            "error": row[9],
            "completed_at": row[10],
            "base_sha": row[11],
            "merge_sha": row[12],
            "source_report_id": row[13],
        }

    def superseded(self, repo_id, number):
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT id FROM formal_jobs WHERE id IN ("
                "SELECT MAX(id) FROM formal_jobs WHERE repo_id = ? AND number = ? "
                "AND source_report_id IS NOT NULL GROUP BY source_report_id"
                ") AND status = 'superseded' ORDER BY id",
                (repo_id, int(number)),
            ).fetchall()
        return [self.get(row[0]) for row in rows]

    def recent_completed(self, limit=100):
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT id, repo_id, number, head_sha, pr_title, matched_models_json, "
                "status, verdict, report_relpath, error, completed_at "
                "FROM formal_jobs WHERE status IN ('complete', 'failed') "
                "ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "id": r[0],
                "repo_id": r[1],
                "number": r[2],
                "head_sha": r[3],
                "pr_title": r[4],
                "matched_models": json.loads(r[5]),
                "status": r[6],
                "verdict": r[7],
                "report_relpath": r[8],
                "error": r[9],
                "completed_at": r[10],
            }
            for r in rows
        ]

    def has_running(self):
        with closing(self._connect()) as db:
            return (
                db.execute(
                    "SELECT 1 FROM formal_jobs WHERE status = 'running' LIMIT 1"
                ).fetchone()
                is not None
            )


def _formal_attempt_dirs(formal_dir):
    attempts_dir = Path(formal_dir) / "attempts"
    if not attempts_dir.is_dir():
        return []
    return [
        entry
        for entry in sorted(attempts_dir.iterdir())
        if entry.is_dir() and job_units.INSTANCE.fullmatch(entry.name)
    ]


def reconcile_running_jobs(formal_dir, queue, *, use_systemd=True):
    """Recover dead running formal jobs while preserving live systemd units.

    Returns (recovered_ids, live_ids). If systemd cannot be queried, pauses
    recovery rather than treating live jobs as interrupted.
    """
    running_ids = queue.running_job_ids()
    if not running_ids:
        return [], []
    if not use_systemd:
        recovered = []
        for job_id in running_ids:
            if queue.fail_if_running(job_id, "Interrupted by service restart"):
                recovered.append(job_id)
        return recovered, []

    attempts_by_job = {}
    for entry in _formal_attempt_dirs(formal_dir):
        job_id = int(entry.name.split("-", 1)[0])
        attempts_by_job.setdefault(job_id, []).append(entry.name)

    unit_states = {}
    for job_id in running_ids:
        for instance in attempts_by_job.get(job_id, ()):
            unit = f"ralph-formal-job@{instance}.service"
            try:
                unit_states[instance] = job_units.unit_state(unit)
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                LOGGER.warning(
                    "Cannot query %s; pausing formal recovery: %s", unit, exc
                )
                return [], list(running_ids)

    recovered = []
    live = []
    for job_id in running_ids:
        instances = attempts_by_job.get(job_id, ())
        if any(unit_states.get(instance) == "live" for instance in instances):
            live.append(job_id)
            continue
        if queue.fail_if_running(job_id, "Interrupted by service restart"):
            recovered.append(job_id)
    return recovered, live


def cleanup_finished_attempts(formal_dir, queue, *, use_systemd=True):
    """Remove formal/attempts/<instance> directories for non-running jobs."""
    running_ids = set(queue.running_job_ids())
    removed = 0
    for entry in _formal_attempt_dirs(formal_dir):
        job_id = int(entry.name.split("-", 1)[0])
        if job_id in running_ids:
            continue
        if use_systemd:
            unit = f"ralph-formal-job@{entry.name}.service"
            try:
                if job_units.unit_state(unit) == "live":
                    continue
            except (RuntimeError, OSError, subprocess.SubprocessError):
                continue
        shutil.rmtree(entry, ignore_errors=True)
        removed += 1
    return removed


def cleanup_orphaned_runs(formal_dir, queue):
    """Remove leftover formal-<id>-* workdirs when no formal job is running."""
    if queue.has_running():
        return 0
    runs_dir = Path(formal_dir) / "runs"
    if not runs_dir.is_dir():
        return 0
    removed = 0
    for entry in runs_dir.iterdir():
        if entry.is_dir() and re.fullmatch(r"formal-[0-9]+-.+", entry.name):
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    return removed


def _review_result(state_dir, job):
    try:
        return evidence.resolve_job(state_dir, job, json.loads(job["review_result"]))
    except (json.JSONDecodeError, evidence.EvidenceError):
        LOGGER.warning("Cannot read evidence for review %s", job["id"])
        return None


def _review_snapshot(parsed):
    run = parsed.get("run") or {}
    if not (
        parsed.get("base_sha") and parsed.get("merge_sha") and run.get("report_id")
    ):
        return None
    return {
        "base_sha": parsed["base_sha"],
        "merge_sha": parsed["merge_sha"],
        "source_report_id": run["report_id"],
    }


def _poll_manual_requests(state_dir, queue, repositories, formal_repo_dir):
    tg_path = Path(state_dir) / "telegram.sqlite3"
    jobs_path = Path(state_dir) / "jobs.sqlite3"
    if not tg_path.exists() or not jobs_path.exists():
        return []
    enqueued = []
    with closing(db_util.connect_rw(tg_path, row_factory=None)) as tg, tg:
        has_table = tg.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='formal_requests'"
        ).fetchone()
        if not has_table:
            return []
        rows = tg.execute(
            "SELECT id, repo_id, number FROM formal_requests "
            "WHERE processed = 0 ORDER BY id ASC"
        ).fetchall()
        for req_id, repo_id, number in rows:
            with db_util.readonly(jobs_path) as jobs:
                job = jobs.execute(
                    "SELECT id, repo_id, number, generation, head, review_result FROM jobs "
                    "WHERE repo_id = ? AND number = ? AND status = 'complete' "
                    "AND review_result IS NOT NULL "
                    "ORDER BY id DESC LIMIT 1",
                    (repo_id, number),
                ).fetchone()
            if job is None:
                tg.execute(
                    "UPDATE formal_requests SET processed = 1 WHERE id = ?", (req_id,)
                )
                _insert_telegram_notice(
                    tg,
                    f"formal-req-missing:{req_id}",
                    f"⚠️ Cannot run formal verification for {repo_id}#{number}: no completed Ralph review found yet.",
                )
                continue
            parsed = _review_result(state_dir, job)
            if parsed is None:
                continue
            snapshot = _review_snapshot(parsed)
            if snapshot is None:
                _insert_telegram_notice(
                    tg,
                    f"formal-req-missing:{req_id}",
                    f"⚠️ {repo_id}#{number} has no pinned merge. Request a new Ralph review first.",
                )
                tg.execute(
                    "UPDATE formal_requests SET processed = 1 WHERE id = ?", (req_id,)
                )
                continue
            pr_title = parsed["run"].get("pr_title") or f"Pull request #{number}"
            created = queue.enqueue(
                repo_id=job["repo_id"],
                number=number,
                head_sha=job["head"],
                **snapshot,
                pr_title=pr_title,
                matched_models=[],
                source="telegram",
                force=True,
            )
            tg.execute(
                "UPDATE formal_requests SET processed = 1 WHERE id = ?", (req_id,)
            )
            if created is not None:
                enqueued.append(queue.get(created))
    return [job for job in enqueued if job is not None]


def _poll_completed_reviews(state_dir, queue, target_repo_id, mirror_dir):
    jobs_path = Path(state_dir) / "jobs.sqlite3"
    if not jobs_path.exists():
        return []
    last_id_raw = queue.get_meta("last_observed_job_id")
    with db_util.readonly(jobs_path) as jobs:
        if last_id_raw is None:
            max_id = jobs.execute("SELECT COALESCE(MAX(id), 0) FROM jobs").fetchone()[0]
            queue.set_meta("last_observed_job_id", max_id)
            return []
        last_id = int(last_id_raw)
        rows = jobs.execute(
            "SELECT id, repo_id, number, generation, head, review_result FROM jobs "
            "WHERE id > ? AND repo_id = ? AND status = 'complete' "
            "AND review_result IS NOT NULL ORDER BY id ASC",
            (last_id, target_repo_id),
        ).fetchall()
    if not rows:
        return []
    checkout = config.repository_state_dir(state_dir, target_repo_id) / "checkout"
    enqueued = []
    with tempfile.TemporaryDirectory(prefix="ralph-formal-scope-") as tmp:
        fm_tmp = Path(tmp) / "fm"
        subprocess.run(
            ["git", "clone", "--quiet", "--depth", "1", str(mirror_dir), str(fm_tmp)],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        for job in rows:
            parsed = _review_result(state_dir, job)
            if parsed is None:
                continue
            run = parsed.get("run") or {}
            if run.get("skipped") or run.get("status") == "failed":
                continue
            data = (parsed.get("output") or {}).get("data") or {}
            routing = data.get("routing") or {}
            routing_mode = routing.get("mode")
            routing_tier = (routing.get("selected") or {}).get("tier")
            if (
                routing_mode == "draft"
                or routing_tier == "routine"
                or data.get("backport_assessment") is not None
            ):
                continue
            snapshot = _review_snapshot(parsed)
            if snapshot is None:
                LOGGER.warning("Skipping review %s without a pinned merge", job["id"])
                continue
            diff_u0 = subprocess.run(
                [
                    "git",
                    "-C",
                    str(checkout),
                    "diff",
                    "-U0",
                    f"{snapshot['base_sha']}..{snapshot['merge_sha']}",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if diff_u0.returncode:
                LOGGER.error(
                    "Cannot inspect pinned merge for %s: %s",
                    snapshot["source_report_id"],
                    diff_u0.stderr.strip(),
                )
                continue
            matched = match_models_for_diff(fm_tmp, diff_u0.stdout)
            if not matched:
                continue
            number = job["number"]
            pr_title = run.get("pr_title") or f"Pull request #{number}"
            created = queue.enqueue(
                repo_id=job["repo_id"],
                number=number,
                head_sha=job["head"],
                **snapshot,
                pr_title=pr_title,
                matched_models=matched,
                source="auto",
            )
            if created is not None:
                enqueued.append(queue.get(created))
    queue.set_meta("last_observed_job_id", rows[-1]["id"])
    return [job for job in enqueued if job is not None]
