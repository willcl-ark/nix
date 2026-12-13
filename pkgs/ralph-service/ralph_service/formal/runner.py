"""Formal verification git slots, Lean caches, and Pass 1 / Pass 2 execution."""

import base64
import fcntl
import hashlib
import json
import logging
import os
import select
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from ralph import agy, model, protocol, repository, usage

from .. import report as review_report
from .queue import (
    DEFAULT_FORMAL_REPO,
    DEFAULT_PASS1_MODEL,
    DEFAULT_PASS2_MODEL,
    MAX_PATCH_BYTES,
    PASS1_TIMEOUT_SECONDS,
    PASS2_TIMEOUT_SECONDS,
    FormalQueue,
    _POLL_SECONDS,
    match_models,
    match_models_for_diff,
)
from .report import render_formal_report_html, write_formal_index

LOGGER = logging.getLogger(__name__)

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


def _last_error_line(stderr, stdout):
    for text in (stderr, stdout):
        lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
        if lines:
            return lines[-1][:200]
    return "command failed"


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

        ledger = usage.Ledger(formal_dir / "usage.sqlite3")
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
        review_report._write_public_file(bundle_dir / "model.patch", model_patch)
        review_report._write_public_file(
            bundle_dir / "trace.json",
            json.dumps(trace_data, indent=2, ensure_ascii=False),
        )
        review_report._write_public_file(
            bundle_dir / "report.html",
            render_formal_report_html(trace_data, model_patch),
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
