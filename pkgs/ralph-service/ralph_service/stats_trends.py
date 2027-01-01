"""Time series, usage trends, commit-day bucketing, and distributions."""

import math
import os
import re
import subprocess
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

from . import config
from .stats_usage import _add_request, _new_provider_totals, _utc_day


SHA = re.compile(r"[0-9a-fA-F]{40}")


def _time_series_summary(state_dir, review_records, addressed_findings):
    series = defaultdict(
        lambda: {
            "reviews": 0,
            "verified_reviews": 0,
            "findings": 0,
            "addressed": 0,
            "verified_unknown": False,
            "findings_unknown": False,
        }
    )
    review_undated = 0
    for record in review_records:
        period = record["day"]
        if period is None:
            review_undated += 1
            continue
        series[period]["reviews"] += 1
        if record["verified"] is None:
            series[period]["verified_unknown"] = True
        elif record["verified"]:
            series[period]["verified_reviews"] += 1
        if record["published_findings"] is None:
            series[period]["findings_unknown"] = True
        else:
            series[period]["findings"] += record["published_findings"]

    addressed_counts, addressed_undated = _addressed_day_counts(
        state_dir, addressed_findings
    )
    for period, count in addressed_counts.items():
        series[period]["addressed"] += count

    return [
        {
            "period": period,
            **{
                key: value
                for key, value in series[period].items()
                if not key.endswith("_unknown")
            },
            **(
                {"verified_reviews": None} if series[period]["verified_unknown"] else {}
            ),
            **({"findings": None} if series[period]["findings_unknown"] else {}),
        }
        for period in _day_range(series)
    ], {"reviews": review_undated, **addressed_undated}


def _day_range(series):
    if not series:
        return []
    start = datetime.fromisoformat(min(series)).date()
    end = datetime.fromisoformat(max(series)).date()
    return [
        (start + timedelta(days=offset)).isoformat()
        for offset in range((end - start).days + 1)
    ]


def _review_day(row, result):
    # Publication retries can finish on a later day than the review.
    value = (result.get("run") or {}).get("review_completed_at")
    if isinstance(value, str):
        try:
            completed = datetime.fromisoformat(value)
            if completed.tzinfo is not None:
                return completed.astimezone(timezone.utc).date().isoformat()
        except (OverflowError, ValueError):
            pass
    return _utc_day(row.get("completed_at"))


def _addressed_day_counts(state_dir, findings):
    eligible = [
        item
        for item in findings
        if item["status"] in {"addressed", "partially_addressed"}
    ]
    days = {}
    for repository_id in {item.get("repository_id", "core") for item in eligible}:
        directory = config.RepositoryPaths(state_dir, repository_id).followup_state_dir(
            state_dir / "followup"
        )
        found = _commit_days(
            directory / "checkout" / ".git",
            {
                item.get("new_head")
                for item in eligible
                if item.get("repository_id", "core") == repository_id
            },
        )
        days.update({(repository_id, head): period for head, period in found.items()})
    counts = Counter()
    undated = 0
    for item in eligible:
        period = days.get((item.get("repository_id", "core"), item.get("new_head")))
        if period is None:
            undated += 1
        else:
            counts[period] += 1
    return counts, {"addressed": undated, "addressed_missing_commit": undated}


def _commit_days(git_dir, heads):
    heads = sorted(
        {
            head.lower()
            for head in heads
            if isinstance(head, str) and SHA.fullmatch(head)
        }
    )
    if not heads or not git_dir.exists():
        return {}
    env = os.environ.copy()
    env["GIT_NO_LAZY_FETCH"] = "1"
    try:
        completed = subprocess.run(
            ["git", f"--git-dir={git_dir}", "cat-file", "--batch"],
            input="".join(f"{head}^{{commit}}\n" for head in heads).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}

    days = {}
    offset = 0
    output = completed.stdout
    for head in heads:
        line_end = output.find(b"\n", offset)
        if line_end < 0:
            break
        header = output[offset:line_end].decode(errors="replace").split()
        offset = line_end + 1
        if len(header) == 2 and header[1] == "missing":
            continue
        if len(header) != 3 or header[1] != "commit":
            break
        try:
            size = int(header[2])
        except ValueError:
            break
        content = output[offset : offset + size]
        offset += size
        if offset < len(output) and output[offset : offset + 1] == b"\n":
            offset += 1
        timestamp = _committer_timestamp(content)
        if timestamp is not None:
            days[head] = datetime.fromtimestamp(timestamp, timezone.utc).strftime(
                "%Y-%m-%d"
            )
    return days


def _committer_timestamp(commit):
    for line in commit.splitlines():
        if not line.startswith(b"committer "):
            continue
        parts = line.rsplit(b" ", 2)
        if len(parts) != 3:
            return None
        try:
            return int(parts[1])
        except ValueError:
            return None
    return None


def _activity_totals(record):
    record = record or _new_provider_totals()
    return {
        key: record[key]
        for key in (
            "request_count",
            "unknown_usage_count",
        )
    }


def _activity_periods(records, periods):
    if not records:
        return []
    first = min(records)
    return [
        {"period": period, **_activity_totals(records.get(period))}
        for period in periods
        if period >= first
    ]


def _usage_trends(requests, now):
    by_day = defaultdict(_new_provider_totals)
    by_week = defaultdict(_new_provider_totals)
    by_month = defaultdict(_new_provider_totals)
    undated = _new_provider_totals()
    for request in requests:
        _add_request(by_month[request["month"]], request)
        if request["day"] is None:
            _add_request(undated, request)
            continue
        day = date.fromisoformat(request["day"])
        monday = day - timedelta(days=day.weekday())
        _add_request(by_day[day.isoformat()], request)
        _add_request(by_week[monday.isoformat()], request)

    today = now.date()
    monday = today - timedelta(days=today.weekday())
    days = _activity_periods(
        by_day,
        [(today - timedelta(days=offset)).isoformat() for offset in range(89, -1, -1)],
    )
    current_month = now.strftime("%Y-%m")
    return {
        "timezone": "UTC",
        "week_start": "Monday",
        "current_day": days[-1] if days else None,
        "current_week": {
            "period": monday.isoformat(),
            **_activity_totals(by_week.get(monday.isoformat())),
        },
        "current_month": {
            "period": current_month,
            **_activity_totals(by_month.get(current_month)),
        },
        "days": days,
        "undated": _activity_totals(undated),
    }


def _distribution(values):
    if not values:
        return {"count": 0, "median": None, "p90": None, "max": None}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "median": _median(ordered),
        "p90": ordered[max(0, math.ceil(len(ordered) * 0.9) - 1)],
        "max": ordered[-1],
    }


def _median(ordered):
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2
