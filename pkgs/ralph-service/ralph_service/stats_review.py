"""Per-review extraction, findings, concept/archaeology summaries, and formal runs."""

import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from ralph.final_comment import report_findings
from ralph import trace as core_trace

from . import config, evidence, health
from .formal_findings import check_label
from .report import _provisional_findings
from .stats_diagnostics import (
    _add_adversarial_comparison,
    _add_stage_results,
    _collect_limit_runs,
    _configured_stage_models,
    _coverage_summary,
    _new_adversarial_comparison,
    _new_coverage_counts,
    _new_stage,
    _refusals,
    _routing_summary,
    _stage_runs,
    _verifier_completed,
)
from .stats_trends import _review_day
from .stats_usage import _connect_readonly, _optional_string, _parse_json


def _formal_runs(path, directory=None):
    if not path.is_file():
        return []
    try:
        with closing(_connect_readonly(path)) as db:
            rows = db.execute(
                "SELECT id, repo_id, number, head_sha, matched_models_json, "
                "verdict, report_relpath, completed_at "
                "FROM formal_jobs WHERE status = 'complete' "
                "AND report_relpath IS NOT NULL ORDER BY id DESC"
            ).fetchall()
    except sqlite3.Error:
        return []
    runs = []
    for row in rows:
        try:
            models = json.loads(row["matched_models_json"] or "[]")
        except ValueError:
            models = []
        runs.append(
            {
                "id": row["id"],
                "repository_id": row["repo_id"],
                "number": row["number"],
                "head": row["head_sha"],
                "models": models if isinstance(models, list) else [],
                "verdict": row["verdict"],
                "checks": check_label(directory, row["report_relpath"]),
                "report_relpath": row["report_relpath"],
                "completed_at": row["completed_at"],
            }
        )
    return runs


def _job_summaries(path, cache):
    if not path.exists():
        return [], True
    rows = cache.rows(path, "jobs", "id", lambda row: _review_summary(row, path.parent))
    return rows, False


