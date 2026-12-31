"""Separate code inspection, advisory context, and verification coverage."""

import re

from . import refusals, stages


# Only discard an entire, ordinary static-review caveat. Mixed statements that
# also name missing evidence stay limitations, including historical outputs.
_SCOPE_NOTE = re.compile(
    r"(?:static (?:review|inspection) only[;:.] ?)?"
    r"no (?:builds?|tests?|test runs?|test executions?|sanitizers?|sanitizer runs?|"
    r"compilation|compiles?)(?:(?:,? (?:or|and) |, )(?:builds?|tests?|test runs?|"
    r"test executions?|sanitizers?|sanitizer runs?|compilation|compiles?))*"
    r" (?:were|was) (?:run|performed|executed)"
    r"(?: \((?:as expected|expected for this review type)\)|, which is expected for this review(?: type)?)?"
    r"(?:; this is a static review)?[.]?",
    re.IGNORECASE,
)

CONTEXT_STAGES = set(stages.CONTEXT_STAGES) | {"concept_verifier"}


def is_context_stage(name):
    return name in CONTEXT_STAGES or stages.stage_role(name) in CONTEXT_STAGES
FAILURES = {"failed", "invalid"}


def _failure(stage):
    kind = refusals.failure_kind(stage)
    if kind:
        return refusals.description(kind)
    status = stage.get("status")
    if status == "invalid" or stage.get("validation_error"):
        return "Output failed validation: " + stage.get(
            "validation_error", "invalid review output"
        )
    if stage.get("incomplete_reason") == "max_output_tokens" or any(
        isinstance(turn, dict) and turn.get("incomplete_reason") == "max_output_tokens"
        for turn in stage.get("turns", [])
    ):
        limit = stage.get("max_output_tokens")
        if isinstance(limit, int) and limit > 0:
            return f"Model response reached its {limit:,}-token output limit."
        return "Model response reached its output-token limit."
    error = stage.get("error_type")
    if error == "AgyError":
        detail = stage.get("error_detail")
        return (
            f"Antigravity CLI failed: {detail}" if detail else "Antigravity CLI failed."
        )
    return {
        "HTTPError": "Model API request failed.",
        "StreamError": "Model API stream failed.",
        "ConnectionError": "Model API connection ended before completion.",
        "TimeoutError": "Model API request timed out.",
        "TimeoutExpired": "Repository inspection timed out.",
    }.get(error, "Stage did not complete" + (f" ({error})." if error else "."))


def _status(statuses):
    for status in ("failed", "partial", "unknown"):
        if status in statuses:
            return status
    return "complete" if statuses else "unknown"


def lost_stages(coverage):
    """Name required stages that returned nothing usable; experiments are optional."""
    return list(
        dict.fromkeys(
            issue["stage"]
            for issue in coverage.get("issues") or []
            if issue.get("kind") == "lost" and issue.get("category") != "experiment"
        )
    )


