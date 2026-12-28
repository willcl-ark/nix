"""Formal verification git slots, Lean caches, and Pass 1 / Pass 2 execution."""

import base64
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from ralph import agy, model, protocol, repository, usage

from .. import comments
from .. import report as review_report
from .checks import CHECK_KINDS, CHECK_STATUSES, verification_summary
from .queue import (
    DEFAULT_FORMAL_REPO,
    DEFAULT_PASS1_MODEL,
    DEFAULT_PASS2_MODEL,
    MAX_PATCH_BYTES,
    MODEL_TREES,
    PASS1_TIMEOUT_SECONDS,
    PASS2_TIMEOUT_SECONDS,
    FormalQueue,
    match_models,
    match_models_for_diff,
)
from .report import BUILD_FAILURE, render_formal_report_html, write_formal_index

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
        "kind": {"type": "string", "enum": list(CHECK_KINDS)},
        "status": {"type": "string", "enum": list(CHECK_STATUSES)},
        "detail": protocol.STRING,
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


def _build_diagnostic(log_path, checkout):
    """Ninja writes compiler diagnostics to stdout before just reports failure."""
    with log_path.open(encoding="utf-8", errors="replace") as log:
        for raw in log:
            line = re.sub(r"\x1b\[[0-9;]*m", "", raw).strip()
            if line.startswith("CMake Error"):
                if line.endswith(":"):
                    line += " " + next(log, "").strip()
            elif not re.search(r": (?:fatal )?error:|undefined reference to", line):
                continue
            line = line.replace(f"{checkout}/", "")
            return model._safe_error_message(line)[:300]
    return "No compiler diagnostic found"


def _build_core(formal_dir, job_id, shell, cwd, env):
    logs = formal_dir / "build-logs"
    logs.mkdir(mode=0o700, exist_ok=True)
    path = logs / f"{job_id}.log"
    # Write directly to disk so timeouts and interrupted jobs retain partial output.
    with path.open("xb") as log:
        path.chmod(0o600)
        try:
            result = _run_shell_cmd(
                shell, ["just", "core"], cwd=cwd, env=env, timeout=1200, log=log
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"{BUILD_FAILURE}: timed out after {exc.timeout}s"
            ) from exc
    if result.returncode:
        diagnostic = _build_diagnostic(path, env["BITCOIN_CORE"])
        raise RuntimeError(f"{BUILD_FAILURE}: {diagnostic}")


def _run_shell_cmd(formal_shell, args, *, cwd, env, timeout, log=None):
    cmd = [*([str(formal_shell)] if formal_shell else []), *args]
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        stdout=log if log is not None else subprocess.PIPE,
        stderr=subprocess.STDOUT if log is not None else subprocess.PIPE,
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
    models_dir = Path(fm_worktree) / "lean"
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
        external_packages = [
            pkg
            for pkg in packages
            if isinstance(pkg, dict) and pkg.get("type") != "path"
        ]
        if not external_packages:
            continue
        has_mathlib = any(pkg.get("name") == "mathlib" for pkg in external_packages)
        populate_cmd = (
            ["lake", "exe", "cache", "get"] if has_mathlib else ["lake", "env", "true"]
        )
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
        allow_fetch = fetch_models is None or f"lean/{model_name}" in fetch_models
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
                    "Populating Lean package cache for %s (%s) via %s",
                    model_name,
                    digest,
                    " ".join(populate_cmd),
                )
                res = _run_shell_cmd(
                    formal_shell,
                    populate_cmd,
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
                        "%s failed for %s: %s",
                        " ".join(populate_cmd),
                        model_name,
                        _last_error_line(res.stderr, res.stdout),
                    )
            else:
                link_path.symlink_to(packages_dir)
                prepared[model_name] = str(packages_dir)
    return prepared