def _review_summary(row, state_dir=None):
    """Extract only statistics inputs; never cache raw diagnostics or prompts."""
    row = dict(row)
    inventory = dict.fromkeys(
        ("malformed_results", "saved_results", "skipped_results", "analyzed_reviews"), 0
    )
    overview = {
        "saved_reviews": 0,
        "cyber_refusal_reviews": 0,
        "published_reviews": 0,
        "review_status": {},
        "saved_findings": 0,
        "published_findings": 0,
        "findings_unavailable_reviews": 0,
        "current_diagnostics_reviews": 0,
        "diagnostics_unavailable_reviews": 0,
        "coverage": _new_coverage_counts(),
        "context_coverage": _new_coverage_counts(),
        "verification_status": _new_coverage_counts(),
        "attribution_coverage": {"complete": 0, "missing": 0},
        "archaeology": {
            "research_completed": 0,
            "saved_concerns": 0,
            "published_concerns": 0,
            "assessment_status_counts": {},
        },
        "finding_kinds": {},
        "finding_severities": {},
    }
    stages = defaultdict(_new_stage)
    limit_runs = []
    health_runs = []
    stage_runs = []
    stage_names = []
    models = {}
    routing_tiers = Counter()
    review_records = []
    review_time_records = []
    completed_reviews = {}
    completed_reviews_by_job = {}
    tool_values = []
    second_values = []
    concept_citation_values = []
    concept_alternative_values = []
    paired = _new_adversarial_comparison()
    configured_stage_models = {}

    def finish():
        return {
            "row": {
                "repo_id": row.get("repo_id", "core"),
                **{
                    key: row[key]
                    for key in ("id", "number", "generation", "status", "attempts")
                },
            },
            "inventory": inventory,
            "overview": overview,
            "stages": list(stages.values()),
            "limits": limit_runs,
            "health": health_runs,
            "stage_runs": stage_runs,
            "engine": {
                **_engine_versions(result),
                "models": models,
                "stages": stage_names,
            },
            "routing": dict(routing_tiers),
            "reviews": review_records,
            "review_times": review_time_records,
            "completed": list(completed_reviews.values()),
            "tools": tool_values,
            "seconds": second_values,
            "citations": concept_citation_values,
            "alternatives": concept_alternative_values,
            "paired": paired,
            "models": [[*key, value] for key, value in configured_stage_models.items()],
        }

    result, malformed = _review_result(row, state_dir)
    if malformed:
        inventory["malformed_results"] += 1
        return finish()
    if result is None:
        return finish()
    inventory["saved_results"] += 1
    debug = core_trace.current_diagnostics(result)
    exported_findings = core_trace.findings_export(result)
    skipped = _skipped_result(result)
    if skipped:
        inventory["skipped_results"] += 1
    else:
        inventory["analyzed_reviews"] += 1

    review_id = _review_id(row)
    configured_stage_models.update(_configured_stage_models(review_id, debug))
    configured_stage_models.update(
        _configured_stage_models(_legacy_review_id(row), debug)
    )
    findings = _published_findings(result) or []
    concept = _concept_summary(debug)
    research_completed = _archaeology_research_completed(debug)
    coverage = _coverage_summary(debug)
    routing = _routing_summary(debug)
    cyber_refusals = _refusals(debug, "cyber_refusal")
    displayed_findings = report_findings(
        findings,
        core_trace.review_memory_export(result),
        head_sha=result.get("head_sha") or row["head"],
        verification_failed=(result.get("run") or {}).get("status") == "failed"
        or coverage["verification_status"] == "failed",
    )
    metrics = _saved_review_metrics(debug, result)
    report_name = _report_name(None, row, result)
    _collect_limit_runs(limit_runs, debug, result, row, report_name)
    health_runs.extend(health.stage_runs(debug, result, row, report_name))
    stage_runs.extend(_stage_runs(debug))
    stage_names.extend(sorted((debug or {}).get("stages") or {}))
    models.update(_configured_models(result))

    if not skipped:
        overview["saved_reviews"] += 1
        overview["cyber_refusal_reviews"] += bool(cyber_refusals)
        review_status = (result.get("run") or {}).get("status", "unknown")
        counts = overview["review_status"]
        counts[review_status] = counts.get(review_status, 0) + 1
        overview[
            "current_diagnostics_reviews"
            if debug
            else "diagnostics_unavailable_reviews"
        ] += 1
        if exported_findings is None:
            overview["findings_unavailable_reviews"] += 1
        else:
            overview["saved_findings"] += len(findings)
        overview["coverage"][coverage["status"]] += 1
        overview["context_coverage"][coverage["context_status"]] += 1
        overview["verification_status"][coverage["verification_status"]] += 1
        if exported_findings is not None:
            overview["attribution_coverage"][
                "complete" if _has_attribution(result, findings) else "missing"
            ] += 1
        if debug:
            _add_archaeology_counts(
                overview, research_completed, concept, row["status"] == "complete"
            )
        if row["status"] == "complete":
            overview["published_reviews"] += 1
            if exported_findings is not None:
                overview["published_findings"] += len(findings)
        if exported_findings is not None:
            _add_finding_counts(overview, findings)
        if debug:
            _add_stage_results(stages, debug, row, report_name)
        if routing.get("selected_tier"):
            routing_tiers[routing["selected_tier"]] += 1
        if debug:
            _add_adversarial_comparison(paired, debug)
        if metrics["tool_calls"] is not None:
            tool_values.append(metrics["tool_calls"])
        if metrics["model_seconds"] is not None:
            second_values.append(metrics["model_seconds"])
        if debug and concept["published_concern"]:
            concept_citation_values.append(concept["citation_count"])
            concept_alternative_values.append(concept["alternative_count"])

    record = {
        "repository_id": row.get("repo_id", "core"),
        "job_id": row["id"],
        "number": row["number"],
        "generation": row["generation"],
        "head": result.get("head_sha") or row["head"],
        "pr_title": _optional_string((result.get("run") or {}).get("pr_title")),
        "status": row["status"],
        "reviewed": _review_day(row, result),
        "review_status": (result.get("run") or {}).get("status", "unknown"),
        "job_attempts": row["attempts"],
        "recorded_failed_attempts": max(0, int(row["attempts"] or 0)),
        "cyber_refusals": cyber_refusals,
        "provider_refusals": _refusals(debug, "provider_refusal"),
        "provisional_findings": len(_provisional_findings(debug)),
        "skipped": skipped,
        "routing": routing,
        "profile": _optional_string(
            (debug.get("profile_selection") or {}).get("effective")
        )
        if debug
        else None,
        "coverage": coverage["status"],
        "context_coverage": coverage["context_status"],
        "verification_status": coverage["verification_status"],
        # Count what the report shows. Keep these display counts separate from
        # exported/published attribution metrics.
        "report_severities": dict(
            Counter(
                finding.get("severity")
                if isinstance(finding.get("severity"), str)
                else "unknown"
                for finding in displayed_findings
            )
        )
        if exported_findings is not None
        else None,
        "findings": {
            "export_status": "supported"
            if exported_findings is not None
            else "unsupported",
            "severities": dict(
                Counter(
                    (
                        finding.get("severity")
                        if isinstance(finding.get("severity"), str)
                        else "unknown"
                    )
                    for finding in findings
                )
            )
            if exported_findings is not None and row["status"] == "complete"
            else None,
            "saved": len(findings) if exported_findings is not None else None,
            "published": (len(findings) if row["status"] == "complete" else 0)
            if exported_findings is not None
            else None,
        },
        "archaeology": (
            {"research_completed": research_completed, **concept} if debug else None
        ),
        "runtime_metrics": core_trace.result_metrics(result) or {},
        "tool_calls": metrics["tool_calls"],
        "model_seconds": metrics["model_seconds"],
    }
    if report_name is not None:
        record["report_name"] = report_name
    review_records.append(record)
    review_time_records.append(
        {
            "day": _review_day(row, result),
            "verified": _verifier_completed(debug) if debug else None,
            "published_findings": (
                (len(findings) if row["status"] == "complete" else 0)
                if exported_findings is not None
                else None
            ),
        }
    )
    if row["status"] == "complete":
        completed_reviews[(row["number"], row["id"], row["generation"])] = {
            "number": row["number"],
            "repository_id": row.get("repo_id", "core"),
            "job_id": row["id"],
            "generation": row["generation"],
            "head": record["head"],
            "published_findings": (len(findings) if not skipped else 0)
            if exported_findings is not None
            else None,
            "finding_ids": sorted(_published_finding_ids(result)),
            "report_name": report_name,
        }
        completed_reviews_by_job[row["id"]] = completed_reviews[
            (row["number"], row["id"], row["generation"])
        ]
    return finish()


