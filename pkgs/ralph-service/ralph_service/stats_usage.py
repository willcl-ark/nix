"""Ledger reading and request/provider/model/month usage aggregation."""

import json
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone

from . import db as db_util
from .stats_cache import TOKEN_FIELDS


REVIEW_ID_PREFIX = "pr:"


def _connect_readonly(path):
    return db_util.connect_ro(path)


def _ledger_rows(state_dir):
    rows, missing = _provider_ledger_rows("openai", state_dir / "usage.sqlite3")
    return rows, {"openai": missing}


def _provider_ledger_rows(provider, path):
    if not path.exists():
        return [], True
    with closing(_connect_readonly(path)) as db:
        return [
            _ledger_record(provider, row)
            for row in db.execute("SELECT * FROM requests ORDER BY rowid")
        ], False


def _ledger_usage(provider, path, cache):
    if not path.exists():
        return [], True
    return cache.usage(path, lambda row: _ledger_record(provider, row)), False


def _ledger_record(provider, row):
    """Describe one request with the fields that usage rows group and add up."""
    usage = _parse_json(row["usage_json"])
    tokens, usage_unknown, usage_incomplete = _usage_metrics(usage)
    parsed = _parse_review_id(row["review_id"])
    model = _normalize_model(row["model"] or "unknown")
    if provider == "openai" and model.startswith("claude-"):
        provider = "claude"
    elif provider == "openai" and model.startswith("gemini-"):
        provider = "gemini"
    # agy reports uncached input separately from cache reads. Normalize the
    # raw ledger here so that historical runs use the same units as new ones.
    cached = tokens["cached"]
    if cached is not None:
        if tokens["input"] is None:
            tokens["cached"] = None
        elif provider == "gemini":
            tokens["input"] += cached
        elif cached > tokens["input"]:
            tokens["cached"] = None
            usage_incomplete = True
    searches = usage.get("web_search_calls") if isinstance(usage, dict) else None
    # A duplicate attempt counts as a request, but its usage was already counted.
    counted = row["status"] != "duplicate"
    if not counted:
        tokens = dict.fromkeys(TOKEN_FIELDS)
        searches = None
    times = (row["requested_at"], row["completed_at"])
    timed = row["status"] == "completed" and all(
        isinstance(time, (int, float)) for time in times
    )
    return {
        "provider": provider,
        "repository_id": _review_repository(row["review_id"]),
        "review_id": row["review_id"],
        "number": parsed[0],
        "job_id": parsed[1],
        "generation": parsed[2],
        "stage": row["stage"] or "unknown",
        "model": model,
        "month": row["month"] or "unknown",
        "day": _utc_day(row["requested_at"]),
        "requested_at": row["requested_at"],
        "completed_at": row["completed_at"],
        "status": row["status"] or "unknown",
        "http_status": row["http_status"] if counted else None,
        "requests": 1,
        "unknown_usage": int(counted and usage_unknown),
        "incomplete_usage": int(counted and usage_incomplete),
        "web_search_calls": searches if _is_nonnegative_int(searches) else None,
        "unknown_web_search": int(counted and not _is_nonnegative_int(searches)),
        "cache_input": tokens["input"] if tokens["cached"] is not None else None,
        "timed": int(timed),
        "seconds": times[1] - times[0] if timed else None,
        **tokens,
        **{
            f"unknown_{name}": int(counted and value is None)
            for name, value in tokens.items()
        },
    }


def _utc_day(timestamp):
    try:
        return datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()
    except (OverflowError, OSError, TypeError, ValueError):
        return None


def _parse_json(text):
    if not isinstance(text, str):
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _usage_metrics(usage):
    fields = {
        name: usage.get(name + "_tokens") if isinstance(usage, dict) else None
        for name in TOKEN_FIELDS
    }
    tokens = {
        name: value if _is_nonnegative_int(value) else None
        for name, value in fields.items()
    }
    unknown = tokens["input"] is None or tokens["output"] is None
    return tokens, unknown, None in tokens.values()


def _parse_review_id(review_id):
    if not isinstance(review_id, str) or not review_id.startswith(REVIEW_ID_PREFIX):
        return None, None, None
    parts = review_id[len(REVIEW_ID_PREFIX) :].split(":")
    if len(parts) == 4:
        parts = parts[1:]
    if len(parts) != 3:
        return None, None, None
    try:
        return tuple(int(part) for part in parts)
    except ValueError:
        return None, None, None


