"""Async TLA+ formal verification pipeline using bitcoin-core-formal-methods."""

import base64
import fcntl
import hashlib
import html
import json
import logging
import os
import re
import select
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from ralph import agy, model, protocol, repository, usage

from . import config, forgejo, job_units

LOGGER = logging.getLogger(__name__)

DEFAULT_FORMAL_REPO = "https://github.com/sedited/bitcoin-core-formal-methods.git"
DEFAULT_PASS1_MODEL = "gemini-4-neon-high"
DEFAULT_PASS2_MODEL = "claude-opus-5-5"
PASS1_TIMEOUT_SECONDS = 2400
PASS2_TIMEOUT_SECONDS = 900
MAX_PATCH_BYTES = 1024 * 1024
_POLL_SECONDS = 0.25
FORMAL_SECTION_START = "<!-- ralph-formal:start -->"
FORMAL_SECTION_END = "<!-- ralph-formal:end -->"

_FORMAL_AGY_SETTINGS = {
    "agentMode": "",
    "allowNonWorkspaceAccess": False,
    "toolPermission": "request-review",
    "permissions": {
        "allow": [
            "write_file(*)",
            "command(*)",
        ],
        "deny": [
            "mcp(*)",
        ],
    },
}

PASS1_CANDIDATE_SCHEMA = protocol.object_schema(
    {
        "id": protocol.STRING,
        "title": protocol.STRING,
        "severity": {"type": "string", "enum": ["must_fix", "should_fix", "minor"]},
        "provenance": {"type": "string", "enum": ["MODEL-FOUND", "CODE-READING"]},
        "path": protocol.STRING,
        "line": {"type": "integer"},
        "model": protocol.STRING,
        "trigger": protocol.STRING,
        "impact": protocol.STRING,
        "fix": protocol.STRING,
    }
)

PASS1_VERIFICATION_SCHEMA = protocol.object_schema(
    {
        "model": protocol.STRING,
        "check_all": protocol.STRING,
        "link": protocol.STRING,
        "bfs_link": protocol.STRING,
        "fuzz_tlac": protocol.STRING,
        "dos": protocol.STRING,
        "notes": protocol.STRING,
    }
)

PASS1_SCHEMA = protocol.object_schema(
    {
        "models_updated": protocol.STRINGS,
        "verification_summary": {
            "type": "array",
            "items": PASS1_VERIFICATION_SCHEMA,
        },
        "candidates": {
            "type": "array",
            "items": PASS1_CANDIDATE_SCHEMA,
        },
        "notes": protocol.STRING,
    }
)

PASS2_DECISION_SCHEMA = protocol.object_schema(
    {
        "candidate_id": protocol.STRING,
        "disposition": {"type": "string", "enum": ["must_fix", "should_fix", "drop"]},
        "provenance": {"type": "string", "enum": ["MODEL-FOUND", "CODE-READING"]},
        "reason": protocol.STRING,
        "path": protocol.STRING,
        "line": {"type": "integer"},
        "trigger": protocol.STRING,
        "impact": protocol.STRING,
        "fix": protocol.STRING,
    }
)

PASS2_SCHEMA = protocol.object_schema(
    {
        "decisions": {
            "type": "array",
            "items": PASS2_DECISION_SCHEMA,
        },
        "summary": protocol.STRING,
    }
)


def _readonly(path):
    return sqlite3.connect(f"file:{quote(str(path), safe='/:')}?mode=ro", uri=True)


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


def match_models_for_diff(formal_repo, diff_text):
    """Return sorted TLA+/Lean model names whose scoped symbols/headers are touched by diff_text."""
    models_dir = Path(formal_repo) / "models"
    if not models_dir.is_dir():
        return []
    touched = _parse_diff_touched(diff_text)
    code_files = {path for path, (has_code, _) in touched.items() if has_code}
    if not code_files:
        return []
    matched = []
    for model_dir in sorted(models_dir.iterdir()):
        if not model_dir.is_dir():
            continue
        scope_file = model_dir / "scope"
        has_model = (model_dir / "specs").is_dir() or (model_dir / "lean").is_dir()
        if not scope_file.is_file() or not has_model:
            continue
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
            matched.append(model_dir.name)
    return matched


def match_models(formal_repo, changed_paths):
    """Return sorted TLA+/Lean model names whose scope covers any changed path."""
    models_dir = Path(formal_repo) / "models"
    if not models_dir.is_dir():
        return []
    normalized = {
        path.strip().lstrip("./")
        for path in changed_paths
        if isinstance(path, str) and path.strip()
    }
    if not normalized:
        return []
    matched = []
    for model_dir in sorted(models_dir.iterdir()):
        if not model_dir.is_dir():
            continue
        scope_file = model_dir / "scope"
        has_model = (model_dir / "specs").is_dir() or (model_dir / "lean").is_dir()
        if not scope_file.is_file() or not has_model:
            continue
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
                matched.append(model_dir.name)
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

    def _connect(self):
        return sqlite3.connect(self.path, timeout=30)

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
                    "WHERE repo_id = ? AND number = ? AND head_sha = ? "
                    "AND status IN ('pending', 'running', 'complete')",
                    (repo_id, number, head_sha),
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
                "source, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                (
                    repo_id,
                    int(number),
                    head_sha,
                    base_sha,
                    pr_title or f"Pull request #{number}",
                    json.dumps(list(matched_models)),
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
                "matched_models_json, source "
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
                "status, verdict, report_relpath, error, completed_at "
                "FROM formal_jobs WHERE id = ?",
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
        }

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


def _git_auth_env(token_file=None):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if not token_file:
        return env
    token = Path(token_file).read_text(encoding="utf-8").strip()
    if not token:
        return env
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    env.update(
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {encoded}",
        }
    )
    return env


def _git(repo, *args, timeout=300, check=True, env=None):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def sync_formal_repo(mirror_dir, repo_url, *, token_file=None):
    """Clone or fast-forward the local mirror of bitcoin-core-formal-methods."""
    mirror_dir = Path(mirror_dir)
    env = _git_auth_env(token_file)
    if not (mirror_dir / "HEAD").exists():
        mirror_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "--mirror", repo_url, str(mirror_dir)],
            check=True,
            capture_output=True,
            text=True,
            timeout=300,
            env=env,
        )
    else:
        try:
            _git(mirror_dir, "fetch", "--prune", "origin", timeout=180, env=env)
        except (subprocess.SubprocessError, OSError) as exc:
            LOGGER.warning("Could not refresh formal-methods mirror: %s", exc)
    rev = _git(mirror_dir, "rev-parse", "HEAD").stdout.strip()
    return rev