def _refresh_report_links(value, report_dir):
    if isinstance(value, dict):
        name = value.get("report_name")
        if name is not None:
            value["archive_name"] = name if (report_dir / name).is_file() else None
            if not (report_dir / "reports" / name).is_file():
                value["report_name"] = None
        for item in value.values():
            _refresh_report_links(item, report_dir)
    elif isinstance(value, list):
        for item in value:
            _refresh_report_links(item, report_dir)


def _review_result(row, state_dir):
    if row.get("review_result") is None:
        return None, False
    result = _parse_json(row["review_result"])
    if (
        not isinstance(result, dict)
        or type(result.get("schema_version")) is not int
        or result["schema_version"] != 1
    ):
        return None, True
    if state_dir is not None:
        try:
            result = evidence.resolve_job(state_dir, row, result)
        except evidence.EvidenceError:
            return None, True
    return result, False


def _skipped_result(result):
    run = result.get("run") if isinstance(result, dict) else None
    return isinstance(run, dict) and run.get("skipped") is True


def _review_id(row):
    return f"pr:{row.get('repo_id', 'core')}:{row['number']}:{row['id']}:{row['generation']}"


def _legacy_review_id(row):
    return f"pr:{row['number']}:{row['id']}:{row['generation']}"


def _published_findings(result):
    findings = core_trace.findings_export(result)
    if findings is None:
        return None
    return [item for item in findings if isinstance(item, dict)]


def _published_finding_ids(result):
    findings = core_trace.findings_export(result)
    if findings is None:
        return set()
    return {
        item["id"]
        for item in findings
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }


def _has_attribution(result, findings):
    if not findings:
        return True
    return all(
        isinstance(item.get("raised_by"), list)
        and isinstance(item.get("verified_by"), str)
        and isinstance(item.get("judged_by"), str)
        for item in findings
    )


