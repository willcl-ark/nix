"""Compare approved PR Ralph code and data with its merge base."""

import argparse
import html
import json
import os
import re
import subprocess
import sys
from types import SimpleNamespace
import urllib.request
import uuid
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from ralph import engine, trace, usage as usage_tracking
from ralph.final_comment import load_format
from ralph.repository import git_command, git_environment

from . import config, evaluate

MAX_FILE_BYTES = 1_000_000
MAX_DATA_BYTES = 8_000_000
SIDE_ROOTS = (
    "pkgs/ralph/ralph",
    "pkgs/ralph/agents",
)
SERVICE_ROOT = Path(__file__).resolve().parent.parent
# Two reviews plus metadata must fit GitHub's 1 MiB job-summary limit.
MAX_SUMMARY_REVIEW_BYTES = 400_000


def _git(repository, *args):
    return subprocess.run(
        git_command(repository, *args),
        check=True,
        capture_output=True,
        timeout=300,
        env=git_environment(),
    ).stdout


def _proxy_url(value):
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.endswith("/v1")
    ):
        raise ValueError(
            "Proxy URL must be HTTPS and end in /v1 without credentials or query"
        )
    return value.rstrip("/")


def _pull_request(repository, number):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ralph-ci"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repository}/pulls/{number}", headers=headers
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("GitHub PR metadata is too large")
    return json.loads(data)


def _validate_pull(pull, repository, number, head_sha):
    if (
        pull.get("number") != number
        or pull.get("state") != "open"
        or (pull.get("base") or {}).get("repo", {}).get("full_name", "").lower()
        != repository.lower()
    ):
        raise ValueError(
            "Comparison requires an open PR in the configured GitHub repository"
        )
    if (pull.get("head") or {}).get("sha") != head_sha:
        raise ValueError("Approved HEAD SHA does not match the open PR")


def _export_side(repository, commit, destination):
    """Export one commit's pkgs/ralph package and agent data as regular Git blobs."""
    entries = _git(
        repository, "ls-tree", "-rz", "--long", "--full-tree", commit, "--", *SIDE_ROOTS
    )
    total = 0
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        metadata, raw_path = entry.split(b"\t", 1)
        mode, kind, object_id, size = metadata.split()
        path = PurePosixPath(raw_path.decode("utf-8"))
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("Candidate data path escapes its directory")
        if path.parent == PurePosixPath("pkgs/ralph/ralph/final_comment"):
            relative = path.relative_to("pkgs/ralph")
            selected = path.suffix == ".py" or (
                path.suffix == ".md" and path.name != "README.md"
            )
        elif path.is_relative_to(SIDE_ROOTS[0]):
            relative = path.relative_to("pkgs/ralph")
            selected = path.suffix == ".py"
        elif path.is_relative_to(SIDE_ROOTS[1]):
            relative = path.relative_to("pkgs/ralph")
            selected = path.suffix in {".toml", ".md"}
        else:
            continue
        if not selected:
            continue
        if mode not in {b"100644", b"100755"} or kind != b"blob":
            raise ValueError(f"Candidate file must be a regular Git blob: {path}")
        length = int(size)
        total += length
        if length > MAX_FILE_BYTES or total > MAX_DATA_BYTES:
            raise ValueError(f"Candidate data exceeds the size limit: {path}")
        content = _git(repository, "cat-file", "blob", object_id.decode("ascii"))
        if len(content) != length:
            raise ValueError(f"Candidate blob size changed: {path}")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with target.open("xb") as output:
            output.write(content)
    for required in ("ralph/__init__.py", "ralph/final_comment/__init__.py"):
        if not (destination / required).is_file():
            raise ValueError(f"Candidate commit is missing pkgs/ralph/{required}")


def _side_env(side_dir):
    """Put the exported side's pkgs/ralph ahead of ralph-service, excluding master's."""
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = f"{side_dir.resolve()}{os.pathsep}{SERVICE_ROOT}"
    return env


def _load_side(work, side_dir, proxy_url):
    state_dir = evaluate.private_dir(work / "state")
    result_path = state_dir / f"prepare-{side_dir.name}.json"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ralph_service.ci_compare",
            "_prepare-side",
            "--side-dir",
            str(side_dir),
            "--proxy-url",
            proxy_url,
            "--result-file",
            str(result_path),
        ],
        cwd=str(work),
        env=_side_env(side_dir),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise ValueError(f"Failed to configure {side_dir.name} Ralph package: {detail}")
    return json.loads(result_path.read_text(encoding="utf-8"))


