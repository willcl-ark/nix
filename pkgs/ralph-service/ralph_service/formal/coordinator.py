"""Single-worker coordinator dispatching formal verification attempts."""

import json
import logging
import os
import signal
import subprocess
import time
import uuid
from pathlib import Path

from .. import config, job_units
from .queue import (
    DEFAULT_FORMAL_REPO,
    DEFAULT_PASS1_MODEL,
    DEFAULT_PASS2_MODEL,
    FormalQueue,
    _poll_completed_reviews,
    _poll_manual_requests,
    cleanup_finished_attempts,
    cleanup_orphaned_runs,
    reconcile_running_jobs,
)
from .report import (
    _notify_finished_job,
    _publish_formal_finished,
    _publish_formal_pending,
)
from .runner import run_manifest, sync_formal_repo

LOGGER = logging.getLogger(__name__)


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
    review_report_base_url="",
    archive_base_url="",
    auto_enqueue=True,
    use_systemd=True,
    poll_interval=15.0,
):
    """Single-worker coordinator that queues and dispatches formal jobs."""
    state_dir = Path(state_dir)
    review_urls = {
        "report_base_url": review_report_base_url,
        "archive_base_url": archive_base_url,
    }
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
                    repositories,
                    finished,
                    report_dir,
                    report_base_url,
                    review_urls=review_urls,
                    state_dir=state_dir,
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
                _publish_formal_pending(
                    repositories,
                    queued_job,
                    report_dir,
                    review_urls=review_urls,
                    state_dir=state_dir,
                )
                for superseded in queue.superseded(
                    queued_job["repo_id"], queued_job["number"]
                ):
                    _publish_formal_finished(
                        repositories,
                        superseded,
                        report_dir,
                        report_base_url,
                        review_urls=review_urls,
                        state_dir=state_dir,
                    )
            if adopted_jobs:
                reconcile_running_jobs(formal_dir, queue, use_systemd=use_systemd)
                for job_id in list(adopted_jobs):
                    finished = queue.get(job_id)
                    if finished is None or finished["status"] in {"complete", "failed"}:
                        adopted_jobs.discard(job_id)
                        if finished is not None:
                            _publish_formal_finished(
                                repositories,
                                finished,
                                report_dir,
                                report_base_url,
                                review_urls=review_urls,
                                state_dir=state_dir,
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
                attempt_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                manifest_data = {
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
                        str(formal_repo_token_file) if formal_repo_token_file else None
                    ),
                    "bitcoin_source_repo": source_repo,
                    "openai_key_file": str(openai_key_file),
                    "openai_api_base": openai_api_base,
                    "agy_executable": str(agy_executable),
                    "formal_shell": str(formal_shell) if formal_shell else None,
                    "pass1_model": pass1_model,
                    "pass2_model": pass2_model,
                }
                if use_systemd:
                    for index, package in enumerate(
                        sorted(job_units.store_paths(manifest_data))
                    ):
                        subprocess.run(
                            [
                                "nix-store",
                                "--realise",
                                package,
                                "--add-root",
                                str(attempt_dir / f"root-{index}"),
                                "--indirect",
                            ],
                            check=True,
                            capture_output=True,
                            text=True,
                            timeout=3,
                        )
                manifest_path = attempt_dir / "manifest.json"
                temporary = attempt_dir / "manifest.tmp"
                with temporary.open("w", encoding="utf-8") as stream:
                    os.chmod(temporary, 0o600)
                    json.dump(manifest_data, stream, indent=2)
                    stream.flush()
                    os.fsync(stream.fileno())
                temporary.replace(manifest_path)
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
                        repositories,
                        finished,
                        report_dir,
                        report_base_url,
                        review_urls=review_urls,
                        state_dir=state_dir,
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
