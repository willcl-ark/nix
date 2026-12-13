"""Standalone CLI for publishing production Ralph statistics and PR history."""

import argparse
from pathlib import Path

from . import config, history, proxy_usage, stats, stats_cache, stats_page


def add_arguments(parser):
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--report-dir", type=Path, required=True)
    parser.add_argument("--repository-url")
    parser.add_argument("--repositories", type=Path)
    parser.add_argument("--report-base-url", required=True)
    parser.add_argument("--archive-base-url", required=True)
    parser.add_argument(
        "--full", action="store_true", help="rebuild all cached statistics and history"
    )
    parser.add_argument("--proxy-management-url")
    parser.add_argument("--proxy-management-key-file", type=Path)
    return parser


def run(args, parser):
    if bool(args.proxy_management_url) != bool(args.proxy_management_key_file):
        parser.error("proxy management URL and key file must be supplied together")
    with stats_cache.Cache(args.state_dir / "stats", full=args.full) as cache:
        summary = stats.collect_stats(
            args.state_dir,
            args.report_dir,
            cache=cache,
            repositories=config.load_repositories(args.repositories)
            if args.repositories
            else None,
        )
        if args.proxy_management_url:
            try:
                key = args.proxy_management_key_file.read_text().strip()
                summary["subscriptions"] = proxy_usage.collect_usage(
                    args.proxy_management_url, key
                )
            except OSError:
                summary["subscriptions"] = {
                    "checked_at": summary["generated_at"],
                    "status": "unavailable",
                    "accounts": [],
                }
        else:
            summary["subscriptions"] = {"status": "not_configured", "accounts": []}
        history.save_history(
            args.report_dir,
            cache_dir=cache.directory,
            full=cache.full,
            report_base_url=args.report_base_url,
            archive_base_url=args.archive_base_url,
        )
        stats_page.save_stats(
            args.report_dir / "stats",
            summary,
            args.repository_url,
            args.report_base_url,
            archive_base_url=args.archive_base_url,
        )
    return 0


def main(argv=None):
    parser = add_arguments(argparse.ArgumentParser(description=__doc__))
    return run(parser.parse_args(argv), parser)