def _prepare_side(args):
    side_dir = args.side_dir.resolve()
    proxy_url = _proxy_url(args.proxy_url)
    loaded = engine.load(
        "current",
        {
            "agents_dir": side_dir / "agents",
            "comment_format": load_format(side_dir / "ralph/final_comment"),
            "openai_api_base": proxy_url,
            "archaeology": True,
        },
    )
    evaluate.write_private_json(args.result_file, loaded.identity)
    return 0


def _run_side(args):
    work = args.work_dir.resolve()
    side = args.side
    prepared = json.loads((work / "prepared.json").read_text())
    proxy_url = _proxy_url(prepared["proxy_url"])
    selected = engine.load(
        "current",
        {**prepared["engines"][side]["config"], "openai_api_base": proxy_url},
    )
    api_key = evaluate.read_secret(args.openai_key_file, "OpenAI key")
    ledger = usage_tracking.Ledger(work / "state" / "usage.sqlite3")
    artifact_path = evaluate.run_case(
        work / prepared["case"],
        api_key,
        args.output_dir,
        ledger,
        engine_name="current",
        engine_config=selected.config,
    )
    evaluate.write_private_json(
        args.result_file,
        {"artifact": str(artifact_path), "engine": selected.identity},
    )
    return 0


def prepare(args):
    repository = args.repository_dir.resolve()
    work = args.work_dir
    if not work.is_absolute() or work.resolve().is_relative_to(repository):
        raise ValueError(
            "Work directory must be absolute and outside the trusted checkout"
        )
    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", args.github_repository
    ):
        raise ValueError("GitHub repository must be owner/repo")
    if not re.fullmatch(r"[0-9a-f]{40}", args.head_sha):
        raise ValueError("HEAD SHA must be a full 40-character lowercase Git SHA")
    if args.pull_request < 1 or args.bitcoin_pr < 1:
        raise ValueError("PR numbers must be positive")
    proxy_url = _proxy_url(args.proxy_url)
    if (
        Path(
            _git(repository, "rev-parse", "--show-toplevel").decode().strip()
        ).resolve()
        != repository
    ):
        raise ValueError("Repository directory must be the trusted checkout root")
    runtime_sha = _git(repository, "rev-parse", "HEAD").decode().strip()
    _validate_pull(
        _pull_request(args.github_repository, args.pull_request),
        args.github_repository,
        args.pull_request,
        args.head_sha,
    )
    work.mkdir(parents=True, mode=0o700)
    work = work.resolve()
    candidate_ref = f"refs/ralph-ci/{args.pull_request}/{uuid.uuid4().hex}"
    try:
        _git(
            repository,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            f"https://github.com/{args.github_repository}.git",
            f"+refs/pull/{args.pull_request}/head:{candidate_ref}",
        )
        fetched = _git(repository, "rev-parse", candidate_ref).decode().strip()
        if fetched != args.head_sha:
            raise ValueError("Fetched PR HEAD differs from the approved SHA")
        base_sha = _git(repository, "merge-base", runtime_sha, fetched).decode().strip()
        resolved = {}
        for side, commit in (("base", base_sha), ("head", fetched)):
            directory = work / "data" / side
            _export_side(repository, commit, directory)
            resolved[side] = _load_side(work, directory, proxy_url)
    finally:
        _git(repository, "update-ref", "-d", candidate_ref)

    bot = config.BotConfig(
        "https://github.com/bitcoin/bitcoin.git",
        "bitcoin/bitcoin",
        "https://api.github.com/repos/bitcoin/bitcoin",
        repository_url="https://github.com/bitcoin/bitcoin",
        github_repository="bitcoin/bitcoin",
    )
    case = evaluate.capture_case(
        None,
        work / "state" / "evaluation-checkout",
        work / "cases",
        args.bitcoin_pr,
        bot,
        SimpleNamespace(identity=resolved["base"], config=resolved["base"]["config"]),
        state_dir=work / "state",
    )
    frozen = json.loads(case.read_text())
    prepared = {
        "schema_version": 1,
        "github_repository": args.github_repository,
        "pull_request": args.pull_request,
        "runtime_sha": runtime_sha,
        "base_sha": base_sha,
        "head_sha": fetched,
        "bitcoin_pr": args.bitcoin_pr,
        "proxy_url": proxy_url,
        "case": str(case.relative_to(work)),
        "case_id": frozen["case_id"],
        "case_sha256": frozen["manifest_sha256"],
        "engines": resolved,
    }
    evaluate.write_private_json(work / "prepared.json", prepared)
    print(work / "prepared.json")
    return 0