def prepare_bitcoin_slot(slot_dir, source_repo, merge_sha):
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
        f"refs/ralph/merges/{merge_sha}",
        timeout=300,
    )
    _git(slot_dir, "checkout", "--force", "--detach", merge_sha, timeout=180)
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
    merge_sha,
    matched_models,
    diff_text,
    *,
    timeout_seconds=PASS1_TIMEOUT_SECONDS,
):
    models_note = (
        ", ".join(matched_models)
        if matched_models
        else "(none matched automatically)"
    )
    timeout_minutes = max(1, int(timeout_seconds) // 60)
    return f"""You are formally verifying Bitcoin Core PR #{number} ({pr_title}) using the
bitcoin-core-formal-methods repository (your current working directory) against
the checked-out PR merge in $BITCOIN_CORE (`{base_sha[:12]}..{merge_sha[:12]}`).

## Environment & Scope
- `BITCOIN_CORE`, `BITCOIN_BUILD`, `NIX_ENFORCE_PURITY=0`, and a non-`/tmp`
  `TMPDIR` are already set. Bash and the Nix toolchain are on PATH.
  Do NOT run `nix develop`. The Core revision override is intentional because
  the target is the PR merge. Do not switch to the revision in `tools/core-rev`.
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
- Skip heavy unrelated rounds. Stop exploring once you have run the targeted
  checks and briefly confirmed or reproduced candidate bugs.

## Workflow
1. Inspect the PR diff below. Run `just models` and read the relevant `scope`
   files under `components/`, `models/` (TLA+) and `lean/` (Lean 4).
   Use the full model directory as <model> if names are ambiguous.
2. `just core` has already built the PR merge in `$BITCOIN_BUILD`.
3. Update the selected models' `specs/*.tla`, `cfgs.py`, `lean/*.lean` or C++
   `link/` harnesses to reflect the PR's behavior. Do NOT weaken invariants
   or proofs (`sorry`) to hide a violation.
4. Run `just spec-lint --strict <model>` on each modified TLA+ model.
   Select relevant configs from `cfgs.py` and run `just check <model> <config>`.
   For Lean proofs run `just check <model>`. Compare results to expected
   verdicts. An expected invariant violation alone is not evidence of a bug.
5. Select relevant entries in `link/configs.txt` and run
   `timeout 120 just differential-check <model> <config>` against Core.
   Calibration cases can expect mismatches. If further fuzzing is warranted,
   run `timeout 120 just differential-fuzz <model> 60`.
   In verification_summary report each command separately using its recipe
   name as kind and full model path (e.g. components/addrman) as model.
   Use the same full paths for models_updated. Include check and differential-check
   for each selected model and spec-lint for modified TLA+ models. Fuzzing is
   optional. Record exact configs and observed results in detail. Use passed
   or failed only for completed checks against their expected outcomes, error
   for command or build errors, timeout for interrupted checks, skipped or
   not_applicable with a reason for checks not run. Never infer a pass.
6. Report every real candidate bug with exact C++ `path` and 1-based `line`,
   provenance (`MODEL-FOUND` vs `CODE-READING`), concrete counterexample/trigger,
   impact, and minimal fix. A separate hostile audit pass will challenge every
   candidate against the C++ code, so only report grounded leads.

## PR diff ({base_sha[:12]}..{merge_sha[:12]})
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
1. Exact C++ reachability: trace actual callers and preconditions on the PR merge.
   Drop anything caused by model over-abstraction, missing guards, or impossible
   call sequences.
2. Concrete trigger: confirm a real step-by-step trigger or counterexample
   mapped to C++ file:line on the PR merge.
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
    trees = [tree for tree in MODEL_TREES if (Path(fm_worktree) / tree).is_dir()]
    if trees:
        _git(fm_worktree, "add", "-N", "--", *trees)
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
    work_tmp_dir = Path(tlac_disk_dir).parent / "tmp"
    work_tmp_dir.mkdir(parents=True, exist_ok=True)
    result = agy.run_cli(
        agy_executable,
        prompt,
        cwd=fm_worktree,
        model=model_name,
        reasoning_effort="high",
        timeout=timeout,
        settings=_FORMAL_AGY_SETTINGS,
        add_dirs=(bitcoin_slot,),
        response_schema=PASS1_SCHEMA,
        wrapper_command=(formal_shell,) if formal_shell else (),
        env_extra={
            "BITCOIN_CORE": str(bitcoin_slot),
            "ALLOW_CORE_REV_MISMATCH": "1",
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
        },
        stage_name="formal_pass1",
        usage=request_usage,
    )
    parsed = json.loads(result.answer)
    return {
        "output": parsed,
        "conversation_id": result.conversation_id,
        "elapsed_seconds": result.elapsed_seconds,
        "tool_calls": len(result.tools),
        "usage": result.usage,
    }


def run_pass2_audit(
    *,
    api_key,
    api_base,
    bitcoin_slot,
    base_sha,
    head_sha,
    merge_sha,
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
                "summary": "Pass 1 reported no candidates for audit.",
            },
            "skipped": True,
            "elapsed_seconds": 0.0,
            "turns": [],
            "tools": [],
        }

    started = time.monotonic()
    snapshot = repository.snapshot_repository(
        bitcoin_slot, base_sha, merge_sha, pr_head_sha=head_sha
    )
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


def _validate_audit(candidates, decisions):
    """An omitted decision must not silently count as a dropped finding."""
    expected = [item["id"] for item in candidates]
    actual = [item["candidate_id"] for item in decisions]
    if len(set(expected)) != len(expected) or sorted(actual) != sorted(expected):
        raise ValueError("Formal audit must decide each candidate exactly once")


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
    merge_sha = manifest["merge_sha"]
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
        prepare_bitcoin_slot(slot_dir, source_repo, merge_sha)

        subprocess.run(
            ["git", "clone", "--quiet", str(mirror_dir), str(fm_worktree)],
            check=True,
            capture_output=True,
            text=True,
            timeout=180,
        )

        diff_text = _git(
            slot_dir, "diff", f"{base_sha}..{merge_sha}", timeout=120
        ).stdout
        if len(diff_text) > 180_000:
            diff_text = (
                diff_text[:180_000]
                + "\n... [diff truncated; inspect $BITCOIN_CORE] ...\n"
            )

        if not matched_models:
            diff_u0 = _git(
                slot_dir, "diff", "-U0", f"{base_sha}..{merge_sha}", timeout=120
            ).stdout
            matched_models = match_models_for_diff(fm_worktree, diff_u0)
            if not matched_models:
                changed = [
                    line.strip()
                    for line in _git(
                        slot_dir, "diff", "--name-only", f"{base_sha}..{merge_sha}"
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
            _build_core(
                formal_dir, job_id, manifest.get("formal_shell"), fm_worktree, build_env
            )
            prepare_lean_package_caches(
                formal_dir,
                fm_worktree,
                formal_shell=manifest.get("formal_shell"),
                env=build_env,
                fetch_models=set(matched_models) if matched_models else None,
            )

        ledger = usage.Ledger(formal_dir / "usage.sqlite3")
        req_usage = usage.RequestUsage(
            ledger, f"formal:{repo_id}:{number}:{job_id}", capture=True
        )

        pass1_timeout = int(manifest.get("pass1_timeout", PASS1_TIMEOUT_SECONDS))
        pass1_prompt = build_pass1_prompt(
            number,
            pr_title,
            base_sha,
            merge_sha,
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
            merge_sha=merge_sha,
            number=number,
            pr_title=pr_title,
            pass1_output=pass1["output"],
            model_patch=model_patch,
            model_name=manifest.get("pass2_model", DEFAULT_PASS2_MODEL),
            timeout=int(manifest.get("pass2_timeout", PASS2_TIMEOUT_SECONDS)),
            request_usage=req_usage,
        )

        decisions = pass2["output"].get("decisions") or []
        _validate_audit(pass1["output"]["candidates"], decisions)
        surviving = [
            d.copy()
            for d in decisions
            if d.get("disposition") in {"must_fix", "should_fix"}
        ]
        for finding in surviving:
            path = (finding.get("path") or "").removeprefix("./")
            if path and finding.get("line"):
                finding.update(
                    comments.merge_location(
                        slot_dir, head_sha, merge_sha, path, finding["line"]
                    )
                )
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
            "merge_sha": merge_sha,
            "source_report_id": manifest["source_report_id"],
            "formal_methods_rev": fm_rev,
            "review_urls": manifest.get("review_urls") or {},
            "verification": verification_summary(matched_models, pass1["output"]),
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

        relpath = f"{slug}/report.html"
        queue.complete(
            job_id,
            verdict=verdict,
            report_relpath=relpath,
            matched_models=matched_models,
        )
        write_formal_index(report_dir, queue.recent_completed())
        return trace_data
    except Exception as exc:
        LOGGER.exception("Formal verification job %s failed", job_id)
        queue.fail(job_id, model._safe_error_message(str(exc)))
        write_formal_index(report_dir, queue.recent_completed())
        raise
    finally:
        shutil.rmtree(run_root, ignore_errors=True)