def prepare_lean_package_caches(
    formal_dir,
    fm_worktree,
    *,
    formal_shell=None,
    env=None,
    fetch_models=None,
):
    """Symlink persistent .lake/packages caches for Lean models with external deps."""
    models_dir = Path(fm_worktree) / "models"
    if not models_dir.is_dir():
        return {}
    cache_root = Path(formal_dir) / "lean-cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    prepared = {}
    for model_dir in sorted(models_dir.iterdir()):
        if not model_dir.is_dir():
            continue
        lean_dir = model_dir / "lean"
        manifest_path = lean_dir / "lake-manifest.json"
        if not manifest_path.is_file():
            continue
        try:
            manifest_bytes = manifest_path.read_bytes()
            manifest_data = json.loads(manifest_bytes.decode("utf-8"))
        except (OSError, ValueError):
            continue
        packages = manifest_data.get("packages") or []
        if not packages:
            continue
        toolchain_path = lean_dir / "lean-toolchain"
        toolchain_bytes = (
            toolchain_path.read_bytes() if toolchain_path.is_file() else b""
        )
        digest = hashlib.sha256(manifest_bytes + b"\n" + toolchain_bytes).hexdigest()[
            :16
        ]
        model_name = model_dir.name
        cache_dir = cache_root / f"{model_name}-{digest}"
        packages_dir = cache_dir / "packages"
        ready_marker = cache_dir / ".ready"
        lock_path = cache_root / f"{model_name}-{digest}.lock"
        allow_fetch = fetch_models is None or model_name in fetch_models
        if not ready_marker.exists() and not allow_fetch:
            continue
        with lock_path.open("a", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            lake_dir = lean_dir / ".lake"
            lake_dir.mkdir(parents=True, exist_ok=True)
            link_path = lake_dir / "packages"
            if link_path.is_symlink() or link_path.exists():
                if link_path.is_symlink():
                    link_path.unlink()
                else:
                    shutil.rmtree(link_path)
            if not ready_marker.exists():
                if packages_dir.exists():
                    shutil.rmtree(packages_dir)
                packages_dir.mkdir(parents=True, exist_ok=True)
                link_path.symlink_to(packages_dir)
                LOGGER.info(
                    "Populating Lean package cache for %s (%s) via lake exe cache get",
                    model_name,
                    digest,
                )
                res = _run_shell_cmd(
                    formal_shell,
                    ["lake", "exe", "cache", "get"],
                    cwd=lean_dir,
                    env=env or os.environ,
                    timeout=900,
                )
                if res.returncode == 0:
                    ready_marker.write_text(f"{int(time.time())}\n", encoding="utf-8")
                    for sibling in cache_root.iterdir():
                        if (
                            sibling.is_dir()
                            and sibling.name.startswith(f"{model_name}-")
                            and sibling != cache_dir
                        ):
                            shutil.rmtree(sibling, ignore_errors=True)
                    prepared[model_name] = str(packages_dir)
                else:
                    LOGGER.warning(
                        "lake exe cache get failed for %s: %s",
                        model_name,
                        _last_error_line(res.stderr, res.stdout),
                    )
            else:
                link_path.symlink_to(packages_dir)
                prepared[model_name] = str(packages_dir)
    return prepared


def prepare_bitcoin_slot(slot_dir, source_repo, head_sha, base_sha):
    """Update the persistent Bitcoin Core build slot while preserving build dirs."""
    slot_dir = Path(slot_dir)
    if not (slot_dir / ".git").exists():
        slot_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "--no-checkout", str(source_repo), str(slot_dir)],
            check=True,
            capture_output=True,
            text=True,
            timeout=600,
        )
    _git(
        slot_dir,
        "fetch",
        "--no-tags",
        str(source_repo),
        head_sha,
        base_sha,
        timeout=300,
    )
    _git(slot_dir, "checkout", "--force", "--detach", head_sha, timeout=180)
    _git(
        slot_dir,
        "clean",
        "-fdx",
        "-e",
        "build-links",
        "-e",
        "build-ipc",
        timeout=180,
    )


