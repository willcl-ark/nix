#!/usr/bin/env python3
"""Entrypoint for Ralph formal verification coordinator and worker units."""

import argparse
import logging
import os
from pathlib import Path

from ralph_service import formal


def main():
    logging.basicConfig(
        level=os.environ.get("RALPH_LOG_LEVEL", "INFO"),
        format="%(levelname)s %(message)s",
    )
    parser = argparse.ArgumentParser(description="Ralph formal verification service")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run a single formal verification manifest")
    run_p.add_argument("manifest", type=Path)

    daemon_p = sub.add_parser("daemon", help="Run the 1-worker formal coordinator")
    daemon_p.add_argument("--state-dir", type=Path, required=True)
    daemon_p.add_argument("--report-dir", type=Path, required=True)
    daemon_p.add_argument("--repositories", type=Path, required=True)
    daemon_p.add_argument("--openai-key-file", type=Path, required=True)
    daemon_p.add_argument("--openai-api-base", required=True)
    daemon_p.add_argument("--agy-executable", required=True)
    daemon_p.add_argument("--formal-shell", default=None)
    daemon_p.add_argument("--formal-executable", required=True)
    daemon_p.add_argument("--formal-repo-url", default=formal.DEFAULT_FORMAL_REPO)
    daemon_p.add_argument("--formal-repo-token-file", type=Path, default=None)
    daemon_p.add_argument("--repository", default="core")
    daemon_p.add_argument("--pass1-model", default=formal.DEFAULT_PASS1_MODEL)
    daemon_p.add_argument("--pass2-model", default=formal.DEFAULT_PASS2_MODEL)
    daemon_p.add_argument("--report-base-url", default="")
    daemon_p.add_argument("--review-report-base-url", default="")
    daemon_p.add_argument("--archive-base-url", default="")
    daemon_p.add_argument("--no-auto-enqueue", action="store_true")
    daemon_p.add_argument("--inline", action="store_true")

    base_p = sub.add_parser(
        "baseline-check",
        help="Check formal-methods link harnesses and DoS manifest against Core master",
    )
    base_p.add_argument("--state-dir", type=Path, required=True)
    base_p.add_argument("--repositories", type=Path, required=True)
    base_p.add_argument("--repository", default="core")
    base_p.add_argument("--formal-shell", default=None)
    base_p.add_argument("--formal-repo-url", default=formal.DEFAULT_FORMAL_REPO)
    base_p.add_argument("--formal-repo-token-file", type=Path, default=None)
    base_p.add_argument("--always-notify", action="store_true")

    args = parser.parse_args()
    if args.command == "run":
        formal.run_manifest(args.manifest)
    elif args.command == "baseline-check":
        formal.run_baseline_check(
            state_dir=args.state_dir,
            repositories_file=args.repositories,
            target_repo_id=args.repository,
            formal_shell=args.formal_shell,
            formal_repo_url=args.formal_repo_url,
            formal_repo_token_file=args.formal_repo_token_file,
            always_notify=args.always_notify,
        )
    else:
        formal.run_coordinator(
            state_dir=args.state_dir,
            report_dir=args.report_dir,
            repositories_file=args.repositories,
            openai_key_file=args.openai_key_file,
            openai_api_base=args.openai_api_base,
            agy_executable=args.agy_executable,
            formal_shell=args.formal_shell,
            formal_executable=args.formal_executable,
            formal_repo_url=args.formal_repo_url,
            formal_repo_token_file=args.formal_repo_token_file,
            target_repo_id=args.repository,
            pass1_model=args.pass1_model,
            pass2_model=args.pass2_model,
            report_base_url=args.report_base_url,
            review_report_base_url=args.review_report_base_url,
            archive_base_url=args.archive_base_url,
            auto_enqueue=not args.no_auto_enqueue,
            use_systemd=not args.inline,
        )


if __name__ == "__main__":
    main()