def summarize(debug):
    """Derive coverage from recorded evidence without altering model outputs."""
    stages = debug.get("stages") or {}
    issues = []
    notes = []
    inspections = []
    contexts = []
    verifications = []
    experiments = []
    concept = (debug.get("concept_assessment") or {}).get("verification") or {}
    concept_reason = (
        concept.get("reason") if concept.get("disposition") == "unresolved" else None
    )
    # A draft's judge only words its concept assessment, which always appears.
    draft = (debug.get("routing") or {}).get("mode") == "draft"

    def issue(name, category, reason, kind="caveat"):
        item = {"stage": name, "category": category, "kind": kind, "reason": reason}
        if item not in issues:
            issues.append(item)

    for name, stage in stages.items():
        if (
            name == "verifier"
            and stage.get("status") == "skipped"
            and stage.get("required") is False
        ):
            verifications.append("complete")
        if name == "router" or stage.get("status") == "skipped":
            continue
        if name == "write_verifier":
            state = stage.get("status")
            status = "complete" if state == "completed" else "partial"
            if state in FAILURES:
                issue(name, "experiment", _failure(stage), "lost")
            for result in stage.get("results", []):
                if result["outcome"] == "inconclusive":
                    issue(name, "experiment", result["reason"])
                    status = "partial"
            experiments.append(status)
            continue
        category = (
            "context"
            if is_context_stage(name) or (draft and name == "judge")
            else "verification"
            if name in {"verifier", "backport_assessment", "judge"}
            else "inspection"
        )
        for error in stage.get("reconciliation_validation_errors", []):
            issue(
                name,
                "context",
                f"Previous finding {error['prior_key']} was not reverified: "
                + error["error"],
            )
            contexts.append("partial")
        if stage.get("feedback_validation_error"):
            issue(name, "context", stage["feedback_validation_error"])
            contexts.append("partial")
        state = stage.get("status")
        if state in FAILURES:
            status = "failed"
            issue(name, category, _failure(stage), "lost")
        elif state != "completed":
            status = "unknown"
            issue(name, category, "Stage completion was not recorded.")
        else:
            coverage = stage.get("coverage") or {}
            limitations = []
            for reason in coverage.get("limitations", []):
                if _SCOPE_NOTE.fullmatch(reason.strip()):
                    if reason not in notes:
                        notes.append(reason)
                else:
                    limitations.append(reason)
                    issue(name, category, reason)
            status = coverage.get("status", "unknown")
            if limitations:
                status = "partial"
            elif coverage.get("limitations"):
                # The stage's partial flag came solely from expected scope.
                # Its original response is retained.
                status = "complete"
            elif status == "partial":
                issue(
                    name,
                    category,
                    "Stage reported incomplete evidence without identifying the missing evidence.",
                )
            for rejected in stage.get("rejected_findings", []):
                issue(
                    name,
                    category,
                    f"Finding {rejected['index']} withheld: {rejected['error']}",
                    "withheld",
                )
                status = "partial"
            if category == "verification":
                for error in stage.get("validation_errors", []):
                    if not any(
                        error["error"] in item["reason"]
                        for item in issues
                        if item["stage"] == name and item["category"] == category
                    ):
                        issue(
                            name,
                            category,
                            "Finding withheld: " + error["error"],
                            "withheld",
                        )
                    status = "partial"
                decisions = stage.get(
                    "decisions",
                    debug.get("decisions", []) if name == "verifier" else [],
                )
                for decision in decisions:
                    if decision.get("disposition") == "unresolved":
                        if not any(
                            decision["reason"] in item["reason"]
                            for item in issues
                            if item["stage"] == name and item["category"] == category
                        ):
                            kind = "finding" if name == "judge" else "candidate"
                            issue(
                                name,
                                category,
                                f"Unresolved {kind}: " + decision["reason"],
                            )
                        status = "partial"
        for tool in stage.get("tools", []):
            # Bad arguments do not prove evidence is unavailable. Keep them in
            # diagnostics; the model can correct its request on a later turn.
            if tool.get("outcome") != "unavailable":
                continue
            evidence = tool.get("evidence")
            kind, reason = (
                ("limit", "tool-call limit reached.")
                if tool.get("skipped") == "inspection_limit"
                else ("unavailable", "requested evidence was unavailable.")
            )
            reason = f"{tool['name']}: {reason}"
            if evidence == "source":
                issue(name, category, reason, kind)
                if status == "complete":
                    status = "partial"
            elif evidence == "context":
                issue(name, "context", reason, kind)
                contexts.append("partial")
            elif evidence == "experiment":
                issue(name, "experiment", reason, kind)
                experiments.append("partial")
        if category == "context":
            contexts.append(status)
        elif category == "verification":
            verifications.append(status)
        else:
            # Failed discovery reduces inspection coverage, but only failed
            # verification prevents us from publishing verified findings.
            inspections.append("partial" if status == "failed" else status)

    backport = debug.get("backport_assessment")
    if backport is not None:
        for reason in backport.get("limitations", []):
            issue("backport_assessment", "verification", reason)
            verifications.append("partial")
        if backport.get("verdict") == "Needs clarification" and not backport.get(
            "limitations"
        ):
            issue("backport_assessment", "verification", backport["summary"])
            verifications.append("partial")
    if concept_reason:
        issue("concept_verifier", "context", concept_reason)
        contexts.append("partial")
    limitations = [
        f"{item['stage']}: {item['reason']}"
        for item in issues
        if item["category"] not in {"context", "experiment"}
    ]
    context_limits = [
        f"{item['stage']}: {item['reason']}"
        for item in issues
        if item["category"] == "context"
    ]
    verification_limits = [
        item["reason"] for item in issues if item["category"] == "verification"
    ]
    verification = _status(verifications)
    return {
        "status": _status([*inspections, verification]),
        "limitations": list(dict.fromkeys(limitations)),
        "context": {
            "status": (
                "not_requested"
                if not contexts
                and (debug.get("concept_assessment") or {}).get("status") == "skipped"
                else _status(contexts)
            ),
            "limitations": context_limits,
        },
        "verification": {"status": verification, "limitations": verification_limits},
        "experiments": {
            "status": _status(experiments) if experiments else "not_requested",
            "limitations": [
                item["reason"] for item in issues if item["category"] == "experiment"
            ],
        },
        "issues": issues,
        "notes": notes,
    }
