"""Standalone CLI for publishing production Ralph statistics and PR history."""

import argparse
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from . import agy_usage, config, history, proxy_usage, stats, stats_cache, stats_page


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
    parser.add_argument("--agy-executable")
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
        if args.agy_executable:
            subscriptions = summary["subscriptions"]
            gemini = agy_usage.collect_usage(args.agy_executable)
            subscriptions["accounts"].append(gemini)
            # The proxy timestamp predates the separate Gemini observation.
            subscriptions["checked_at"] = (
                datetime.now(UTC).isoformat().replace("+00:00", "Z")
            )
            statuses = [gemini["status"]]
            if subscriptions["status"] != "not_configured":
                statuses.append(subscriptions["status"])
            if all(status == "ok" for status in statuses):
                subscriptions["status"] = "ok"
            elif any(status in ("ok", "partial") for status in statuses):
                subscriptions["status"] = "partial"
            else:
                subscriptions["status"] = "unavailable"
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
        _save_subscriptions_snapshot(
            args.state_dir / "stats" / "subscriptions.json",
            summary["subscriptions"],
        )
    return 0


def _save_subscriptions_snapshot(path, subscriptions):
    """Atomically persist the latest subscription quota snapshot for the model router."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(subscriptions, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main(argv=None):
    parser = add_arguments(argparse.ArgumentParser(description=__doc__))
    return run(parser.parse_args(argv), parser)
