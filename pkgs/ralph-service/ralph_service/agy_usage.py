"""Read Gemini subscription quota from the Antigravity CLI."""

import json
import math
import subprocess
from datetime import UTC, datetime

# Ralph uses agy only for Gemini models, so other model groups are not reported.
_BUCKETS = {
    "gemini-5h": ("5-hour", 18000),
    "gemini-weekly": ("Weekly", 604800),
}


def _reset(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def collect_usage(executable: str) -> dict:
    """Return the Gemini account's quota windows from `agy usage --json`."""
    observed = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    account = {
        "provider": "gemini",
        "status": "unavailable",
        "plan": None,
        "observed_at": None,
        "windows": [],
    }
    try:
        result = subprocess.run(
            [executable, "usage", "--json"],
            capture_output=True,
            timeout=60,
            check=True,
        )
        groups = json.loads(result.stdout)["command"]["data"]["groups"]
        buckets = [bucket for group in groups for bucket in group["buckets"]]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return account
    for bucket in buckets:
        if not isinstance(bucket, dict) or bucket.get("id") not in _BUCKETS:
            continue
        remaining = bucket.get("remaining_fraction")
        if (
            not isinstance(remaining, (int, float))
            or isinstance(remaining, bool)
            or not math.isfinite(remaining)
        ):
            continue
        name, duration = _BUCKETS[bucket["id"]]
        account["windows"].append(
            {
                "name": name,
                "used_percent": (1 - min(max(remaining, 0), 1)) * 100,
                "resets_at": _reset(bucket.get("reset_time")),
                "window_seconds": duration,
            }
        )
    if account["windows"]:
        account["status"] = "ok"
        account["observed_at"] = observed
    return account
