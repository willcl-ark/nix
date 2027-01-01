"""Stage diagnostics, refusals, coverage, limits, routing, and adversarial metrics."""

import json
import re
from collections import Counter

from ralph import coverage as core_coverage
from ralph import dispatch as core_dispatch
from ralph import refusals
from ralph import stages as ralph_stages
from ralph import trace as core_trace

from .report import public_limits
from .stats_usage import (
    _add_request,
    _final_request_totals,
    _is_nonnegative_int,
    _new_request_totals,
    _normalize_model,
)


SNAPSHOT_MODEL = re.compile(r"(.+)-\d{4}-\d{2}-\d{2}")
# Include the retired Gemini stage when aggregating historical reviews.
ADVERSARIAL_PROVIDERS = ("openai", "gemini", "claude")
COVERAGE_STATUSES = ("complete", "partial", "failed", "unknown")


def _refusals(debug, kind):
    """Identify explicit provider refusals, not review prose or other errors."""
    return [
        {"stage": name, "model": attempt.get("model")}
        for name, stage in (debug.get("stages") or {}).items()
        for attempt in (stage.get("refused_attempt"), stage)
        if attempt is not None
        and attempt.get("status") in {"failed", "invalid"}
        and refusals.failure_kind(attempt) == kind
    ]


def _collect_limit_runs(runs, debug, result, row, report_name):
    config = (result.get("engine") or {}).get("config") or {}
    profile = config.get("profile") or {}
    for name, stage in (debug.get("stages") or {}).items():
        if not isinstance(stage, dict) or stage.get("status") == "skipped":
            continue
        runs.append(
            {
                "profile": profile.get("name") or "unknown",
                "stage": name,
                "model": stage.get("model") or "unknown",
                "limits": public_limits(stage),
                "repository_id": row.get("repo_id", "core"),
                "job_id": row["id"],
                "number": row["number"],
                "report_name": report_name,
            }
        )


def _limit_summary(runs):
    groups = {}
    for run in sorted(runs, key=lambda item: item["job_id"], reverse=True):
        identity = tuple(run[key] for key in ("profile", "stage", "model"))
        group_identity = {key: run[key] for key in ("profile", "stage", "model")}
        for name, limit in run["limits"].items():
            group = groups.setdefault(
                (*identity, name, limit["limit"]),
                {
                    **group_identity,
                    "name": name,
                    "cap": limit["limit"],
                    "runs": 0,
                    "usage_known_runs": 0,
                    "hit_known_runs": 0,
                    "hit_runs": 0,
                    "at_cap_runs": 0,
                    "max_used": None,
                },
            )
            group["runs"] += 1
            at_cap = limit["used"] is not None and limit["used"] >= limit["limit"]
            if run.get("archive_name") and (limit["hit"] or at_cap):
                examples = group.setdefault("examples", [])
                if len(examples) < 3:
                    examples.append(
                        {
                            key: run[key]
                            for key in ("number", "archive_name", "repository_id")
                        }
                    )
            if limit["hit"] is not None:
                group["hit_known_runs"] += 1
                group["hit_runs"] += limit["hit"]
            if limit["used"] is not None:
                group["usage_known_runs"] += 1
                group["at_cap_runs"] += limit["used"] >= limit["limit"]
                group["max_used"] = max(group["max_used"] or 0, limit["used"])
    affected = [
        run
        for run in runs
        if any(
            value["hit"] is True
            or (value["used"] is not None and value["used"] >= value["limit"])
            for value in run["limits"].values()
        )
    ]
    return {
        "uninstrumented_stage_runs": sum(not run["limits"] for run in runs),
        "stage_runs": len(runs),
        "groups": [groups[key] for key in sorted(groups)],
        "recent_affected": sorted(
            affected, key=lambda run: run["job_id"], reverse=True
        )[:20],
    }


def _verifier_completed(debug):
    stages = debug.get("stages") if isinstance(debug, dict) else None
    if not isinstance(stages, dict):
        return False
    verifier = stages.get("verifier")
    judge = stages.get("judge")
    if not isinstance(verifier, dict) or verifier.get("status") != "completed":
        return False
    if not isinstance(judge, dict):
        return False
    if judge.get("status") == "skipped":
        return judge.get("required") is False
    if judge.get("status") != "completed":
        return False
    coverage = core_coverage.summarize({"stages": {"judge": judge}})
    return coverage["verification"]["status"] == "complete"


def _new_coverage_counts():
    return {status: 0 for status in COVERAGE_STATUSES}


