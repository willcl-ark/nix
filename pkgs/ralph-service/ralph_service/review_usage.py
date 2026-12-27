"""Summarise the recorded review time and provider usage in the report footer."""

import math


def summary(record):
    parts = []
    seconds = record.get("elapsed_seconds")
    label = "Review time"
    if seconds is None:
        # Overlapping stages make the sum of model turns distinct from wall time.
        seconds = (record.get("metrics") or {}).get("total_model_seconds")
        label = "Model time"
    if type(seconds) in (int, float) and math.isfinite(seconds) and seconds > 0:
        minutes, remainder = divmod(round(seconds), 60)
        duration = f"{minutes}m {remainder}s" if minutes else f"{remainder}s"
        parts.append(f"{label} {duration}" if seconds >= 1 else f"{label} <1s")

    usage = record.get("usage") or {}
    tokens = usage.get("tokens") or {}
    counts = []
    for name in ("input", "output"):
        count = tokens.get(f"{name}_tokens")
        if type(count) is int and count >= 0:
            counts.append(f"{count:,} {name}")
    if counts:
        complete = usage.get("usage_complete") and len(counts) == 2
        parts.append(
            "Tokens " + " / ".join(counts) + ("" if complete else " (partial)")
        )
    return " · ".join(parts)