def _nonnegative_int(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _normalize_model(model):
    return "glm-5.3" if model == "z-ai/glm-5.3" else model


def _is_nonnegative_int(value):
    return isinstance(value, int) and value >= 0


def _review_repository(review_id):
    if not isinstance(review_id, str):
        return None
    if review_id.startswith("pr:"):
        parts = review_id.split(":")
        return parts[1] if len(parts) == 5 else "core" if len(parts) == 4 else None
    if review_id.startswith("formal:"):
        parts = review_id.split(":")
        return parts[1] if len(parts) == 4 else None
    return None


def _optional_string(value):
    return value if isinstance(value, str) and value else None


def _positive_int(value):
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _request_totals(requests):
    totals = _new_request_totals()
    for request in requests:
        _add_request(totals, request)
    totals["status_counts"] = dict(sorted(totals["status_counts"].items()))
    totals["providers"] = {
        provider: _final_request_totals(record)
        for provider, record in sorted(totals["providers"].items())
    }
    return totals


def _new_request_totals():
    return {**_new_provider_totals(), "providers": defaultdict(_new_provider_totals)}


def _new_provider_totals():
    return {
        "request_count": 0,
        "unknown_usage_count": 0,
        "incomplete_usage_count": 0,
        "status_counts": Counter(),
        "http_status_counts": Counter(),
        "rate_limit_count": 0,
        "web_search_calls": None,
        "unknown_web_search_count": 0,
        "cache_input": None,
        "tokens": dict.fromkeys(TOKEN_FIELDS),
        "unknown_token_counts": dict.fromkeys(TOKEN_FIELDS, 0),
    }


def _add_request(record, request):
    """Add one usage row: the totals of requests sharing every key field."""
    count = request["requests"]
    record["request_count"] += count
    record["status_counts"][request["status"]] += count
    if "providers" in record and request["provider"] is not None:
        _add_request(
            record["providers"][request["provider"]], {**request, "provider": None}
        )
    record["unknown_usage_count"] += request["unknown_usage"]
    record["incomplete_usage_count"] += request["incomplete_usage"]
    if request["http_status"] is not None:
        record["http_status_counts"][str(request["http_status"])] += count
        record["rate_limit_count"] += count * (request["http_status"] == 429)
    record["unknown_web_search_count"] += request["unknown_web_search"]
    for key in ("web_search_calls", "cache_input"):
        if request[key] is not None:
            record[key] = (record[key] or 0) + request[key]
    for key in TOKEN_FIELDS:
        if request[key] is not None:
            record["tokens"][key] = (record["tokens"][key] or 0) + request[key]
        record["unknown_token_counts"][key] += request[f"unknown_{key}"]


def _final_request_totals(record):
    return {
        "request_count": record["request_count"],
        "unknown_usage_count": record["unknown_usage_count"],
        "incomplete_usage_count": record["incomplete_usage_count"],
        "status_counts": dict(sorted(record["status_counts"].items())),
        "http_status_counts": dict(sorted(record["http_status_counts"].items())),
        "rate_limit_count": record["rate_limit_count"],
        "web_search_calls": record["web_search_calls"],
        "unknown_web_search_count": record["unknown_web_search_count"],
        "cache_input": record["cache_input"],
        "tokens": dict(record["tokens"]),
        "unknown_token_counts": dict(record["unknown_token_counts"]),
    }


def _observed_review_totals(totals, observed):
    if observed:
        return {"usage_observed": True, **totals}
    return {
        "usage_observed": False,
        **totals,
        "tokens": dict.fromkeys(totals["tokens"]),
    }


def _usage_summary(requests, current_month):
    lifetime = _request_totals(requests)
    current = _request_totals(
        [request for request in requests if request["month"] == current_month]
    )
    by_provider = defaultdict(_new_request_totals)
    by_model = defaultdict(_new_request_totals)
    by_month = defaultdict(_new_request_totals)
    for request in requests:
        _add_request(by_provider[request["provider"]], request)
        _add_request(by_model[(request["provider"], request["model"])], request)
        _add_request(by_month[request["month"]], request)
    current_totals = _final_request_totals(current)
    current_totals["providers"] = current["providers"]
    lifetime_totals = _final_request_totals(lifetime)
    lifetime_totals["providers"] = lifetime["providers"]
    return {
        "usage_note": (
            "Requests include retries, failed attempts and duplicate responses. "
            "Duplicate response usage is counted once. "
            "Token totals include only reported usage."
        ),
        "current_month": {"month": current_month, **current_totals},
        "lifetime": lifetime_totals,
        "providers": [
            {"provider": provider, **_final_request_totals(record)}
            for provider, record in sorted(by_provider.items())
        ],
        "models": [
            {"provider": provider, "model": model, **_final_request_totals(record)}
            for (provider, model), record in sorted(by_model.items())
        ],
        "months": [
            {"month": month, **_final_request_totals(record)}
            for month, record in sorted(by_month.items())
        ],
    }