def _coverage_summary(debug):
    coverage = debug.get("coverage") if isinstance(debug, dict) else None
    context = coverage.get("context") if isinstance(coverage, dict) else None
    verification = coverage.get("verification") if isinstance(coverage, dict) else None
    return {
        "status": _coverage_status(coverage),
        "context_status": _coverage_status(context),
        "verification_status": _coverage_status(verification),
    }


def _coverage_status(coverage):
    status = coverage.get("status") if isinstance(coverage, dict) else None
    return status if status in COVERAGE_STATUSES else "unknown"


def _routing_summary(debug):
    routing = debug.get("routing") if isinstance(debug, dict) else None
    if not isinstance(routing, dict):
        return {}
    selected = (
        routing.get("selected") if isinstance(routing.get("selected"), dict) else {}
    )
    proposed = (
        routing.get("proposed") if isinstance(routing.get("proposed"), dict) else {}
    )
    return {
        "mode": routing.get("mode") if isinstance(routing.get("mode"), str) else None,
        "minimum_tier": (
            routing.get("minimum_tier")
            if isinstance(routing.get("minimum_tier"), str)
            else None
        ),
        "proposed_tier": proposed.get("tier")
        if isinstance(proposed.get("tier"), str)
        else None,
        "selected_tier": selected.get("tier")
        if isinstance(selected.get("tier"), str)
        else None,
        "selected_audits": _strings(selected.get("audits")),
        "selected_profiles": _strings(selected.get("profiles")),
    }


def _strings(value):
    return (
        [item for item in value if isinstance(item, str)]
        if isinstance(value, list)
        else []
    )


def _new_stage():
    return {
        "stage": None,
        "configured_model": None,
        "saved_result_runs": 0,
        "executed_runs": 0,
        "skipped_runs": 0,
        "status_counts": Counter(),
        "coverage_counts": Counter(_new_coverage_counts()),
        "candidate_counts": Counter(
            {"publish": 0, "drop": 0, "unresolved": 0, "undisposed": 0}
        ),
        "accepted_findings": 0,
        "findings": [],
        "challenge_tracking": None,
        "concept_stage": False,
        "conceptual_concerns": 0,
        "sole_source_findings": 0,
        "shared_findings": 0,
        "attribution_unknown_reviews": 0,
        "tool_calls": 0,
        "model_turns": 0,
        "model_seconds": 0.0,
        "ledger": _new_request_totals(),
    }


def _stage_key(stage, model):
    return stage or "unknown", model or "unknown"


def _configured_stage_models(review_id, debug):
    models = {}
    for name, stage in sorted((debug.get("stages") or {}).items()):
        if not isinstance(stage, dict):
            continue
        model = stage.get("model")
        if isinstance(model, str):
            models[(review_id, name)] = _normalize_model(model)
    return models


def _stage_findings(debug, name, stage, row, report_name):
    """Export candidate metadata only; model output and evidence stay in traces."""
    sources = debug.get("candidate_sources") or {}
    try:
        output = json.loads(stage.get("raw_output") or "{}")
    except (TypeError, ValueError):
        output = {}
    originals = output.get("findings", []) if isinstance(output, dict) else []
    originals = originals if isinstance(originals, list) else []
    attribution = core_trace.finding_attribution(debug)
    records = []
    for identifier, source in sorted(sources.items()):
        if source != name:
            continue
        decision = next(
            (
                item
                for item in debug.get("decisions", [])
                if isinstance(item, dict)
                and identifier in (item.get("candidate_ids") or [])
            ),
            {},
        )
        accepted = next(
            (
                item
                for item in attribution
                if isinstance(item, dict)
                and identifier in (item.get("candidate_ids") or [])
            ),
            {},
        )
        original = next(
            (
                item
                for index, item in enumerate(originals, 1)
                if f"{name}:{index}" == identifier and isinstance(item, dict)
            ),
            {},
        )
        finding = accepted or decision.get("finding") or original
        disposition = decision.get("disposition", "undisposed")
        records.append(
            {
                "number": row["number"],
                "repository_id": row.get("repo_id", "core"),
                "job_id": row["id"],
                "candidate_id": identifier,
                "title": finding.get("title") or identifier,
                "path": finding.get("path"),
                "line": finding.get("line"),
                "disposition": disposition
                if disposition in {"publish", "drop", "unresolved"}
                else "undisposed",
                "accepted": bool(accepted),
                "attribution": (
                    "shared"
                    if len(set(accepted.get("raised_by") or [])) > 1
                    else "sole"
                )
                if accepted
                else None,
                "finding_id": accepted.get("finding_id"),
                "report_name": report_name,
            }
        )
    return records