def render_summary(summary, artifacts):
    """Render saved results without running models or fetching review evidence."""
    values = {}
    partial_usage = []
    incomplete_coverage = []
    for side, artifact in artifacts.items():
        metrics = trace.result_metrics(artifact) or {}
        findings = trace.findings_export(artifact)
        coverage = (trace.current_diagnostics(artifact).get("coverage") or {}).get(
            "status"
        )
        if coverage in {"partial", "failed"}:
            incomplete_coverage.append(side.upper())
        if metrics.get("unknown_usage_count"):
            partial_usage.append(side.upper())
        wall = evaluate._iso_seconds(
            artifact.get("started_at"), artifact.get("finished_at")
        )
        elapsed = None
        if wall is not None:
            minutes, seconds = divmod(round(wall), 60)
            elapsed = f"{minutes}m {seconds:02}s"
        sha = summary["sides"][side]["source_sha"]
        values[side] = {
            "Ralph commit": f"[`{sha[:7]}`](https://github.com/{summary['github_repository']}/commit/{sha})",
            "Review status": summary["sides"][side]["status"],
            "Coverage": coverage,
            "Verified findings": None if findings is None else len(findings),
            "Elapsed": elapsed,
            "Model calls": metrics.get("model_turns"),
            "Tool calls": metrics.get("tool_calls"),
            "Input tokens reported": metrics.get("total_input_tokens"),
            "Output tokens reported": metrics.get("total_output_tokens"),
        }
    rows = [
        "# Ralph agent comparison",
        "",
        f"Ralph PR: {summary['github_repository']}#{summary['pull_request']}",
        f"Review case: bitcoin/bitcoin#{summary['bitcoin_pr']}",
        "",
    ]
    if incomplete_coverage:
        rows.extend(
            [
                f"**Incomplete coverage: {', '.join(incomplete_coverage)}.** "
                "Read the review limitations below.",
                "",
            ]
        )
    rows.extend(["| Metric | BASE | HEAD |", "| --- | --- | --- |"])
    for metric in values["base"]:
        cells = [metric]
        for side in ("base", "head"):
            value = values[side][metric]
            cells.append(
                "Unavailable"
                if value is None
                else f"{value:,}"
                if isinstance(value, int)
                else value
            )
        rows.append("| " + " | ".join(cells) + " |")
    rows.extend(["", "Finding counts do not measure review quality.", ""])
    if partial_usage:
        rows.extend(
            [
                f"{', '.join(partial_usage)} token totals omit calls with unavailable usage.",
                "",
            ]
        )
    for side in ("base", "head"):
        artifact = artifacts[side]
        content = artifact.get("content") or "No rendered review was produced."
        if error := artifact.get("error"):
            content += (
                "\n\n<pre>"
                + html.escape(
                    f"{error.get('type', 'Error')}: {error.get('message', '')}"[:2000]
                )
                + "</pre>"
            )
        if len(content.encode()) > MAX_SUMMARY_REVIEW_BYTES:
            content = (
                "This review exceeds the job-summary size allowance. "
                f"Read `{side}/review.md` in the comparison artifact."
            )
        rows.extend(
            [
                "<details>",
                f"<summary>{side.upper()} review</summary>",
                "",
                content,
                "",
                "</details>",
                "",
            ]
        )
    rows.extend(
        [
            "Full Markdown reviews and JSON results are in the downloadable comparison artifact.",
            "",
            "<details>",
            "<summary>Run details</summary>",
            "",
            f"Runtime: `{summary['runtime_sha']}`",
            f"Base code: `{summary['sides']['base']['engine']['code_sha256'][:12]}`",
            f"Head code: `{summary['sides']['head']['engine']['code_sha256'][:12]}`",
            f"Frozen case: `{summary['case_id']}`",
            "",
            "</details>",
        ]
    )
    return "\n".join(rows) + "\n"


def _execute_side(work, side, key_path, directory):
    side_dir = (work / "data" / side).resolve()
    if not side_dir.is_relative_to(work.resolve()) or not side_dir.is_dir():
        raise ValueError(f"Prepared {side} Ralph package is missing")
    state_dir = evaluate.private_dir(work / "state")
    result_path = state_dir / f"run-{side}.json"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ralph_service.ci_compare",
            "_run-side",
            "--work-dir",
            str(work),
            "--side",
            side,
            "--openai-key-file",
            str(key_path),
            "--output-dir",
            str(directory),
            "--result-file",
            str(result_path),
        ],
        cwd=str(work),
        env=_side_env(side_dir),
        capture_output=True,
        text=True,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip() or (
            f"exited with status {result.returncode}"
        )
        raise RuntimeError(detail)
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    return Path(payload["artifact"]), payload["engine"]