def build_pass1_prompt(
    number,
    pr_title,
    base_sha,
    head_sha,
    matched_models,
    diff_text,
    *,
    timeout_seconds=PASS1_TIMEOUT_SECONDS,
):
    models_note = (
        ", ".join(matched_models)
        if matched_models
        else "(none matched automatically; inspect models/*/scope to select relevant models)"
    )
    timeout_minutes = max(1, int(timeout_seconds) // 60)
    return f"""You are formally verifying Bitcoin Core PR #{number} ({pr_title}) using the
bitcoin-core-formal-methods repository (your current working directory) against
the checked-out PR branch in $BITCOIN_CORE (`{base_sha[:12]}..{head_sha[:12]}`).

## Environment & Scope
- `BITCOIN_CORE`, `BITCOIN_BUILD`, `SCHED_BUILD`, `NIX_ENFORCE_PURITY=0`, and a
  non-`/tmp` `TMPDIR` are already set, `/bin/bash` is available, and the Nix
  toolchain (`clang`, `cmake`, `ninja`, `ccache`, `jdk21_headless`, `just`,
  `which`, `TLA2TOOLS`, `lean`, `lake`, `leanc`) is on PATH. Do NOT run `nix develop`.
- Both TLA+ (`tlac`, `link`) and Lean 4 (`just lean <model>`, `link`,
  `just fuzz-<model> 60`) are enabled.
- Resource caps are active (`TLAC_THREADS=4`, `TLAC_BFS_JOBS=4`,
  `TLAC_DISK_MEM=4`, `TLAC_BFS_MAX_STATES=50000`, `CMAKE_BUILD_PARALLEL_LEVEL=6`).
  Respect them and do not raise `TLAC_BFS_MAX_STATES`.
- Scope-matched models from changed files: {models_note}.

## Time Budget & Targeted Verification (IMPORTANT)
- Aim to finish Pass 1 and emit your final JSON response within **10-15
  minutes** (hard timeout is {timeout_minutes} minutes; never let the timeout
  cut off your report).
- Do **NOT** exhaustively run every scope-matched model or every heavy round.
  Narrow the list down to the **1-2 models** whose invariants and modeled
  functions are directly affected by the PR diff.
- Prefer **targeted** `tlac`, `lean`, and `link` runs over `just check-all`:
  - For TLA+ models, inspect `models/<name>/cfgs.py` and `models/<name>/link/configs`
    and run only the configs/rounds that exercise the PR's changed code paths first.
  - Skip heavy unrelated rounds (e.g., large multi-node crash/variation rounds
    unrelated to the changed mechanism) unless a targeted failure points there.
  - For Lean 4 models (`models/<name>/lean/`), update the Lean spec/proofs, run
    `just lean <model>`, and run the Lean differential link (`FRESH=1 just link <model>`)
    or a capped `timeout 120 just fuzz-<model> 60` when applicable.
  - Only run `bfs-link` or `fuzz-tlac` if a directly affected model has them,
    and ALWAYS cap each invocation with `timeout 120` (keeping
    `TLAC_BFS_MAX_STATES=50000`).
  - Only run `just dos-manifest` / `just dos-calc` / `just dos-bounds` when the
    PR modifies P2P/mempool/DoS bounds or resource limits.
- Once you have updated the directly affected model(s), run the targeted checks,
  and confirmed/reproduced any candidate bugs (keep repro iteration brief), stop
  exploring and emit your structured JSON output.

## Workflow
1. Inspect the PR diff below and read `models/<name>/scope` to pick the 1-2
   models directly affected by the PR's changed functions and invariants.
2. `just core` has already been built in `$BITCOIN_BUILD` (only re-run `just core`
   if you edit Core, or run `just core-ipc` only if IPC/mining is touched).
3. Update the directly affected TLA+ spec(s) (`specs/*.tla`, `cfgs.py`, `.cfg`),
   Lean 4 spec(s) (`lean/*.lean`), and C++ `link/` harnesses in this worktree to
   faithfully reflect the PR's new behavior. Do NOT weaken existing invariants
   or proofs (`sorry`) to hide a violation.
4. Run `just spec-lint --strict <model>` on every modified TLA+ model and
   `just lean <model>` on every modified Lean 4 model.
5. Run targeted `just tlac` and `FRESH=1 just link` configs covering the
   changed behavior (plus `timeout 120` bounded `bfs-link`/`fuzz-tlac`/`fuzz-<model>`
   or `dos-*` only when directly relevant to the PR).
6. Report every real candidate bug with exact C++ `path` and 1-based `line`,
   provenance (`MODEL-FOUND` vs `CODE-READING`), concrete counterexample/trigger,
   impact, and minimal fix. A separate hostile audit pass will challenge every
   candidate against the C++ code, so only report grounded leads.

## PR diff ({base_sha[:12]}..{head_sha[:12]})
{diff_text}
"""


def build_pass2_prompt(number, pr_title, pass1_result, model_patch):
    payload = json.dumps(pass1_result, indent=2, ensure_ascii=False)
    patch_excerpt = model_patch[:40_000]
    if len(model_patch) > 40_000:
        patch_excerpt += "\n... [model.patch truncated] ..."
    return f"""You are a hostile Bitcoin Core maintainer performing a mandatory adversarial
reachability audit of formal-verification candidates for PR #{number} ({pr_title}).

Assume every candidate bug is a false positive until you prove otherwise from
the pinned Bitcoin Core C++ source using your code-inspection tools (`read_file`,
`read_base_file`, `read_diff`, `search_code`, `find_paths`).

For EVERY candidate ID in the input JSON, verify ALL four criteria:
1. Exact C++ reachability: trace actual callers and preconditions on the PR head.
   Drop anything caused by model over-abstraction, missing guards, or impossible
   call sequences.
2. Concrete trigger: confirm a real step-by-step trigger or counterexample
   mapped to C++ file:line on the PR branch.
3. Design-tradeoff & baseline check: compare against base (`read_base_file`).
   Drop intentional tradeoffs, unreachable defensive nits, test-only style issues,
   and pre-existing unrelated behavior unless the PR worsens or relies on it.
4. Provenance & disposition: assign `must_fix`, `should_fix`, or `drop`, and
   tag provenance as `MODEL-FOUND` or `CODE-READING`.

Account for every candidate ID exactly once.

## Pass 1 formal verification candidates
{payload}

## Model patch (for context)
{patch_excerpt}
"""


def _capture_model_patch(fm_worktree):
    _git(fm_worktree, "add", "-N", "models", check=False)
    diff = _git(fm_worktree, "diff", timeout=120, check=False).stdout
    encoded = diff.encode("utf-8", errors="replace")
    if len(encoded) > MAX_PATCH_BYTES:
        return encoded[:MAX_PATCH_BYTES].decode("utf-8", errors="replace") + (
            "\n... [patch truncated at 1 MiB] ...\n"
        )
    return diff


def run_pass1_agy(
    *,
    agy_executable,
    formal_shell,
    fm_worktree,
    bitcoin_slot,
    ccache_dir,
    tlac_disk_dir,
    prompt,
    model_name=DEFAULT_PASS1_MODEL,
    timeout=PASS1_TIMEOUT_SECONDS,
    request_usage=None,
):
    """Run Pass 1 formal verification agent via agy inside ralph-formal-shell."""
    started = time.monotonic()
    usage_token = (
        request_usage.start("formal_pass1", {"model": model_name})
        if request_usage is not None
        else None
    )
    stdin_payload = (
        json.dumps(
            {"event": "user", "message": {"content": prompt}},
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")

    with tempfile.TemporaryDirectory(prefix="ralph-formal-cfg-") as cfg_dir:
        cfg_root = Path(cfg_dir)
        settings_path = cfg_root / "settings.json"
        settings_path.write_text(
            json.dumps(_FORMAL_AGY_SETTINGS, sort_keys=True), encoding="utf-8"
        )
        schema_path = cfg_root / "schema.json"
        schema_path.write_text(
            json.dumps(PASS1_SCHEMA, sort_keys=True), encoding="utf-8"
        )

        cmd = [
            *([str(formal_shell)] if formal_shell else []),
            str(agy_executable),
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            model_name,
            "--effort",
            "high",
            "--disable-slash-commands",
            "--settings",
            str(settings_path),
            "--add-dir",
            str(bitcoin_slot),
            "--json-schema",
            str(schema_path),
            "--print-timeout",
            f"{int(timeout)}s",
        ]

        work_tmp_dir = Path(tlac_disk_dir).parent / "tmp"
        work_tmp_dir.mkdir(parents=True, exist_ok=True)
        env = {
            **os.environ,
            "BITCOIN_CORE": str(bitcoin_slot),
            "BITCOIN_BUILD": str(Path(bitcoin_slot) / "build-links"),
            "SCHED_BUILD": str(Path(bitcoin_slot) / "build-ipc"),
            "CCACHE_DIR": str(ccache_dir),
            "CCACHE_MAXSIZE": "25G",
            "NIX_ENFORCE_PURITY": "0",
            "TMPDIR": str(work_tmp_dir),
            "TLAC_THREADS": "4",
            "TLAC_BFS_JOBS": "4",
            "TLAC_BFS_MAX_STATES": "50000",
            "TLAC_BFS_MAX_MISMATCHES": "1",
            "TLAC_DISK_MEM": "4",
            "TLAC_DISK": str(tlac_disk_dir),
            "CMAKE_BUILD_PARALLEL_LEVEL": "6",
        }

        process = subprocess.Popen(
            cmd,
            cwd=str(fm_worktree),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )

        def _write():
            try:
                process.stdin.write(stdin_payload)
            except BrokenPipeError:
                pass
            finally:
                try:
                    process.stdin.close()
                except OSError:
                    pass

        writer = threading.Thread(target=_write, daemon=True)
        writer.start()
        stdout_chunks = []
        stderr_chunks = []
        open_streams = [process.stdout, process.stderr]
        deadline = started + timeout
        try:
            while open_streams:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    agy._kill_group(process)
                    raise RuntimeError(f"Formal Pass 1 timed out after {int(timeout)}s")
                ready, _, _ = select.select(
                    open_streams, [], [], min(_POLL_SECONDS, remaining)
                )
                for stream in ready:
                    chunk = os.read(stream.fileno(), 65536)
                    if not chunk:
                        open_streams.remove(stream)
                        stream.close()
                    elif stream is process.stdout:
                        stdout_chunks.append(chunk)
                    else:
                        stderr_chunks.append(chunk)
            exit_code = process.wait(timeout=max(1.0, deadline - time.monotonic()))
        except BaseException:
            if process.poll() is None:
                agy._kill_group(process)
            if request_usage is not None and usage_token is not None:
                request_usage.fail(usage_token, usage_unknown=True)
            raise
        finally:
            writer.join(timeout=2)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None and not stream.closed:
                    stream.close()

    elapsed = round(time.monotonic() - started, 2)
    stdout_text = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    conversation_id, result_event, tools, stream_error = agy._parse_stream_lines(
        stdout_text.splitlines()
    )
    if exit_code != 0:
        if request_usage is not None and usage_token is not None:
            request_usage.fail(usage_token, usage_unknown=True)
        detail = stream_error or agy._truncate(stderr_text) or f"exit {exit_code}"
        raise RuntimeError(f"Formal Pass 1 agy exited {exit_code}: {detail}")
    if result_event is None or result_event.get("status") not in (None, "SUCCESS"):
        if request_usage is not None and usage_token is not None:
            request_usage.fail(usage_token, usage_unknown=True)
        detail = agy._truncate(
            (result_event or {}).get("error") or stream_error or stderr_text or "failed"
        )
        raise RuntimeError(f"Formal Pass 1 agy failed: {detail}")

    try:
        answer = agy._extract_answer(result_event, stderr_text=stderr_text)
        parsed = json.loads(answer)
    except Exception:
        if request_usage is not None and usage_token is not None:
            request_usage.fail(usage_token, usage_unknown=True)
        raise

    token_usage = agy._usage_from_result(result_event)
    if request_usage is not None and usage_token is not None:
        request_usage.complete(
            usage_token,
            {
                "id": conversation_id,
                "model": model_name,
                "usage": token_usage,
            },
        )
    return {
        "output": parsed,
        "conversation_id": conversation_id,
        "elapsed_seconds": elapsed,
        "tool_calls": len(tools),
        "usage": token_usage,
    }


def run_pass2_audit(
    *,
    api_key,
    api_base,
    bitcoin_slot,
    base_sha,
    head_sha,
    number,
    pr_title,
    pass1_output,
    model_patch,
    model_name=DEFAULT_PASS2_MODEL,
    timeout=PASS2_TIMEOUT_SECONDS,
    request_usage=None,
):
    """Run mandatory hostile adversarial reachability audit via Opus 5.5."""
    candidates = pass1_output.get("candidates") or []
    if not candidates:
        return {
            "output": {
                "decisions": [],
                "summary": "No candidate findings reported by Pass 1; verified CLEAN.",
            },
            "skipped": True,
            "elapsed_seconds": 0.0,
            "turns": [],
            "tools": [],
        }

    started = time.monotonic()
    snapshot = repository.snapshot_repository(bitcoin_slot, base_sha, head_sha)
    prompt = build_pass2_prompt(number, pr_title, pass1_output, model_patch)
    debug = {}
    answer = model.openai_review(
        api_key,
        f"Audit formal verification candidates for PR #{number} ({pr_title}).",
        snapshot,
        debug,
        prompt=prompt,
        model=model_name,
        tools=model.TOOL_SETS["full"],
        max_tool_calls=64,
        max_output_tokens=16000,
        reasoning_effort="high",
        first_tool_required=True,
        stage_name="formal_audit",
        usage=request_usage,
        response_schema=PASS2_SCHEMA,
        api_base=api_base,
        timeout=timeout,
        final_timeout=timeout,
    )
    parsed = json.loads(answer)
    return {
        "output": parsed,
        "skipped": False,
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "turns": debug.get("turns", []),
        "tools": debug.get("tools", []),
    }


def render_formal_report_html(trace_data, model_patch):
    verdict = trace_data["verdict"]
    badge_cls = "bug" if verdict == "BUGS FOUND" else "clean"
    pr = trace_data["number"]
    title = html.escape(trace_data["pr_title"])
    head = html.escape(trace_data["head_sha"][:12])
    base = html.escape(trace_data["base_sha"][:12])
    surviving = trace_data["surviving_findings"]
    dropped = trace_data["dropped_candidates"]
    verification = trace_data["pass1"]["output"].get("verification_summary") or []

    def _finding_cards(items, *, show_disposition=True):
        if not items:
            return "<p>None.</p>"
        blocks = []
        for item in items:
            disp = html.escape(item.get("disposition", ""))
            prov = html.escape(item.get("provenance", ""))
            loc = html.escape(f"{item.get('path', '')}:{item.get('line', '')}")
            header = (
                f"[{disp}] [{prov}] {loc}" if show_disposition else f"[{prov}] {loc}"
            )
            blocks.append(
                "<article class='card'>"
                f"<h3>{header}</h3>"
                f"<p><strong>Reason:</strong> {html.escape(item.get('reason', ''))}</p>"
                f"<p><strong>Trigger:</strong> {html.escape(item.get('trigger', ''))}</p>"
                f"<p><strong>Impact:</strong> {html.escape(item.get('impact', ''))}</p>"
                f"<p><strong>Fix:</strong> {html.escape(item.get('fix', ''))}</p>"
                "</article>"
            )
        return "\n".join(blocks)

    ver_rows = "\n".join(
        "<tr>"
        f"<td><code>{html.escape(row.get('model', ''))}</code></td>"
        f"<td>{html.escape(row.get('check_all', ''))}</td>"
        f"<td>{html.escape(row.get('link', ''))}</td>"
        f"<td>{html.escape(row.get('bfs_link', ''))}</td>"
        f"<td>{html.escape(row.get('fuzz_tlac', ''))}</td>"
        f"<td>{html.escape(row.get('dos', ''))}</td>"
        f"<td>{html.escape(row.get('notes', ''))}</td>"
        "</tr>"
        for row in verification
    )
    ver_table = (
        "<table><thead><tr><th>Model</th><th>check-all</th><th>link</th>"
        "<th>bfs-link</th><th>fuzz-tlac</th><th>dos</th><th>Notes</th></tr></thead>"
        f"<tbody>{ver_rows}</tbody></table>"
        if ver_rows
        else "<p>No verification rows reported.</p>"
    )

    patch_section = (
        "<details><summary>Show model.patch "
        f"({len(model_patch.splitlines())} lines)</summary>"
        f"<pre>{html.escape(model_patch)}</pre></details>"
        if model_patch.strip()
        else "<p>No model files modified.</p>"
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Formal verification: PR #{pr}</title>
<style>
  body {{ font-family: system-ui, sans-serif; max-width: 980px; margin: 2rem auto; padding: 0 1rem; line-height: 1.5; }}
  .badge {{ display: inline-block; padding: .2rem .6rem; border-radius: 4px; font-weight: 700; }}
  .bug {{ background: #fee2e2; color: #991b1b; }}
  .clean {{ background: #dcfce7; color: #166534; }}
  .card {{ border: 1px solid #d1d5db; border-radius: 6px; padding: .9rem 1rem; margin: .8rem 0; }}
  table {{ border-collapse: collapse; width: 100%; margin: 1rem 0; font-size: .92rem; }}
  th, td {{ border: 1px solid #d1d5db; padding: .4rem .6rem; text-align: left; vertical-align: top; }}
  pre {{ overflow-x: auto; background: #f3f4f6; padding: 1rem; border-radius: 6px; font-size: .85rem; }}
</style>
</head>
<body>
  <p><a href="../">All formal verification runs</a> · <a href="model.patch">Download model.patch</a> · <a href="trace.json">trace.json</a></p>
  <h1>PR #{pr}: {title}</h1>
  <p><span class="badge {badge_cls}">{html.escape(verdict)}</span> · <code>{base}..{head}</code> · Pass 1: <code>{html.escape(trace_data["pass1_model"])}</code> ({trace_data["pass1"]["elapsed_seconds"]}s, {trace_data["pass1"]["tool_calls"]} tools) · Pass 2: <code>{html.escape(trace_data["pass2_model"])}</code> ({trace_data["pass2"]["elapsed_seconds"]}s)</p>
  <h2>Surviving findings ({len(surviving)})</h2>
  {_finding_cards(surviving)}
  <h2>Hostile audit summary</h2>
  <p>{html.escape(trace_data["pass2"]["output"].get("summary", ""))}</p>
  <h2>Discarded candidates ({len(dropped)})</h2>
  {_finding_cards(dropped)}
  <h2>Verification matrix</h2>
  {ver_table}
  <h2>Model patch</h2>
  {patch_section}
</body>
</html>
"""


def write_formal_index(formal_report_dir, recent_jobs):
    formal_report_dir = Path(formal_report_dir)
    formal_report_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for job in recent_jobs:
        ts = (
            datetime.fromtimestamp(job["completed_at"], UTC).strftime(
                "%Y-%m-%d %H:%M UTC"
            )
            if job.get("completed_at")
            else ""
        )
        verdict = job.get("verdict") or job.get("status", "")
        link = (
            f'<a href="{html.escape(job["report_relpath"])}">report</a>'
            if job.get("report_relpath")
            else html.escape(job.get("error") or "")
        )
        models = ", ".join(job.get("matched_models") or [])
        rows.append(
            "<tr>"
            f"<td>{job['id']}</td>"
            f"<td>{html.escape(job['repo_id'])}#{job['number']}</td>"
            f"<td>{html.escape(job['pr_title'])}</td>"
            f"<td><code>{html.escape(models)}</code></td>"
            f"<td><strong>{html.escape(verdict)}</strong></td>"
            f"<td>{link}</td>"
            f"<td>{ts}</td>"
            "</tr>"
        )
    content = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<title>Ralph formal verification runs</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;}"
        "table{border-collapse:collapse;width:100%;}th,td{border:1px solid #d1d5db;padding:.4rem .6rem;text-align:left;}</style>"
        "</head><body><h1>Ralph formal verification runs</h1>"
        "<table><thead><tr><th>ID</th><th>PR</th><th>Title</th><th>Models</th>"
        "<th>Verdict</th><th>Report</th><th>Completed</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></body></html>\n"
    )
    (formal_report_dir / "index.html").write_text(content, encoding="utf-8")


def _code_base_url(bot_config):
    if bot_config.github_repository:
        return f"https://github.com/{bot_config.github_repository}", "blob"
    return bot_config.repository_url.rstrip("/"), "src/commit"


def merge_formal_section(comment_body, section_markdown):
    """Insert or replace the delimited formal verification section in a comment."""
    block = f"{FORMAL_SECTION_START}\n{section_markdown.strip()}\n{FORMAL_SECTION_END}"
    start = comment_body.find(FORMAL_SECTION_START)
    end = comment_body.find(FORMAL_SECTION_END)
    if start != -1 and end != -1 and start < end:
        end_pos = end + len(FORMAL_SECTION_END)
        return comment_body[:start] + block + comment_body[end_pos:]
    footer_marker = "\n\n---\n\nReviewed:"
    footer_idx = comment_body.find(footer_marker)
    if footer_idx != -1:
        return (
            comment_body[:footer_idx]
            + "\n\n---\n\n"
            + block
            + comment_body[footer_idx:]
        )
    return comment_body.rstrip() + "\n\n---\n\n" + block + "\n"


def render_formal_pending_section(bot_config, head_sha):
    code_url, _ = _code_base_url(bot_config)
    commit_link = f"[`{head_sha[:12]}`](<{code_url}/commit/{head_sha}>)"
    return (
        "### Formal verification (TLA+)\n\n"
        f"This run has triggered a formal verification round for {commit_link}; "
        "results will be published here upon completion."
    )


def render_formal_completed_section(
    bot_config, job, *, trace_data=None, report_base_url="", has_patch=False
):
    code_url, tree = _code_base_url(bot_config)
    head_sha = job["head_sha"]
    commit_link = f"[`{head_sha[:12]}`](<{code_url}/commit/{head_sha}>)"

    if job.get("status") != "complete":
        return (
            "### Formal verification (TLA+): Incomplete\n\n"
            f"Formal verification did not complete for {commit_link}; "
            "the review above is unaffected."
        )

    relpath = job.get("report_relpath") or ""
    report_url = (
        f"{report_base_url.rstrip('/')}/{relpath}"
        if report_base_url and relpath
        else ""
    )
    patch_url = ""
    if has_patch and report_url and relpath.endswith("/report.html"):
        patch_rel = relpath[: -len("report.html")] + "model.patch"
        patch_url = f"{report_base_url.rstrip('/')}/{patch_rel}"

    models = job.get("matched_models") or []
    footer_parts = []
    if models:
        footer_parts.append("Models checked: " + ", ".join(f"`{m}`" for m in models))
    if report_url:
        footer_parts.append(f"[Formal verification report](<{report_url}>)")
    if patch_url:
        footer_parts.append(f"[Model patch](<{patch_url}>)")
    footer = " · ".join(footer_parts)

    verdict = job.get("verdict") or "CLEAN"
    if verdict != "BUGS FOUND":
        lines = [
            "### Formal verification (TLA+): Clean",
            "",
            f"No reachable bugs survived adversarial audit for {commit_link}.",
        ]
        if footer:
            lines.extend(["", footer])
        return "\n".join(lines)

    titles = {}
    if isinstance(trace_data, dict):
        pass1_candidates = ((trace_data.get("pass1") or {}).get("output") or {}).get(
            "candidates"
        ) or []
        for cand in pass1_candidates:
            if isinstance(cand, dict) and cand.get("id"):
                titles[cand["id"]] = cand.get("title") or ""

    surviving = (
        (trace_data.get("surviving_findings") or [])
        if isinstance(trace_data, dict)
        else []
    )
    lines = ["### Formal verification (TLA+): Bugs found", ""]
    for finding in surviving:
        cid = finding.get("candidate_id") or ""
        title = titles.get(cid) or cid or "Formal finding"
        disp = finding.get("disposition") or "should_fix"
        prov = finding.get("provenance") or "MODEL-FOUND"
        path = (finding.get("path") or "").lstrip("./")
        line_no = finding.get("line")
        loc = ""
        if path and isinstance(line_no, int) and line_no >= 1:
            loc_url = f"{code_url}/{tree}/{head_sha}/{quote(path, safe='/')}#L{line_no}"
            loc = f"Location: [`{path}:{line_no}`](<{loc_url}>)"
        elif path:
            loc = f"Location: `{path}`"
        header = (
            f"- **{title}** (`{disp}`, `{prov}`" + (f", `{cid}`" if cid else "") + ")"
        )
        lines.append(header)
        if loc:
            lines.append(f"  {loc}")
        if finding.get("reason"):
            lines.append(f"  {finding['reason'].strip()}")
        if finding.get("trigger"):
            lines.append(f"  Trigger: {finding['trigger'].strip()}")
        if finding.get("fix"):
            lines.append(f"  Suggested fix: {finding['fix'].strip()}")

    if not surviving:
        summary = (
            ((trace_data.get("pass2") or {}).get("output") or {}).get("summary")
            if isinstance(trace_data, dict)
            else ""
        )
        lines.append(summary or f"Formal verification reported bugs for {commit_link}.")
    if footer:
        lines.extend(["", footer])
    return "\n".join(lines)


def update_forgejo_formal_section(
    repo_entry, repo_id, number, head_sha, section_markdown
):
    """Patch Ralph's existing Forgejo PR comment with formal verification status."""
    token_file = repo_entry.get("forgejo_token_file")
    bot_login = repo_entry.get("bot_login")
    if not token_file or not bot_login:
        return False
    try:
        bot_config = config.repository_config({**repo_entry, "repo_id": repo_id})
        token = Path(token_file).read_text(encoding="utf-8").strip()
        if not token:
            return False
        comment = forgejo.find_comment(bot_config, token, int(number), bot_login)
        if not forgejo.comment_matches_head(comment, head_sha):
            LOGGER.info(
                "Skipping Forgejo formal update for %s#%s (%s): comment missing or head changed",
                repo_id,
                number,
                head_sha[:12],
            )
            return False
        original = comment.get("body") or ""
        updated = merge_formal_section(original, section_markdown)
        if updated == original:
            return False
        forgejo.forgejo_request(
            bot_config,
            token,
            f"/issues/comments/{comment['id']}",
            "PATCH",
            {"body": updated},
        )
        return True
    except Exception:
        LOGGER.warning(
            "Could not update Forgejo formal section for %s#%s",
            repo_id,
            number,
            exc_info=True,
        )
        return False


def _publish_formal_pending(repositories, job):
    repo_entry = repositories.get(job["repo_id"])
    if not repo_entry:
        return False
    bot_config = config.repository_config({**repo_entry, "repo_id": job["repo_id"]})
    section = render_formal_pending_section(bot_config, job["head_sha"])
    return update_forgejo_formal_section(
        repo_entry, job["repo_id"], job["number"], job["head_sha"], section
    )


def _publish_formal_finished(repositories, job, report_dir, report_base_url):
    repo_entry = repositories.get(job["repo_id"])
    if not repo_entry:
        return False
    bot_config = config.repository_config({**repo_entry, "repo_id": job["repo_id"]})
    trace_data = None
    has_patch = False
    relpath = job.get("report_relpath") or ""
    if job.get("status") == "complete" and relpath:
        bundle_dir = (Path(report_dir) / "formal" / relpath).parent
        trace_path = bundle_dir / "trace.json"
        if trace_path.is_file():
            try:
                trace_data = json.loads(trace_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                LOGGER.warning("Could not read formal trace %s", trace_path)
        patch_path = bundle_dir / "model.patch"
        if patch_path.is_file():
            try:
                has_patch = bool(patch_path.read_text(encoding="utf-8").strip())
            except OSError:
                has_patch = False
    section = render_formal_completed_section(
        bot_config,
        job,
        trace_data=trace_data,
        report_base_url=report_base_url,
        has_patch=has_patch,
    )
    return update_forgejo_formal_section(
        repo_entry, job["repo_id"], job["number"], job["head_sha"], section
    )


def _insert_telegram_notice(db, key, text):
    has_outbox = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='outbox'"
    ).fetchone()
    if not has_outbox:
        return
    db.execute(
        "INSERT OR IGNORE INTO outbox (key, text) VALUES (?, ?)",
        (key, text[:4000]),
    )


def enqueue_telegram_notice(state_dir, key, text):
    db_path = Path(state_dir) / "telegram.sqlite3"
    if not db_path.exists():
        return
    with closing(sqlite3.connect(db_path, timeout=30)) as db, db:
        _insert_telegram_notice(db, key, text)


def _notify_finished_job(state_dir, job, report_base_url):
    if job["status"] == "complete":
        verdict = job.get("verdict") or "CLEAN"
        icon = "🔬" if verdict == "BUGS FOUND" else "✅"
        relpath = job.get("report_relpath") or ""
        link = (
            f"\nReport: {report_base_url.rstrip('/')}/{relpath}"
            if report_base_url and relpath
            else ""
        )
        models_str = ", ".join(job.get("matched_models") or []) or "manual"
        enqueue_telegram_notice(
            state_dir,
            f"formal:{job['id']}",
            f"{icon} Formal verification ({verdict})\n"
            f"{job['repo_id']}#{job['number']}: {job['pr_title']}\n"
            f"Models: {models_str}{link}",
        )
    elif job["status"] == "failed":
        enqueue_telegram_notice(
            state_dir,
            f"formal-fail:{job['id']}",
            f"⚠️ Formal verification failed\n"
            f"{job['repo_id']}#{job['number']}: {job['pr_title']}\n"
            f"{(job.get('error') or 'unknown error')[:400]}",
        )


def run_manifest(manifest_path):
    """Execute one formal verification job described by manifest.json."""
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    state_dir = Path(manifest["state_dir"])
    formal_dir = state_dir / "formal"
    report_dir = Path(manifest["report_dir"]) / "formal"
    queue = FormalQueue(formal_dir / "queue.sqlite3")
    job_id = int(manifest["job_id"])
    repo_id = manifest["repo_id"]
    number = int(manifest["number"])
    head_sha = manifest["head_sha"]
    base_sha = manifest["base_sha"]
    pr_title = manifest["pr_title"]
    matched_models = manifest["matched_models"]

    mirror_dir = formal_dir / "formal-methods.git"
    slot_dir = formal_dir / "slot-0" / "bitcoin"
    ccache_dir = formal_dir / "ccache"
    ccache_dir.mkdir(parents=True, exist_ok=True)
    run_root = Path(
        tempfile.mkdtemp(prefix=f"formal-{job_id}-", dir=formal_dir / "runs")
    )
    fm_worktree = run_root / "fm"
    tlac_disk_dir = run_root / "tlac-disk"
    tlac_disk_dir.mkdir(parents=True, exist_ok=True)

    try:
        fm_rev = sync_formal_repo(
            mirror_dir,
            manifest.get("formal_repo_url", DEFAULT_FORMAL_REPO),
            token_file=manifest.get("formal_repo_token_file"),
        )
        source_repo = manifest["bitcoin_source_repo"]
        prepare_bitcoin_slot(slot_dir, source_repo, head_sha, base_sha)

        subprocess.run(
            ["git", "clone", "--quiet", str(mirror_dir), str(fm_worktree)],
            check=True,
            capture_output=True,
            text=True,
            timeout=180,
        )

        diff_text = _git(
            slot_dir, "diff", f"{base_sha}..{head_sha}", timeout=120
        ).stdout
        if len(diff_text) > 180_000:
            diff_text = (
                diff_text[:180_000]
                + "\n... [diff truncated; inspect $BITCOIN_CORE] ...\n"
            )

        if not matched_models:
            diff_u0 = _git(
                slot_dir, "diff", "-U0", f"{base_sha}..{head_sha}", timeout=120
            ).stdout
            matched_models = match_models_for_diff(fm_worktree, diff_u0)
            if not matched_models:
                changed = [
                    line.strip()
                    for line in _git(
                        slot_dir, "diff", "--name-only", f"{base_sha}..{head_sha}"
                    ).stdout.splitlines()
                    if line.strip()
                ]
                matched_models = match_models(fm_worktree, changed)

        if (fm_worktree / "justfile").is_file() and manifest.get("prebuild_core", True):
            work_tmp_dir = run_root / "tmp"
            work_tmp_dir.mkdir(parents=True, exist_ok=True)
            build_env = {
                **os.environ,
                "BITCOIN_CORE": str(slot_dir),
                "BITCOIN_SRC": str(slot_dir / "src"),
                "BITCOIN_BUILD": str(slot_dir / "build-links"),
                "SCHED_BUILD": str(slot_dir / "build-ipc"),
                "CCACHE_DIR": str(ccache_dir),
                "CCACHE_MAXSIZE": "25G",
                "NIX_ENFORCE_PURITY": "0",
                "TMPDIR": str(work_tmp_dir),
                "CMAKE_BUILD_PARALLEL_LEVEL": "6",
            }
            core_res = _run_shell_cmd(
                manifest.get("formal_shell"),
                ["just", "core"],
                cwd=fm_worktree,
                env=build_env,
                timeout=1200,
            )
            if core_res.returncode != 0:
                raise RuntimeError(
                    f"Core build failed before Pass 1: {_last_error_line(core_res.stderr, core_res.stdout)}"
                )
            prepare_lean_package_caches(
                formal_dir,
                fm_worktree,
                formal_shell=manifest.get("formal_shell"),
                env=build_env,
                fetch_models=set(matched_models) if matched_models else None,
            )

        ledger = usage.Ledger(state_dir / "usage.sqlite3")
        req_usage = usage.RequestUsage(ledger, f"formal:{repo_id}:{number}:{job_id}")

        pass1_timeout = int(manifest.get("pass1_timeout", PASS1_TIMEOUT_SECONDS))
        pass1_prompt = build_pass1_prompt(
            number,
            pr_title,
            base_sha,
            head_sha,
            matched_models,
            diff_text,
            timeout_seconds=pass1_timeout,
        )
        pass1 = run_pass1_agy(
            agy_executable=manifest["agy_executable"],
            formal_shell=manifest.get("formal_shell"),
            fm_worktree=fm_worktree,
            bitcoin_slot=slot_dir,
            ccache_dir=ccache_dir,
            tlac_disk_dir=tlac_disk_dir,
            prompt=pass1_prompt,
            model_name=manifest.get("pass1_model", DEFAULT_PASS1_MODEL),
            timeout=pass1_timeout,
            request_usage=req_usage,
        )
        model_patch = _capture_model_patch(fm_worktree)

        api_key = Path(manifest["openai_key_file"]).read_text(encoding="utf-8").strip()
        pass2 = run_pass2_audit(
            api_key=api_key,
            api_base=manifest["openai_api_base"],
            bitcoin_slot=slot_dir,
            base_sha=base_sha,
            head_sha=head_sha,
            number=number,
            pr_title=pr_title,
            pass1_output=pass1["output"],
            model_patch=model_patch,
            model_name=manifest.get("pass2_model", DEFAULT_PASS2_MODEL),
            timeout=int(manifest.get("pass2_timeout", PASS2_TIMEOUT_SECONDS)),
            request_usage=req_usage,
        )

        decisions = pass2["output"].get("decisions") or []
        surviving = [
            d for d in decisions if d.get("disposition") in {"must_fix", "should_fix"}
        ]
        dropped = [d for d in decisions if d.get("disposition") == "drop"]
        verdict = "BUGS FOUND" if surviving else "CLEAN"

        slug = f"{number}-{head_sha[:12]}-{job_id}"
        bundle_dir = report_dir / slug
        bundle_dir.mkdir(parents=True, exist_ok=True)
        trace_data = {
            "job_id": job_id,
            "repo_id": repo_id,
            "number": number,
            "pr_title": pr_title,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "formal_methods_rev": fm_rev,
            "matched_models": matched_models,
            "pass1_model": manifest.get("pass1_model", DEFAULT_PASS1_MODEL),
            "pass2_model": manifest.get("pass2_model", DEFAULT_PASS2_MODEL),
            "verdict": verdict,
            "surviving_findings": surviving,
            "dropped_candidates": dropped,
            "pass1": pass1,
            "pass2": pass2,
            "completed_at": int(time.time()),
        }
        (bundle_dir / "model.patch").write_text(model_patch, encoding="utf-8")
        (bundle_dir / "trace.json").write_text(
            json.dumps(trace_data, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        (bundle_dir / "report.html").write_text(
            render_formal_report_html(trace_data, model_patch), encoding="utf-8"
        )

        checked_models = [
            m.strip()
            for m in (pass1["output"].get("models_updated") or [])
            if isinstance(m, str) and m.strip()
        ] or matched_models

        relpath = f"{slug}/report.html"
        queue.complete(
            job_id,
            verdict=verdict,
            report_relpath=relpath,
            matched_models=checked_models,
        )
        write_formal_index(report_dir, queue.recent_completed())
        return trace_data
    except Exception as exc:
        LOGGER.exception("Formal verification job %s failed", job_id)
        queue.fail(job_id, str(exc))
        write_formal_index(report_dir, queue.recent_completed())
        raise
    finally:
        shutil.rmtree(run_root, ignore_errors=True)


def _poll_manual_requests(state_dir, queue, repositories, formal_repo_dir):
    tg_path = Path(state_dir) / "telegram.sqlite3"
    jobs_path = Path(state_dir) / "jobs.sqlite3"
    if not tg_path.exists() or not jobs_path.exists():
        return []
    enqueued = []
    with closing(sqlite3.connect(tg_path, timeout=30)) as tg, tg:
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
            with closing(_readonly(jobs_path)) as jobs:
                job = jobs.execute(
                    "SELECT head, base_ref, review_result FROM jobs "
                    "WHERE repo_id = ? AND number = ? AND review_result IS NOT NULL "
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
            head_sha, _, raw_result = job
            parsed = json.loads(raw_result)
            base_sha = (
                parsed.get("merge_base")
                or parsed.get("base_sha")
                or (parsed.get("run", {}).get("base_sha") or "")
            )
            pr_title = (
                parsed.get("run", {}).get("pr_title") or f"Pull request #{number}"
            )
            if not base_sha:
                tg.execute(
                    "UPDATE formal_requests SET processed = 1 WHERE id = ?", (req_id,)
                )
                continue
            created = queue.enqueue(
                repo_id=repo_id,
                number=number,
                head_sha=head_sha,
                base_sha=base_sha,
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
    with closing(_readonly(jobs_path)) as jobs:
        if last_id_raw is None:
            max_id = jobs.execute("SELECT COALESCE(MAX(id), 0) FROM jobs").fetchone()[0]
            queue.set_meta("last_observed_job_id", max_id)
            return []
        last_id = int(last_id_raw)
        rows = jobs.execute(
            "SELECT id, repo_id, number, head, review_result FROM jobs "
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
        for job_id, repo_id, number, head_sha, raw_result in rows:
            parsed = json.loads(raw_result)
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
            base_sha = (
                parsed.get("merge_base")
                or parsed.get("base_sha")
                or run.get("base_sha")
            )
            if not base_sha:
                continue
            matched = []
            if checkout.exists():
                diff_u0 = _git(
                    checkout,
                    "diff",
                    "-U0",
                    f"{base_sha}..{head_sha}",
                    check=False,
                    timeout=60,
                )
                if diff_u0.returncode == 0:
                    matched = match_models_for_diff(fm_tmp, diff_u0.stdout)
            if not matched and not checkout.exists():
                changed_paths = run.get("changed_paths") or []
                if changed_paths:
                    matched = match_models(fm_tmp, changed_paths)
            if not matched:
                continue
            pr_title = run.get("pr_title") or f"Pull request #{number}"
            created = queue.enqueue(
                repo_id=repo_id,
                number=number,
                head_sha=head_sha,
                base_sha=base_sha,
                pr_title=pr_title,
                matched_models=matched,
                source="auto",
            )
            if created is not None:
                enqueued.append(queue.get(created))
    queue.set_meta("last_observed_job_id", rows[-1][0])
    return [job for job in enqueued if job is not None]


def run_coordinator(
    *,
    state_dir,
    report_dir,
    repositories_file,
    openai_key_file,
    openai_api_base,
    agy_executable,
    formal_shell,
    formal_executable,
    formal_repo_url=DEFAULT_FORMAL_REPO,
    formal_repo_token_file=None,
    target_repo_id="core",
    pass1_model=DEFAULT_PASS1_MODEL,
    pass2_model=DEFAULT_PASS2_MODEL,
    report_base_url="",
    auto_enqueue=True,
    use_systemd=True,
    poll_interval=15.0,
):
    """Single-worker coordinator that queues and dispatches formal jobs."""
    state_dir = Path(state_dir)
    formal_dir = state_dir / "formal"
    (formal_dir / "attempts").mkdir(parents=True, exist_ok=True)
    (formal_dir / "runs").mkdir(parents=True, exist_ok=True)
    repositories = json.loads(Path(repositories_file).read_text(encoding="utf-8"))
    queue = FormalQueue(formal_dir / "queue.sqlite3")
    recovered, adopted = reconcile_running_jobs(
        formal_dir, queue, use_systemd=use_systemd
    )
    adopted_jobs = set(adopted)
    if recovered:
        LOGGER.warning("Marked %d interrupted formal job(s) failed", len(recovered))
        for job_id in recovered:
            finished = queue.get(job_id)
            if finished is not None:
                _publish_formal_finished(
                    repositories, finished, report_dir, report_base_url
                )
                _notify_finished_job(state_dir, finished, report_base_url)
    if adopted_jobs:
        LOGGER.info(
            "Adopting %d live formal job(s) across coordinator restart",
            len(adopted_jobs),
        )
    swept = cleanup_orphaned_runs(formal_dir, queue)
    if swept:
        LOGGER.info("Removed %d orphaned formal run directory(s)", swept)
    cleanup_finished_attempts(formal_dir, queue, use_systemd=use_systemd)

    mirror_dir = formal_dir / "formal-methods.git"
    sync_formal_repo(mirror_dir, formal_repo_url, token_file=formal_repo_token_file)

    stop = False

    def _handle_signal(_sig, _frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    while not stop:
        try:
            newly_queued = _poll_manual_requests(
                state_dir, queue, repositories, mirror_dir
            )
            if auto_enqueue:
                newly_queued.extend(
                    _poll_completed_reviews(
                        state_dir, queue, target_repo_id, mirror_dir
                    )
                )
            for queued_job in newly_queued:
                _publish_formal_pending(repositories, queued_job)
            if adopted_jobs:
                reconcile_running_jobs(formal_dir, queue, use_systemd=use_systemd)
                for job_id in list(adopted_jobs):
                    finished = queue.get(job_id)
                    if finished is None or finished["status"] in {"complete", "failed"}:
                        adopted_jobs.discard(job_id)
                        if finished is not None:
                            _publish_formal_finished(
                                repositories, finished, report_dir, report_base_url
                            )
                            _notify_finished_job(state_dir, finished, report_base_url)
                if not adopted_jobs:
                    cleanup_orphaned_runs(formal_dir, queue)
                    cleanup_finished_attempts(
                        formal_dir, queue, use_systemd=use_systemd
                    )
            job = queue.claim_next()
            if job is not None:
                repo_cfg = repositories[job["repo_id"]]
                local_checkout = (
                    config.repository_state_dir(state_dir, job["repo_id"]) / "checkout"
                )
                source_repo = (
                    str(local_checkout)
                    if local_checkout.exists()
                    else repo_cfg["origin"]
                )
                instance = f"{job['id']}-{uuid.uuid4().hex}"
                attempt_dir = formal_dir / "attempts" / instance
                attempt_dir.mkdir(parents=True, exist_ok=True)
                manifest_path = attempt_dir / "manifest.json"
                manifest_path.write_text(
                    json.dumps(
                        {
                            "executable": str(formal_executable),
                            "job_id": job["id"],
                            "repo_id": job["repo_id"],
                            "number": job["number"],
                            "head_sha": job["head_sha"],
                            "base_sha": job["base_sha"],
                            "pr_title": job["pr_title"],
                            "matched_models": job["matched_models"],
                            "state_dir": str(state_dir),
                            "report_dir": str(report_dir),
                            "report_base_url": report_base_url,
                            "formal_repo_url": formal_repo_url,
                            "formal_repo_token_file": (
                                str(formal_repo_token_file)
                                if formal_repo_token_file
                                else None
                            ),
                            "bitcoin_source_repo": source_repo,
                            "openai_key_file": str(openai_key_file),
                            "openai_api_base": openai_api_base,
                            "agy_executable": str(agy_executable),
                            "formal_shell": str(formal_shell) if formal_shell else None,
                            "pass1_model": pass1_model,
                            "pass2_model": pass2_model,
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                if use_systemd:
                    unit = f"ralph-formal-job@{instance}.service"
                    LOGGER.info(
                        "Starting %s for %s#%s", unit, job["repo_id"], job["number"]
                    )
                    result = subprocess.run(
                        ["systemctl", "start", "--wait", unit],
                        check=False,
                        capture_output=True,
                        text=True,
                    )
                    if result.returncode != 0:
                        LOGGER.error(
                            "%s exited %s: %s",
                            unit,
                            result.returncode,
                            result.stderr.strip(),
                        )
                        _, still_live = reconcile_running_jobs(
                            formal_dir, queue, use_systemd=use_systemd
                        )
                        if job["id"] in still_live:
                            adopted_jobs.add(job["id"])
                            continue
                        cleanup_orphaned_runs(formal_dir, queue)
                else:
                    try:
                        run_manifest(manifest_path)
                    except (
                        RuntimeError,
                        OSError,
                        subprocess.SubprocessError,
                        ValueError,
                    ):
                        LOGGER.warning(
                            "Inline formal job %s failed; recorded in queue", job["id"]
                        )
                finished = queue.get(job["id"])
                if finished is not None:
                    _publish_formal_finished(
                        repositories, finished, report_dir, report_base_url
                    )
                    _notify_finished_job(state_dir, finished, report_base_url)
                cleanup_finished_attempts(formal_dir, queue, use_systemd=use_systemd)
                continue
        except Exception:
            LOGGER.exception("Formal coordinator tick failed")
        for _ in range(int(poll_interval * 2)):
            if stop:
                break
            time.sleep(0.5)


def discover_link_models(formal_repo):
    """Return sorted TLA+/Lean models with non-IPC C++ link build scripts."""
    models_dir = Path(formal_repo) / "models"
    if not models_dir.is_dir():
        return []
    found = []
    for model_dir in sorted(models_dir.iterdir()):
        if not model_dir.is_dir():
            continue
        has_model = (model_dir / "specs").is_dir() or (model_dir / "lean").is_dir()
        build_sh = model_dir / "link" / "build.sh"
        if not has_model or not build_sh.is_file():
            continue
        script = build_sh.read_text(encoding="utf-8", errors="replace")
        if any(marker in script for marker in ("SCHED_BUILD", "build-ipc")):
            continue
        found.append(model_dir.name)
    return found


def _last_error_line(stderr, stdout):
    for text in (stderr, stdout):
        lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
        if lines:
            return lines[-1][:200]
    return "command failed"


def _prepare_master_slot(slot_dir, seed_repo, origin_url):
    """Ensure slot_dir is detached at the latest master (or HEAD) from origin_url."""
    slot_dir = Path(slot_dir)
    if not (slot_dir / ".git").exists():
        slot_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "--quiet", "--no-checkout", str(seed_repo), str(slot_dir)],
            check=True,
            capture_output=True,
            text=True,
            timeout=600,
        )
    fetch = _git(
        slot_dir,
        "fetch",
        "--quiet",
        "--no-tags",
        str(origin_url),
        "master",
        check=False,
        timeout=300,
    )
    if fetch.returncode != 0:
        _git(
            slot_dir,
            "fetch",
            "--quiet",
            "--no-tags",
            str(origin_url),
            "HEAD",
            timeout=300,
        )
    _git(slot_dir, "checkout", "--quiet", "--force", "--detach", "FETCH_HEAD")
    _git(
        slot_dir,
        "clean",
        "-fdx",
        "-e",
        "build-links/",
        "-e",
        "build-ipc/",
        timeout=180,
    )
    return _git(slot_dir, "rev-parse", "HEAD").stdout.strip()


def _run_shell_cmd(formal_shell, args, *, cwd, env, timeout):
    cmd = [*([str(formal_shell)] if formal_shell else []), *args]
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def run_baseline_check(
    *,
    state_dir,
    repositories_file,
    target_repo_id="core",
    formal_shell=None,
    formal_repo_url=DEFAULT_FORMAL_REPO,
    formal_repo_token_file=None,
    always_notify=False,
):
    """Build Core master + all non-IPC TLA+ link harnesses and check DoS manifest."""
    state_dir = Path(state_dir)
    formal_dir = state_dir / "formal"
    (formal_dir / "runs").mkdir(parents=True, exist_ok=True)
    ccache_dir = formal_dir / "ccache"
    ccache_dir.mkdir(parents=True, exist_ok=True)

    repositories = json.loads(Path(repositories_file).read_text(encoding="utf-8"))
    repo_cfg = repositories[target_repo_id]
    local_checkout = config.repository_state_dir(state_dir, target_repo_id) / "checkout"
    seed_repo = str(local_checkout) if local_checkout.exists() else repo_cfg["origin"]

    mirror_dir = formal_dir / "formal-methods.git"
    fm_rev = sync_formal_repo(
        mirror_dir, formal_repo_url, token_file=formal_repo_token_file
    )

    slot_dir = formal_dir / "slot-baseline" / "bitcoin"
    core_sha = _prepare_master_slot(slot_dir, seed_repo, repo_cfg["origin"])

    run_root = Path(
        tempfile.mkdtemp(prefix="formal-baseline-", dir=formal_dir / "runs")
    )
    fm_worktree = run_root / "fm"
    work_tmp_dir = run_root / "tmp"
    work_tmp_dir.mkdir(parents=True, exist_ok=True)

    core_build_error = None
    dos_manifest_error = None
    failed_models = {}
    checked_models = []

    try:
        subprocess.run(
            ["git", "clone", "--quiet", str(mirror_dir), str(fm_worktree)],
            check=True,
            capture_output=True,
            text=True,
            timeout=180,
        )
        env = {
            **os.environ,
            "BITCOIN_CORE": str(slot_dir),
            "BITCOIN_SRC": str(slot_dir / "src"),
            "BITCOIN_BUILD": str(slot_dir / "build-links"),
            "SCHED_BUILD": str(slot_dir / "build-ipc"),
            "CCACHE_DIR": str(ccache_dir),
            "CCACHE_MAXSIZE": "25G",
            "NIX_ENFORCE_PURITY": "0",
            "TMPDIR": str(work_tmp_dir),
            "CMAKE_BUILD_PARALLEL_LEVEL": "6",
        }
        core_res = _run_shell_cmd(
            formal_shell, ["just", "core"], cwd=fm_worktree, env=env, timeout=1200
        )
        if core_res.returncode != 0:
            core_build_error = _last_error_line(core_res.stderr, core_res.stdout)
        else:
            prepare_lean_package_caches(
                formal_dir,
                fm_worktree,
                formal_shell=formal_shell,
                env=env,
            )
            checked_models = discover_link_models(fm_worktree)
            for model_name in checked_models:
                res = _run_shell_cmd(
                    formal_shell,
                    ["bash", f"models/{model_name}/link/build.sh"],
                    cwd=fm_worktree,
                    env=env,
                    timeout=300,
                )
                if res.returncode != 0:
                    failed_models[model_name] = _last_error_line(res.stderr, res.stdout)
            if (fm_worktree / "tools" / "dos" / "check_manifest.py").is_file():
                dos_res = _run_shell_cmd(
                    formal_shell,
                    ["just", "dos-manifest"],
                    cwd=fm_worktree,
                    env=env,
                    timeout=60,
                )
                if dos_res.returncode != 0:
                    dos_manifest_error = _last_error_line(
                        dos_res.stderr, dos_res.stdout
                    )
    finally:
        shutil.rmtree(run_root, ignore_errors=True)

    ok = core_build_error is None and not failed_models and dos_manifest_error is None
    signature = json.dumps(
        {
            "core_build": bool(core_build_error),
            "dos_manifest": bool(dos_manifest_error),
            "models": sorted(failed_models),
        },
        sort_keys=True,
    )

    status_path = formal_dir / "baseline-status.json"
    previous = {}
    if status_path.is_file():
        try:
            previous = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous = {}

    now = int(time.time())
    prev_ok = previous.get("ok")
    prev_sig = previous.get("signature")
    last_alerted = int(previous.get("last_alerted_at") or 0)
    should_alert_fail = not ok and (
        always_notify
        or prev_ok is not False
        or signature != prev_sig
        or (now - last_alerted) >= 7 * 86400
    )
    should_alert_ok = ok and (always_notify or prev_ok is False)

    if should_alert_fail:
        lines = [
            "⚠️ Formal baseline drift detected",
            f"Core master: {core_sha[:12]} · formal-methods: {fm_rev[:7]}",
        ]
        if core_build_error:
            lines.append(f"Core build failed: {core_build_error}")
        if failed_models:
            names = ", ".join(sorted(failed_models))
            lines.append(
                f"Broken link harnesses ({len(failed_models)}/{len(checked_models)}): {names}"
            )
            for name in sorted(failed_models)[:10]:
                lines.append(f"- {name}: {failed_models[name]}")
            if len(failed_models) > 10:
                lines.append(f"- ... and {len(failed_models) - 10} more")
        if dos_manifest_error:
            lines.append(f"DoS manifest drift: {dos_manifest_error}")
        enqueue_telegram_notice(
            state_dir,
            f"formal-baseline-fail:{now}:{core_sha[:12]}",
            "\n".join(lines),
        )
        last_alerted = now
    elif should_alert_ok:
        enqueue_telegram_notice(
            state_dir,
            f"formal-baseline-ok:{now}:{core_sha[:12]}",
            f"✅ Formal baseline healthy\n"
            f"Core master: {core_sha[:12]} · formal-methods: {fm_rev[:7]}\n"
            f"All {len(checked_models)} formal link harnesses and DoS manifest checks passed.",
        )

    result = {
        "checked_at": now,
        "core_sha": core_sha,
        "formal_methods_rev": fm_rev,
        "ok": ok,
        "signature": signature,
        "models_checked": len(checked_models),
        "failed_models": failed_models,
        "core_build_error": core_build_error,
        "dos_manifest_error": dos_manifest_error,
        "last_alerted_at": last_alerted,
    }
    status_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    LOGGER.info(
        "Formal baseline check %s (core=%s, fm=%s, checked=%d, failed=%d)",
        "OK" if ok else "DRIFT",
        core_sha[:12],
        fm_rev[:7],
        len(checked_models),
        len(failed_models),
    )
    return result