def _stage_runs(debug):
    """Describe each stage that ran, for the Trends page."""
    if not debug:
        return []
    metrics = core_trace.stage_metrics(debug)
    runs = []
    for name, stage in (debug.get("stages") or {}).items():
        if not isinstance(stage, dict) or stage.get("status") not in {
            "completed",
            "failed",
            "invalid",
        }:
            continue
        lost = stage["status"] != "completed"
        size = stage.get("review_input_bytes")
        runs.append(
            {
                "stage": name,
                "model": _normalize_model(stage.get("model") or "unknown"),
                "status": stage["status"],
                "refused": bool(lost and refusals.failure_kind(stage)),
                "turns": metrics[name]["model_turns"],
                "tools": metrics[name]["tool_calls"],
                "candidates": sum(metrics[name]["candidate_counts"].values()),
                "accepted": metrics[name]["accepted_findings"],
                "sole": metrics[name]["sole_source_findings"],
                "input_bytes": size if _is_nonnegative_int(size) else None,
            }
        )
    return runs


def _add_stage_results(stages, debug, row, report_name):
    metrics = core_trace.stage_metrics(debug)
    attribution_known = bool(core_trace.finding_attribution(debug))
    has_publish = any(
        isinstance(decision, dict) and decision.get("disposition") == "publish"
        for decision in debug.get("decisions", [])
    )
    for name, stage in sorted((debug.get("stages") or {}).items()):
        if not isinstance(stage, dict):
            continue
        model = _normalize_model(
            stage.get("model") if isinstance(stage.get("model"), str) else "unknown"
        )
        record = stages[_stage_key(name, model)]
        record["stage"] = name
        record["configured_model"] = model
        record["findings"].extend(_stage_findings(debug, name, stage, row, report_name))
        if name == "challenger":
            challenges = core_trace.challenge_records(debug)
            if challenges is not None:
                if record["challenge_tracking"] is None:
                    record["challenge_tracking"] = {
                        "runs": 0,
                        "outcomes": dict.fromkeys(
                            ("refuted", "not_refuted", "unresolved"), 0
                        ),
                        "refuted_final_decisions": dict.fromkeys(
                            ("publish", "drop", "unresolved", "unassessed"), 0
                        ),
                        "candidates": [],
                    }
                tracking = record["challenge_tracking"]
                tracking["runs"] += 1
                for challenge in challenges:
                    tracking["outcomes"][challenge["outcome"]] += 1
                    if challenge["outcome"] == "refuted":
                        tracking["refuted_final_decisions"][
                            challenge["final_disposition"] or "unassessed"
                        ] += 1
                    tracking["candidates"].append(
                        {
                            **{
                                key: challenge.get(key)
                                for key in (
                                    "candidate_id",
                                    "source",
                                    "title",
                                    "path",
                                    "line",
                                    "side",
                                    "outcome",
                                    "verifier_disposition",
                                    "final_disposition",
                                    "finding_id",
                                )
                            },
                            "number": row["number"],
                            "repository_id": row.get("repo_id", "core"),
                            "job_id": row["id"],
                            "report_name": report_name,
                        }
                    )
        stage_metrics = metrics.get(name, {})
        record["concept_stage"] = bool(stage_metrics.get("concept_stage"))
        record["conceptual_concerns"] += stage_metrics.get("conceptual_concerns", 0)
        record["saved_result_runs"] += 1
        status = (
            stage.get("status") if isinstance(stage.get("status"), str) else "unknown"
        )
        record["status_counts"][status] += 1
        record["coverage_counts"][_coverage_status(stage.get("coverage"))] += 1
        if status == "skipped":
            record["skipped_runs"] += 1
        else:
            record["executed_runs"] += 1
        for disposition, count in stage_metrics.get("candidate_counts", {}).items():
            record["candidate_counts"][disposition] += count
        record["accepted_findings"] += stage_metrics.get("accepted_findings", 0)
        record["sole_source_findings"] += stage_metrics.get("sole_source_findings", 0)
        record["shared_findings"] += stage_metrics.get("shared_findings", 0)
        record["tool_calls"] += stage_metrics.get("tool_calls", 0)
        record["model_turns"] += stage_metrics.get("calls", 0)
        for turn in stage.get("turns", []):
            if isinstance(turn, dict) and isinstance(
                turn.get("elapsed_seconds"), (int, float)
            ):
                record["model_seconds"] += float(turn["elapsed_seconds"])
        if has_publish and not attribution_known:
            record["attribution_unknown_reviews"] += 1