def _concept_summary(debug):
    concept = core_trace.concept_assessment(debug)
    if not concept:
        return {"published_concern": False}
    verification = (
        concept.get("verification")
        if isinstance(concept.get("verification"), dict)
        else {}
    )
    assessment = (
        verification.get("assessment")
        if isinstance(verification.get("assessment"), dict)
        else None
    )
    alternatives = (
        assessment.get("alternatives") if isinstance(assessment, dict) else []
    )
    citations = list(
        assessment.get("citations") if isinstance(assessment, dict) else []
    )
    for alternative in alternatives if isinstance(alternatives, list) else []:
        if isinstance(alternative, dict) and isinstance(
            alternative.get("citations"), list
        ):
            citations.extend(alternative["citations"])
    status = (
        concept.get("status") if isinstance(concept.get("status"), str) else "unknown"
    )
    stage = concept.get("stage") if isinstance(concept.get("stage"), str) else None
    published_concern = core_trace.published_concept_concern(debug)
    return {
        "published_concern": published_concern,
        "status": status,
        "stage": stage,
        "citation_count": len(set(item for item in citations if isinstance(item, str))),
        "alternative_count": len(alternatives) if isinstance(alternatives, list) else 0,
    }


def _archaeology_research_completed(debug):
    for name, stage in (debug.get("stages") or {}).items():
        if not isinstance(stage, dict) or name != "archaeologist":
            continue
        if stage.get("status") == "completed":
            return True
    return False


def _add_archaeology_counts(overview, research_completed, concept, published):
    counts = overview["archaeology"]
    if research_completed:
        counts["research_completed"] += 1
    if "status" in concept:
        by_status = Counter(counts["assessment_status_counts"])
        by_status[concept["status"]] += 1
        counts["assessment_status_counts"] = dict(sorted(by_status.items()))
    if concept.get("published_concern"):
        counts["saved_concerns"] += 1
        if published:
            counts["published_concerns"] += 1


def _add_finding_counts(overview, findings):
    kinds = Counter(overview["finding_kinds"])
    severities = Counter(overview["finding_severities"])
    for finding in findings:
        kind = (
            finding.get("kind") if isinstance(finding.get("kind"), str) else "unknown"
        )
        severity = (
            finding.get("severity")
            if isinstance(finding.get("severity"), str)
            else "unknown"
        )
        kinds[kind] += 1
        severities[severity] += 1
    overview["finding_kinds"] = dict(sorted(kinds.items()))
    overview["finding_severities"] = dict(sorted(severities.items()))


def _saved_review_metrics(debug, result):
    if not debug:
        common = core_trace.result_metrics(result)
        if common is None:
            return {
                "tool_calls": None,
                "model_seconds": None,
            }
        return {
            "tool_calls": common.get("tool_calls"),
            "model_seconds": common.get("total_model_seconds"),
        }
    model_turns = 0
    tool_calls = 0
    model_seconds = Decimal("0")
    for stage in (debug.get("stages") or {}).values():
        if not isinstance(stage, dict):
            continue
        turns = stage.get("turns") if isinstance(stage.get("turns"), list) else []
        tools = stage.get("tools") if isinstance(stage.get("tools"), list) else []
        model_turns += len(turns)
        tool_calls += len(tools)
        for turn in turns:
            if isinstance(turn, dict) and isinstance(
                turn.get("elapsed_seconds"), (int, float)
            ):
                model_seconds += Decimal(str(turn["elapsed_seconds"]))
    return {
        "model_turns": model_turns,
        "tool_calls": tool_calls,
        "model_seconds": float(model_seconds),
    }


def _report_name(report_dir, row, result):
    head = result.get("head_sha")
    if not isinstance(head, str):
        return None
    name = config.RepositoryPaths(Path("."), row.get("repo_id", "core")).report_relpath(
        f"{row['number']}-{head}-{row['id']}-{row['generation']}.html"
    )
    return (
        name
        if report_dir is None or (report_dir / "reports" / name).is_file()
        else None
    )


def _engine_versions(result):
    engine = (result or {}).get("engine")
    engine = engine if isinstance(engine, dict) else {}
    return {name: engine.get(name) for name in ("code_sha256", "config_sha256")}


def _configured_models(result):
    """Return the model and effort configured for each profile's stages."""
    config = ((result.get("engine") or {}).get("config")) or {}
    models = {}
    for name in ("profile", "high_profile"):
        profile = config.get(name) or {}
        models[profile.get("name") or name] = {
            stage: [settings.get("model"), settings.get("reasoning_effort")]
            for stage, settings in (profile.get("stages") or {}).items()
        }
    return models
