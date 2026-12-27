"""Zero-LLM formal-methods baseline drift check against Bitcoin Core master."""

import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .. import config
from .queue import DEFAULT_FORMAL_REPO
from .report import enqueue_telegram_notice
from .runner import (
    _git,
    _last_error_line,
    _run_shell_cmd,
    prepare_lean_package_caches,
    sync_formal_repo,
)

LOGGER = logging.getLogger(__name__)


def discover_link_models(formal_repo):
    """Keep the root in each name because TLA+ and Lean models can share names."""
    root = Path(formal_repo)
    return sorted(
        str(script.parent.parent.relative_to(root))
        for pattern in (
            "components/*/link/fuzz_tlac_build.sh",
            "models/*/link/fuzz_tlac_build.sh",
            "lean/*/link/fuzz_build.sh",
        )
        for script in root.glob(pattern)
        if script.is_file()
    )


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
    """Build Core master and all TLA+ and Lean link harnesses."""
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
    discovery_error = None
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
            # The baseline intentionally tests current Core master.
            "ALLOW_CORE_REV_MISMATCH": "1",
            "FUZZ_TLAC_BUILD_ONLY": "1",
            "TLAC_BUILD_JOBS": "6",
            "CCACHE_DIR": str(ccache_dir),
            "CCACHE_MAXSIZE": "25G",
            "NIX_ENFORCE_PURITY": "0",
            "TMPDIR": str(work_tmp_dir),
            "CMAKE_BUILD_PARALLEL_LEVEL": "6",
        }
        try:
            core_res = _run_shell_cmd(
                formal_shell, ["just", "core"], cwd=fm_worktree, env=env, timeout=1200
            )
        except subprocess.TimeoutExpired:
            core_build_error = "just core timed out after 1200s"
        else:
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
                if not checked_models:
                    discovery_error = (
                        "No link harnesses found in components/, models/ or lean/."
                    )
                for model_name in checked_models:
                    if model_name.startswith("lean/"):
                        command = ["bash", f"{model_name}/link/fuzz_build.sh"]
                    else:
                        command = ["bash", "tools/fuzz_tlac.sh", "bfs", model_name]
                    try:
                        res = _run_shell_cmd(
                            formal_shell,
                            command,
                            cwd=fm_worktree,
                            env=env,
                            timeout=900,
                        )
                    except subprocess.TimeoutExpired:
                        failed_models[model_name] = "timed out after 900s"
                        continue
                    if res.returncode != 0:
                        failed_models[model_name] = _last_error_line(
                            res.stderr, res.stdout
                        )
    finally:
        shutil.rmtree(run_root, ignore_errors=True)

    ok = core_build_error is None and not failed_models and discovery_error is None
    signature = json.dumps(
        {
            "core_build": bool(core_build_error),
            "discovery": bool(discovery_error),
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
        if discovery_error:
            lines.append(discovery_error)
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
            f"All {len(checked_models)} formal link harnesses built.",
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
        "discovery_error": discovery_error,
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