def _add_stage_ledger(stages, request, configured_stage_models):
    model = _stage_ledger_model(request, configured_stage_models)
    record = stages[_stage_key(request["stage"], model)]
    record["stage"] = request["stage"]
    record["configured_model"] = model
    if request["stage"] == "archaeologist":
        record["concept_stage"] = True
    _add_request(record["ledger"], request)


def _stage_ledger_model(request, configured_stage_models):
    configured = configured_stage_models.get((request["review_id"], request["stage"]))
    if configured is None:
        return request["model"]
    match = SNAPSHOT_MODEL.fullmatch(request["model"])
    if match and configured == match.group(1):
        return configured
    return request["model"]


def _stage_records(stages):
    records = []
    for (_, _), record in sorted(stages.items()):
        executed = record["executed_runs"]
        accepted = record["accepted_findings"]
        stage_record = {
            "stage": record["stage"],
            "configured_model": record["configured_model"],
            "saved_result_runs": record["saved_result_runs"],
            "executed_runs": executed,
            "skipped_runs": record["skipped_runs"],
            "status_counts": dict(sorted(record["status_counts"].items())),
            "coverage_counts": dict(sorted(record["coverage_counts"].items())),
            "candidate_counts": dict(sorted(record["candidate_counts"].items())),
            "accepted_findings": accepted,
            "findings": record["findings"],
            "concept_stage": record["concept_stage"],
            "conceptual_concerns": record["conceptual_concerns"],
            "selected_candidate_findings": (record["candidate_counts"]["publish"]),
            "sole_source_findings": record["sole_source_findings"],
            "shared_findings": record["shared_findings"],
            "attribution_unknown_reviews": record["attribution_unknown_reviews"],
            "acceptance_denominator_runs": executed,
            "accepted_per_executed_run": (
                round(accepted / executed, 4) if executed else None
            ),
            "tool_calls": record["tool_calls"],
            "model_turns": record["model_turns"],
            "model_seconds": round(record["model_seconds"], 2),
            "ledger": _final_request_totals(record["ledger"]),
        }
        if record["challenge_tracking"] is not None:
            stage_record["challenge_tracking"] = record["challenge_tracking"]
        records.append(stage_record)
    return records


def _stage_leaderboard(stages):
    records = []
    for record in stages.values():
        if record["concept_stage"]:
            continue
        accepted = record["accepted_findings"]
        selected_candidates = record["candidate_counts"]["publish"]
        records.append(
            {
                "stage": record["stage"],
                "configured_model": record["configured_model"],
                "accepted_findings": accepted,
                "selected_candidate_findings": selected_candidates,
                "sole_source_findings": record["sole_source_findings"],
                "shared_findings": record["shared_findings"],
                "executed_runs": record["executed_runs"],
                "request_count": record["ledger"]["request_count"],
                "note": "Shared findings overlap across stages and do not sum to total unique findings.",
            }
        )
    return sorted(
        records,
        key=lambda item: (
            item["accepted_findings"],
            item["sole_source_findings"],
            item["shared_findings"],
            -item["request_count"],
        ),
        reverse=True,
    )


def _adversarial_provider(stage_name, stage_record):
    model_name = (stage_record or {}).get("model") or ""
    backend = (stage_record or {}).get("backend") or ""
    if model_name:
        if model_name.startswith("gemini-"):
            return "gemini"
        return core_dispatch.provider_for_target(model_name, backend or "http")
    if "claude" in stage_name:
        return "claude"
    if "agy" in stage_name or "gemini" in stage_name:
        return "gemini"
    return "openai"


def _new_adversarial_comparison():
    return {
        "completed_reviews": 0,
        "sole_accepted": dict.fromkeys(ADVERSARIAL_PROVIDERS, 0),
        "shared_accepted": dict.fromkeys(ADVERSARIAL_PROVIDERS, 0),
        "note": "Observed reviews with at least two completed adversarial passes across providers; grouped by provider family across current multi-pass and historical runs.",
    }


def _add_adversarial_comparison(paired, debug):
    stages = debug.get("stages") or {}
    completed = {
        name: _adversarial_provider(name, stage)
        for name, stage in stages.items()
        if ralph_stages.stage_role(name) == "adversarial"
        and isinstance(stage, dict)
        and stage.get("status") == "completed"
    }
    if len(completed) < 2:
        return
    metrics = core_trace.stage_metrics(debug)
    paired["completed_reviews"] += 1
    for name, provider in completed.items():
        if provider not in paired["sole_accepted"]:
            continue
        paired["sole_accepted"][provider] += metrics.get(name, {}).get(
            "sole_source_findings", 0
        )
        paired["shared_accepted"][provider] += metrics.get(name, {}).get(
            "shared_findings", 0
        )