def _all_stages_failed(artifact):
    stages = trace.current_diagnostics(artifact).get("stages")
    if not isinstance(stages, dict) or not stages:
        return False
    statuses = [
        stage.get("status")
        for stage in stages.values()
        if isinstance(stage, dict) and stage.get("status") != "skipped"
    ]
    return bool(statuses) and all(status != "completed" for status in statuses)


def run(args):
    work = args.work_dir
    if not work.is_absolute():
        raise ValueError("Work directory must be absolute")
    prepared = json.loads((work / "prepared.json").read_text())
    if prepared["schema_version"] != 1:
        raise ValueError("Unsupported prepared comparison schema")
    _proxy_url(prepared["proxy_url"])
    results = work / "results"
    key_path = args.openai_key_file.resolve()
    if key_path.is_relative_to(results.resolve()) or key_path.is_relative_to(
        (work / "cases").resolve()
    ):
        raise ValueError("Model key must stay outside results and captured cases")
    # Refuse a second invocation rather than accidentally buying duplicate reviews.
    results.mkdir(mode=0o700)
    api_key = evaluate.read_secret(args.openai_key_file, "OpenAI key")
    summary = {
        key: value
        for key, value in prepared.items()
        if key not in {"engines", "case", "proxy_url"}
    }
    summary["sides"] = {}
    artifacts = {}
    for side in ("base", "head"):
        directory = evaluate.private_dir(results / side)
        identity = prepared["engines"][side]
        try:
            artifact_path, identity = _execute_side(work, side, key_path, directory)
            artifact = json.loads(artifact_path.read_text())
        except Exception as error:  # noqa: BLE001 - HEAD must still run if BASE fails.
            artifact = {
                "engine": identity,
                "run": {"status": "failed"},
                "error": {
                    "type": type(error).__name__,
                    "message": str(error).replace(api_key, "[redacted]"),
                },
            }
            artifact_path = directory / "failure.json"
            evaluate.write_private_json(artifact_path, artifact)
        (directory / "review.md").write_text(artifact.get("content") or "")
        artifacts[side] = artifact
        summary["sides"][side] = {
            "status": artifact["run"]["status"],
            "source_sha": prepared[f"{side}_sha"],
            "engine": {
                key: identity[key] for key in ("name", "code_sha256", "config_sha256")
            },
            "artifact": str(artifact_path.relative_to(results)),
            "markdown": f"{side}/review.md",
            "evaluation": evaluate.summarize_runs([artifact_path]),
        }
    evaluate.write_private_json(results / "summary.json", summary)
    (results / "summary.md").write_text(render_summary(summary, artifacts))
    print(results / "summary.md")
    return int(
        any(
            result["status"] != "completed" or _all_stages_failed(artifacts[side])
            for side, result in summary["sides"].items()
        )
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser(
        "prepare", help="Validate and capture without model credentials"
    )
    capture.add_argument("--repository-dir", type=Path, required=True)
    capture.add_argument("--pull-request", type=int, required=True)
    capture.add_argument("--head-sha", required=True)
    capture.add_argument("--github-repository", required=True)
    capture.add_argument("--bitcoin-pr", type=int, required=True)
    capture.add_argument("--proxy-url", required=True)
    replay = commands.add_parser(
        "run", help="Run each prepared side with its exported pkgs/ralph package"
    )
    replay.add_argument("--openai-key-file", type=Path, required=True)
    for command in (capture, replay):
        command.add_argument("--work-dir", type=Path, required=True)
    prepare_side = commands.add_parser("_prepare-side")
    prepare_side.add_argument("--side-dir", type=Path, required=True)
    prepare_side.add_argument("--proxy-url", required=True)
    prepare_side.add_argument("--result-file", type=Path, required=True)
    run_side = commands.add_parser("_run-side")
    run_side.add_argument("--work-dir", type=Path, required=True)
    run_side.add_argument("--side", choices=("base", "head"), required=True)
    run_side.add_argument("--openai-key-file", type=Path, required=True)
    run_side.add_argument("--output-dir", type=Path, required=True)
    run_side.add_argument("--result-file", type=Path, required=True)
    args = parser.parse_args(argv)
    handlers = {
        "prepare": prepare,
        "run": run,
        "_prepare-side": _prepare_side,
        "_run-side": _run_side,
    }
    try:
        return handlers[args.command](args)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
        print(f"ralph-ci: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
