"""Model check results are reported by the Pass 1 agent, not observed by Ralph."""

CHECK_KINDS = ("check", "differential-check", "spec-lint", "differential-fuzz")
CHECK_STATUSES = ("passed", "failed", "error", "timeout", "skipped", "not_applicable")


def verification_summary(matched, output):
    """Summarize evidence independently of the candidate audit's verdict."""
    updated = output.get("models_updated") or []
    checks = output.get("verification_summary") or []
    checked = set()
    limitations = []
    by_model = {name: [] for name in [*matched, *updated]}
    for row in checks:
        by_model.setdefault(row["model"], []).append(row)

    if not by_model:
        limitations.append("No model checks reported.")
    for model, rows in by_model.items():
        if not model.strip():
            limitations.append("Missing model name.")
            continue
        required = {"check", "differential-check"}
        if model in updated and not model.startswith("lean/"):
            required.add("spec-lint")
        missing = required.copy()
        for row in rows:
            kind, status = row["kind"], row["status"]
            missing.discard(kind)
            if not row["detail"].strip():
                limitations.append(f"{model} · {kind} lacks supporting detail.")
                continue
            if (
                kind in CHECK_KINDS
                and kind != "spec-lint"
                and status in ("passed", "failed")
            ):
                checked.add(model)
            if status == "passed" or (
                kind not in required and status in ("skipped", "not_applicable")
            ):
                continue
            limitations.append(f"{model} · {kind} {status.replace('_', ' ')}.")
        if missing:
            limitations.append(f"{model} · {', '.join(sorted(missing))} not reported.")

    return {
        "source": "pass1",
        "matched": list(matched),
        "updated": updated,
        "checked": sorted(checked),
        "checks": checks,
        "limitations": limitations,
        "complete": not limitations,
    }
