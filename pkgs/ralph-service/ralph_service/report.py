"""Static public review reports."""

import hashlib
import html
import json
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

import nh3
from ralph.final_comment import SEVERITY_ORDER, render_report, severity_label
from markdown_it import MarkdownIt

from ralph import coverage as core_coverage, refusals
from ralph import trace as core_trace

from . import comments, config, formal_findings, review_usage, theme


REPORT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
ATTRIBUTION_FIELDS = (
    "finding_id",
    "title",
    "path",
    "line",
    "side",
    "commit",
    "parent",
    "candidate_ids",
    "raised_by",
    "raised_by_models",
    "verified_by",
    "verified_by_model",
    "judged_by",
    "judged_by_model",
    "edited_by",
    "edited_by_model",
)
FINDING_FIELDS = (
    "kind",
    "severity",
    "path",
    "line",
    "side",
    "commit",
    "parent",
    "title",
    "summary",
    "body",
)
CANDIDATE_FIELDS = (
    "kind",
    "path",
    "line",
    "side",
    "commit",
    "parent",
    "title",
    "claim",
    "consequence",
    "evidence",
    "correction",
    "uncertainty",
)
TOOL_FIELDS = (
    "name",
    "outcome",
    "evidence",
    "output_bytes",
    "output_sha256",
    "skipped",
    "hosted",
    "action_type",
    "retrieved_at",
    "frozen",
)
COVERAGE_KINDS = {
    "lost": "Stages that returned nothing usable",
    "withheld": "Malformed findings withheld",
    "limit": "Tool-call limit reached",
    "unavailable": "Evidence unavailable",
}
COVERAGE_STATUSES = {"complete", "partial", "failed", "unknown", "not_requested"}
COVERAGE_CATEGORIES = {"inspection", "context", "verification", "experiment"}
CONCEPT_FIELDS = (
    "status",
    "stage",
    "model",
    "problem",
    "goal",
    "baseline",
    "assessment",
    "proposed_review",
    "review_reason",
    "delivered_benefit",
    "relevant_history",
    "recommendation",
    "decisive_question",
    "technical_assumptions",
)
CONCEPT_ALTERNATIVE_FIELDS = (
    "name",
    "concept",
    "benefit",
    "cost",
    "unresolved",
    "provenance",
)
CONCEPT_CITATION_FIELDS = ("title", "url", "description")


def _scalar(value):
    return (
        value if value is None or isinstance(value, (str, int, float, bool)) else None
    )


def _filtered(record, fields):
    if not isinstance(record, dict):
        return {}
    return {key: record[key] for key in fields if _scalar(record.get(key)) is not None}


def _strings(value):
    return (
        [item for item in value if isinstance(item, str)]
        if isinstance(value, list)
        else []
    )


def _coverage_status(coverage):
    status = coverage.get("status") if isinstance(coverage, dict) else None
    return status if status in COVERAGE_STATUSES else "unknown"


def _text_or_strings(value):
    if isinstance(value, str):
        return value
    strings = _strings(value)
    return strings if strings else None


def _safe_http_url(url):
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or not parsed.hostname
    ):
        return None
    if parsed.username or parsed.password:
        return None
    return url


def _public_coverage(coverage):
    if not isinstance(coverage, dict):
        return None
    record = {
        "status": _coverage_status(coverage),
        "limitations": _strings(coverage.get("limitations")),
    }
    for key in ("context", "verification", "experiments"):
        child = coverage.get(key)
        if isinstance(child, dict):
            record[key] = {
                "status": _coverage_status(child),
                "limitations": _strings(child.get("limitations")),
            }
    issues = []
    for issue in coverage.get("issues") or []:
        if not isinstance(issue, dict):
            continue
        public = {}
        if isinstance(issue.get("stage"), str):
            public["stage"] = issue["stage"]
        category = issue.get("category")
        if category in COVERAGE_CATEGORIES:
            public["category"] = category
        if issue.get("kind") in COVERAGE_KINDS:
            public["kind"] = issue["kind"]
        if isinstance(issue.get("reason"), str):
            public["reason"] = issue["reason"]
        if public:
            issues.append(public)
    if issues:
        record["issues"] = issues
    notes = _strings(coverage.get("notes"))
    if notes:
        record["notes"] = notes
    return record


def _unknown_coverage():
    return {"status": "unknown", "limitations": []}


def _public_validation_errors(stage):
    errors = []
    for item in stage.get("validation_errors", []):
        if not isinstance(item, dict):
            continue
        record = {"candidate_ids": _strings(item.get("candidate_ids"))}
        if isinstance(item.get("error"), str):
            record["error"] = item["error"]
        errors.append(record)
    return errors


def _public_tools(stage):
    tools = []
    for tool in stage.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        record = _filtered(tool, TOOL_FIELDS)
        sources = []
        for source in tool.get("sources") or []:
            if isinstance(source, str):
                url = _safe_http_url(source)
                if url is not None:
                    sources.append(url)
            elif isinstance(source, dict):
                item = {
                    key: source[key]
                    for key in ("type", "title")
                    if isinstance(source.get(key), str)
                }
                url = _safe_http_url(source.get("url"))
                if url is not None:
                    item["url"] = url
                if item:
                    sources.append(item)
        if sources:
            record["sources"] = sources
        if record:
            tools.append(record)
    return tools


def public_limits(stage):
    """Export only numeric limit telemetry, never arbitrary debug fields."""
    public = {}
    limits = stage.get("limits")
    if not isinstance(limits, dict):
        return public
    for name in (
        "output_tokens",
        "tool_calls",
        "context_calls",
        "history_calls",
        "web_search_calls_per_response",
    ):
        value = limits.get(name)
        if not isinstance(value, dict):
            continue
        cap = value.get("limit")
        if type(cap) is not int or cap < 0:
            continue
        used = value.get("used")
        public[name] = {
            "limit": cap,
            "used": used if type(used) is int and used >= 0 else None,
            "hit": value.get("hit") if type(value.get("hit")) is bool else None,
        }
    return public


def _public_stages(debug):
    public = {}
    for name, stage in sorted((debug.get("stages") or {}).items()):
        if not isinstance(stage, dict):
            continue
        record = {}
        for key in (
            "model",
            "status",
            "reason",
            "error",
            "error_type",
            "error_message",
            "failure_kind",
            "validation_error",
            "incomplete_reason",
        ):
            if isinstance(stage.get(key), str):
                record[key] = stage[key]
        if kind := refusals.failure_kind(stage):
            record["failure_kind"] = kind
        if type(stage.get("http_status")) is int:
            record["http_status"] = stage["http_status"]
        if isinstance(stage.get("used_verified_wording"), bool):
            record["used_verified_wording"] = stage["used_verified_wording"]
        if isinstance(stage.get("required"), bool):
            record["required"] = stage["required"]
        if "limits" in stage:
            record["limits"] = public_limits(stage)
        research = stage.get("historical_research")
        if name == "historical_context" and isinstance(research, dict):
            record["historical_research"] = {
                key: research[key]
                for key in ("mode", "reason", "question")
                if isinstance(research.get(key), str)
            }
        profiles = _strings(stage.get("profiles"))
        if profiles:
            record["profiles"] = profiles
        coverage = _public_coverage(stage.get("coverage"))
        if coverage:
            record["coverage"] = coverage
        validation_errors = _public_validation_errors(stage)
        if validation_errors:
            record["validation_errors"] = validation_errors
        tools = _public_tools(stage)
        if tools:
            record["tools"] = tools
        raw_output = stage.get("raw_output")
        if isinstance(raw_output, str):
            record["raw_output"] = raw_output
        if name == "write_verifier":
            record["results"] = [
                {
                    **_filtered(item, ("finding_id", "outcome", "reason")),
                    "command_ids": _strings(item.get("command_ids")),
                }
                for item in stage.get("results", [])
                if isinstance(item, dict)
            ]
            execution = stage.get("execution")
            if isinstance(execution, dict):
                record["execution"] = {
                    **_filtered(
                        execution,
                        (
                            "head_sha",
                            "diff_base_sha",
                            "environment",
                            "fresh_workspace_per_command",
                        ),
                    ),
                    "errors": _strings(execution.get("errors")),
                    "commands": [
                        _filtered(
                            command,
                            (
                                "id",
                                "finding_id",
                                "side",
                                "revision",
                                "command",
                                "status",
                                "exit_code",
                                "output",
                                "patch",
                                "output_truncated",
                                "patch_truncated",
                                "capture_complete",
                                "error",
                            ),
                        )
                        for command in execution.get("commands", [])
                        if isinstance(command, dict)
                    ],
                }
        public[str(name)] = record
    return public


def _public_stage_outputs(debug):
    outputs = debug.get("stage_outputs") or {}
    return {
        str(name): output
        for name, output in sorted(outputs.items())
        if isinstance(output, str)
    }


def _public_attribution(debug):
    attribution = []
    for finding in core_trace.finding_attribution(debug):
        if not isinstance(finding, dict):
            continue
        record = _filtered(finding, ATTRIBUTION_FIELDS)
        for key in ("candidate_ids", "raised_by", "raised_by_models"):
            if key in finding:
                record[key] = _strings(finding[key])
        attribution.append(record)
    return attribution


def _public_finding(finding):
    if not isinstance(finding, dict):
        return None
    record = _filtered(finding, FINDING_FIELDS)
    if isinstance(finding.get("security"), dict):
        record["security"] = _filtered(
            finding["security"], ("classification", "reason")
        )
    return record


def _public_source_evidence(value):
    if not isinstance(value, list):
        return []
    return [
        _filtered(
            item,
            (
                "citation_id",
                "path",
                "line",
                "end_line",
                "side",
                "commit",
                "parent",
                "excerpt",
            ),
        )
        for item in value
        if isinstance(item, dict)
    ]


def _public_challenges(debug):
    records = core_trace.challenge_records(debug)
    if records is None:
        return None
    return [
        {
            **_filtered(
                record,
                (
                    "candidate_id",
                    "source",
                    "title",
                    "path",
                    "line",
                    "side",
                    "outcome",
                    "reason",
                    "verifier_disposition",
                    "verifier_reason",
                    "final_disposition",
                    "final_reason",
                    "finding_id",
                ),
            ),
            "source_evidence": _public_source_evidence(record.get("source_evidence")),
        }
        for record in records
    ]


def _public_decisions(debug):
    decisions = []
    for decision in debug.get("decisions", []):
        if not isinstance(decision, dict):
            continue
        record = {}
        record["candidate_ids"] = _strings(decision.get("candidate_ids"))
        for key in ("disposition", "reason"):
            if isinstance(decision.get(key), str):
                record[key] = decision[key]
        record["finding"] = _public_finding(decision.get("finding"))
        record["source_evidence"] = _public_source_evidence(
            decision.get("source_evidence")
        )
        decisions.append(record)
    return decisions


def _public_concept_citation(citation):
    if isinstance(citation, str):
        record = {"title": citation}
        url = _safe_http_url(citation)
        if url is not None:
            record["url"] = url
        return record
    if not isinstance(citation, dict):
        return None
    record = _filtered(citation, CONCEPT_CITATION_FIELDS)
    url = _safe_http_url(record.get("url"))
    if url is None:
        record.pop("url", None)
    else:
        record["url"] = url
    return record if record else None


def _public_historical_sources(value):
    if not isinstance(value, list):
        return []
    sources = []
    for source in value:
        if (
            not isinstance(source, dict)
            or (url := _safe_http_url(source.get("url"))) is None
        ):
            continue
        record = _filtered(source, ("source_id", "kind", "content", "truncated"))
        record["url"] = url
        record["notices"] = _strings(source.get("notices"))
        record["provenance"] = [
            {
                **_filtered(
                    origin, ("id", "title", "author", "created_at", "updated_at")
                ),
                "url": safe_url,
            }
            for origin in source.get("provenance", [])
            if isinstance(origin, dict)
            and (safe_url := _safe_http_url(origin.get("url"))) is not None
        ]
        sources.append(record)
    return sources


def _public_historical_context(debug):
    context = debug.get("historical_context")
    if not isinstance(context, dict):
        return None
    result = {"coverage": {"status": _coverage_status(context.get("coverage"))}}
    for field in (
        "documented_rationale",
        "inferred_rationale",
        "unresolved_disagreements",
    ):
        result[field] = [
            {
                "claim": item["claim"],
                "relevance": item["relevance"],
                "source_records": _public_historical_sources(
                    item.get("source_records")
                ),
                "citations": [
                    url
                    for citation in _strings(item.get("citations"))
                    if (url := _safe_http_url(citation)) is not None
                ],
            }
            for item in context.get(field, [])
            if isinstance(item, dict)
            and isinstance(item.get("claim"), str)
            and isinstance(item.get("relevance"), str)
        ]
    return result


def _public_concept_assessment(debug):
    assessment = core_trace.concept_assessment(debug)
    if not assessment:
        return None
    record = {}
    for key in ("status", "stage", "summary", "edited_by", "reason", "error_type"):
        if isinstance(assessment.get(key), str):
            record[key] = assessment[key]
    if isinstance(assessment.get("used_verified_wording"), bool):
        record["used_verified_wording"] = assessment["used_verified_wording"]
    coverage = _public_coverage(assessment.get("coverage"))
    if coverage:
        record["coverage"] = coverage
    candidate = _public_concept_brief(assessment.get("candidate"))
    if candidate:
        record["candidate"] = candidate
    verification = assessment.get("verification")
    verified = None
    if isinstance(verification, dict):
        public_verification = {}
        for key in ("disposition", "reason", "proposed_review", "review_reason"):
            if isinstance(verification.get(key), str):
                public_verification[key] = verification[key]
        verified = _public_concept_brief(verification.get("assessment"))
        if verified:
            public_verification["assessment"] = verified
        if public_verification:
            record["verification"] = public_verification
    if verified:
        record.update(verified)
    elif any(key in assessment for key in ("problem", "alternatives", "citations")):
        brief = _public_concept_brief(assessment)
        if brief:
            record.update(brief)
    return record or None


def _public_concept_brief(assessment):
    if not isinstance(assessment, dict):
        return None
    record = {}
    for key in CONCEPT_FIELDS:
        value = _text_or_strings(assessment.get(key))
        if value is not None:
            record[key] = value
    alternatives = []
    for alternative in assessment.get("alternatives") or []:
        if not isinstance(alternative, dict):
            continue
        public = {}
        for key in CONCEPT_ALTERNATIVE_FIELDS:
            value = _text_or_strings(alternative.get(key))
            if value is not None:
                public[key] = value
        citations = []
        for citation in alternative.get("citations") or []:
            public_citation = _public_concept_citation(citation)
            if public_citation:
                citations.append(public_citation)
        if citations:
            public["citations"] = citations
        if public:
            alternatives.append(public)
    if alternatives:
        record["alternatives"] = alternatives
    citations = []
    for citation in assessment.get("citations") or []:
        public = _public_concept_citation(citation)
        if public:
            citations.append(public)
    if citations:
        record["citations"] = citations
    return record or None


def _provisional_findings(debug):
    return [
        _filtered(item, FINDING_FIELDS) for item in comments.provisional_findings(debug)
    ]


def _public_record(
    number,
    result,
    report_id,
    *,
    repository_id="core",
    repository=None,
    repository_url=None,
    github_repository=None,
):
    debug = core_trace.current_diagnostics(result)
    engine = core_trace.result_engine(result)
    findings = core_trace.findings_export(result)
    metrics = core_trace.result_metrics(result)
    record = {
        "report_id": report_id,
        "repository_id": repository_id,
        "repository": repository or repository_id,
        "repository_url": _safe_http_url(repository_url),
        "github_repository": github_repository,
        "review_completed_at": (result.get("run") or {}).get("review_completed_at"),
        "elapsed_seconds": (result.get("run") or {}).get("elapsed_seconds"),
        "status": (result.get("run") or {}).get("status", "unknown"),
        "pr": number,
        "pr_title": (result.get("run") or {}).get("pr_title")
        if isinstance((result.get("run") or {}).get("pr_title"), str)
        else None,
        "base": result.get("base_sha"),
        "merge_sha": result.get("merge_sha"),
        "merge_conflict": (result.get("run") or {}).get("merge_conflict", False),
        "merge_base": result.get("merge_base"),
        "head": result.get("head_sha"),
        "review": result.get("content", ""),
        "engine": {
            key: engine.get(key) for key in ("name", "code_sha256", "config_sha256")
        },
        "findings_export_status": "supported"
        if findings is not None
        else "unsupported",
        "findings": comments.located_findings(result, findings),
        "review_memory": core_trace.review_memory_export(result),
        "actionable": (
            (result.get("output", {}).get("exports", {}) or {}).get("actionable")
            if isinstance(result.get("output"), dict)
            else None
        ),
        "metrics": metrics,
        "usage": (
            result.get("run", {}).get("usage")
            if isinstance(result.get("run"), dict)
            else None
        ),
        "notice": (
            "The review text is the engine's published assessment. Diagnostic "
            "records describe model activity and do not establish correctness."
        ),
    }
    exports = (result.get("output") or {}).get("exports") or {}
    assessment = exports.get("backport_assessment")
    if isinstance(assessment, dict):
        record["backport_assessment"] = {
            **_filtered(assessment, ("verdict", "summary")),
            **{
                key: _strings(assessment.get(key))
                for key in ("evidence", "required_fixes", "limitations")
            },
        }
    if debug:
        config = engine.get("config")
        profile = config.get("profile") if isinstance(config, dict) else None
        selection = debug.get("profile_selection") or {}
        record["profile_selection"] = {
            key: selection[key]
            for key in ("requested", "effective", "reason")
            if isinstance(selection.get(key), str)
        }
        if selection.get("effective") == "high" and isinstance(config, dict):
            profile = config.get("high_profile")
        stages = profile.get("stages") if isinstance(profile, dict) else None
        record["profile"] = profile.get("name") if isinstance(profile, dict) else None
        record["models"] = (
            {
                name: settings.get("model")
                for name, settings in stages.items()
                if isinstance(settings, dict)
            }
            if isinstance(stages, dict)
            else None
        )
        if record["models"] is not None:
            record["models"].update(
                (name, stage["model"])
                for name, stage in (debug.get("stages") or {}).items()
                if isinstance(stage, dict) and isinstance(stage.get("model"), str)
            )
        record["metrics"] = core_trace.review_metrics(debug)
        record["metrics"].update(metrics or {})
        record["coverage"] = (
            _public_coverage(debug.get("coverage")) or _unknown_coverage()
        )
        record["stages"] = _public_stages(debug)
        record["stage_outputs"] = _public_stage_outputs(debug)
        record["stage_metrics"] = core_trace.stage_metrics(debug)
        record["concept_assessment"] = _public_concept_assessment(debug)
        record["historical_context"] = _public_historical_context(debug)
        record["draft"] = (debug.get("routing") or {}).get("mode") == "draft"
        record["finding_attribution"] = _public_attribution(debug)
        record["provisional_findings"] = comments.located_findings(
            result, _provisional_findings(debug)
        )
        record["decisions"] = _public_decisions(debug)
        record["challenges"] = _public_challenges(debug)
    return record


def _escape(value):
    return html.escape("" if value is None else str(value))


def _escape_with_code(value):
    return re.sub(r"`([^`\n]+)`", r"<code>\1</code>", _escape(value))


def _summary_list(items):
    return "".join(f"<li>{_escape(item)}</li>" for item in items)


def _coverage_causes_html(coverage):
    stages = {}
    for issue in coverage.get("issues") or []:
        names = stages.setdefault(issue.get("kind"), [])
        if issue.get("stage") and issue["stage"] not in names:
            names.append(issue["stage"])
    causes = [
        f"{label}: {', '.join(stages[kind])}"
        for kind, label in COVERAGE_KINDS.items()
        if stages.get(kind)
    ]
    return f"<ul>{_summary_list(causes)}</ul>" if causes else ""


def _coverage_html(coverage, detailed=False):
    if not isinstance(coverage, dict):
        return "<p>No coverage summary was recorded.</p>"
    limitations = coverage.get("limitations") or []
    status = coverage.get("status", "unknown")
    if not detailed and not any(
        key in coverage for key in ("context", "verification", "issues", "notes")
    ):
        if limitations:
            return (
                f"<p>Status: <strong>{_escape(status)}</strong></p>"
                f"<ul>{_summary_list(limitations)}</ul>"
            )
        return f"<p>Status: <strong>{_escape(status)}</strong>. No limitations recorded.</p>"
    parts = [
        f"<p>Code review status: <strong>{_escape(status)}</strong></p>",
        _coverage_causes_html(coverage),
    ]
    if limitations:
        parts.append(f"<ul>{_summary_list(limitations)}</ul>")
    else:
        parts.append("<p>No code review limitations recorded.</p>")
    for key, label in (
        ("context", "Historical context"),
        ("verification", "Verification"),
        ("experiments", "Optional experiments"),
    ):
        if key == "experiments" and key not in coverage:
            continue
        child = coverage.get(key) if isinstance(coverage.get(key), dict) else {}
        child_status = child.get("status", "unknown")
        child_limits = child.get("limitations") or []
        parts.append(f"<p>{label} status: <strong>{_escape(child_status)}</strong></p>")
        if child_limits:
            parts.append(f"<ul>{_summary_list(child_limits)}</ul>")
        else:
            parts.append(f"<p>No {label.lower()} limitations recorded.</p>")
    notes = coverage.get("notes") or []
    if notes:
        parts.append("<p>Scope notes:</p>")
        parts.append(f"<ul>{_summary_list(notes)}</ul>")
    return "".join(parts)


def _findings_html(attribution):
    if not attribution:
        return "<p>No verified finding attribution was recorded.</p>"
    entries = []
    for finding in attribution:
        location = ""
        if finding.get("path") and finding.get("line") and finding.get("side"):
            location = f"{finding['path']}:{finding['line']} ({finding['side']})"
        details = "".join(
            f"{label}: {_escape(value)}<br>"
            for label, value in (
                ("Raised by", ", ".join(finding.get("raised_by") or [])),
                ("Candidates", ", ".join(finding.get("candidate_ids") or [])),
                ("Verified by", finding.get("verified_by")),
                ("Judged by", finding.get("judged_by")),
                ("Edited by", finding.get("edited_by")),
            )
            if value
        )
        entries.append(
            f"<details><summary>{_escape_with_code(finding.get('title'))}"
            f'<span class="entry-note">{_escape(finding.get("finding_id"))} '
            f"{_escape(location)}</span></summary><p>{details}</p></details>"
        )
    return "".join(entries)


def _json_html(value):
    return f"<pre>{_escape(json.dumps(value, ensure_ascii=False, indent=2))}</pre>"


def _source_evidence_html(evidence):
    citations = []
    for item in evidence:
        location = item.get("path") or "Unknown source"
        if item.get("line") is not None:
            location += f":{item['line']}"
            if item.get("end_line") not in (None, item["line"]):
                location += f"-{item['end_line']}"
        version = " ".join(
            part for part in (item.get("side"), (item.get("commit") or "")[:12]) if part
        )
        if version:
            location += f" ({version})"
        citations.append(
            f"<details><summary>{_escape(location)}</summary>"
            f"<pre>{_escape(item.get('excerpt'))}</pre></details>"
        )
    return "".join(citations)


def _paragraphs(record, keys):
    paragraphs = []
    for key, label in keys:
        value = record.get(key)
        if isinstance(value, str) and value:
            paragraphs.append(
                f"<p><strong>{_escape(label)}:</strong> {_escape(value)}</p>"
            )
    return "".join(paragraphs)


def _concept_value_html(value):
    if isinstance(value, list):
        return "<ul>" + "".join(f"<li>{_escape(item)}</li>" for item in value) + "</ul>"
    return _escape(value)


def _concept_assessment_html(assessment):
    if not isinstance(assessment, dict) or not assessment:
        return "<p>No conceptual concern was recorded.</p>"
    verification = (
        assessment.get("verification")
        if isinstance(assessment.get("verification"), dict)
        else {}
    )
    brief = verification.get("assessment")
    if not isinstance(brief, dict):
        brief = (
            assessment.get("candidate")
            if isinstance(assessment.get("candidate"), dict)
            else {}
        )
    body = _paragraphs(
        assessment,
        (
            ("status", "Status"),
            ("summary", "Published summary"),
        ),
    )
    candidate = assessment.get("candidate") or {}
    if candidate.get("proposed_review") or verification.get("proposed_review"):
        body += (
            "<p>Review recommendations are advisory and do not stop code review.</p>"
        )
        body += _paragraphs(
            candidate,
            (
                ("assessment", "Initial concept assessment"),
                ("proposed_review", "Initial review recommendation"),
                ("review_reason", "Initial review reason"),
            ),
        )
    body += _paragraphs(
        verification,
        (
            ("disposition", "Verifier disposition"),
            ("reason", "Verifier reason"),
            ("proposed_review", "Verified review recommendation"),
            ("review_reason", "Verified review reason"),
        ),
    )
    body += _paragraphs(
        brief,
        (
            ("recommendation", "Recommendation"),
            ("problem", "Problem"),
            ("goal", "Higher-level goal"),
            ("baseline", "Baseline"),
            ("delivered_benefit", "Delivered benefit"),
            ("relevant_history", "Relevant history"),
            ("decisive_question", "Question that could change this"),
            ("technical_assumptions", "Technical assumptions"),
        ),
    )
    alternatives = (
        brief.get("alternatives") if isinstance(brief.get("alternatives"), list) else []
    )
    if alternatives:
        entries = []
        for alternative in alternatives:
            if not isinstance(alternative, dict):
                continue
            details = []
            for key, label in (
                ("concept", "Concept"),
                ("benefit", "Benefit"),
                ("cost", "Cost"),
                ("unresolved", "Unresolved"),
            ):
                if alternative.get(key):
                    details.append(
                        f"<p><strong>{_escape(label)}:</strong> "
                        f"{_concept_value_html(alternative[key])}</p>"
                    )
            entries.append(
                f"<details><summary>{_escape(alternative.get('name'))}"
                f'<span class="entry-note">{_escape(alternative.get("provenance"))}'
                f"</span></summary>{''.join(details)}</details>"
            )
        if entries:
            body += f"<h3>Alternatives</h3>{''.join(entries)}"
    sources = brief.get("citations") if isinstance(brief.get("citations"), list) else []
    links = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        title = source.get("title") or source.get("url") or source.get("description")
        if not title:
            continue
        if source.get("url"):
            label = f'<a href="{_escape(source["url"])}">{_escape(title)}</a>'
        else:
            label = _escape(title)
        description = source.get("description")
        links.append(
            f"<li>{label}{': ' + _escape(description) if description else ''}</li>"
        )
    if links:
        body += f"<h3>Sources</h3><ul>{''.join(links)}</ul>"
    return body or "<p>No conceptual concern was recorded.</p>"


def _reply_json(text):
    try:
        return json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return None


def _finding_detail(finding, index):
    if not isinstance(finding, dict):
        return ""
    title = finding.get("title") or f"Finding {index}"
    location = ""
    if finding.get("path") and finding.get("line") and finding.get("side"):
        location = f" {finding['path']}:{finding['line']} ({finding['side']})"
    rows = []
    for key in (
        "claim",
        "consequence",
        "evidence",
        "correction",
        "uncertainty",
        "summary",
        "body",
    ):
        if finding.get(key):
            rows.append(
                f"<p><strong>{_escape(key.title())}:</strong> {_escape(finding[key])}</p>"
            )
    return (
        f"<details><summary>{_escape_with_code(title)}{_escape(location)}</summary>"
        f"{''.join(rows)}</details>"
    )


def _parsed_findings_html(parsed):
    if not isinstance(parsed, dict) or not isinstance(parsed.get("findings"), list):
        return ""
    findings = [
        _filtered(finding, CANDIDATE_FIELDS + FINDING_FIELDS)
        for finding in parsed["findings"]
    ]
    details = "".join(
        _finding_detail(finding, index)
        for index, finding in enumerate(findings, 1)
        if finding
    )
    return f"<h4>Parsed Findings</h4>{details}" if details else ""


def _reply_html(text):
    parsed = _reply_json(text)
    if parsed is None:
        return f"<pre>{_escape(text)}</pre>"
    return (
        f"{_parsed_findings_html(parsed)}"
        f"<h4>Formatted JSON</h4>{_json_html(parsed)}"
        f"<details><summary>Raw full reply</summary><pre>{_escape(text)}</pre></details>"
    )


def _decisions_html(decisions):
    if not decisions:
        return "<p>No final decisions were recorded.</p>"
    sections = []
    for index, decision in enumerate(decisions, 1):
        finding = decision.get("finding") or {}
        finding_html = ""
        if finding:
            location = ""
            if finding.get("path") and finding.get("line") and finding.get("side"):
                location = f"{finding['path']}:{finding['line']} ({finding['side']})"
            finding_html = (
                f"<p><strong>{_escape_with_code(finding.get('title'))}</strong>"
                f" {_escape(location)}</p>"
                f"<p>{_escape(finding.get('summary'))}</p>"
                f"<pre>{_escape(finding.get('body'))}</pre>"
            )
        sections.append(
            f"<details><summary>Decision {index}: "
            f"{_escape(decision.get('disposition'))}</summary>"
            f"<p>Candidates: {_escape(', '.join(decision.get('candidate_ids') or []))}</p>"
            f"<p>{_escape(decision.get('reason'))}</p>"
            f"{finding_html}"
            + (
                "<details><summary>Source evidence</summary>"
                + _source_evidence_html(decision["source_evidence"])
                + "</details>"
                if decision.get("source_evidence")
                else ""
            )
            + "</details>"
        )
    return "".join(sections)


def _challenges_html(records):
    if records is None:
        return (
            "<p>Candidate-challenge tracking is unavailable for this saved report.</p>"
        )
    if not records:
        return "<p>No candidates required challenge.</p>"
    labels = {
        "refuted": "Refuted",
        "not_refuted": "Not refuted",
        "unresolved": "Unresolved",
        "supported": "Supported",
        "publish": "Approved for publication",
        "drop": "Dropped",
    }
    refuted = [record for record in records if record["outcome"] == "refuted"]
    approved = sum(record.get("final_disposition") == "publish" for record in refuted)
    entries = []
    for record in records:
        location = (
            f"{record['path']}:{record.get('line', '')} ({record.get('side', '')})"
            if record.get("path")
            else ""
        )
        outcomes = []
        reasons = []
        for step, disposition, reason, evidence in (
            (
                "Challenger",
                record["outcome"],
                record.get("reason"),
                record.get("source_evidence"),
            ),
            (
                "Source verification",
                record.get("verifier_disposition"),
                record.get("verifier_reason"),
                None,
            ),
            (
                "Final decision",
                record.get("final_disposition"),
                record.get("final_reason"),
                None,
            ),
        ):
            label = labels.get(disposition, "Unassessed")
            if disposition == "publish" and record["outcome"] == "refuted":
                label = "Refuted, then approved"
            outcomes.append(label)
            reasons.append(
                f"<p><strong>{step}: {_escape(label)}.</strong> "
                f"{_escape(reason or 'No decision was recorded.')}</p>"
                + _source_evidence_html(evidence or [])
            )
        entries.append(
            f"<details><summary>{_escape_with_code(record['title'])}"
            f'<span class="entry-note">{_escape(record["candidate_id"])} '
            f"{_escape(location)}<br>{_escape(' → '.join(outcomes))}</span></summary>"
            f"{''.join(reasons)}</details>"
        )
    return (
        f"<p>{len(records)} candidates; {len(refuted)} refutations; "
        f"{approved} refutations followed by publication approval.</p>"
        "<p>Counts refer to candidates; several candidates may become one finding. "
        "Downstream decisions show agreement between agents. They do not establish "
        "correctness or confirm delivery.</p>"
        f"{''.join(entries)}"
    )


def _stage_marker(stage):
    return {
        "completed": "ok",
        "skipped": "skip",
        "failed": "fail",
        "invalid": "fail",
        "pending": "wait",
        "running": "wait",
    }.get(stage.get("status"), "unknown")


def _stage_table(stages, stage_metrics):
    if not stages:
        return "<p>No stage records were saved.</p>"

    def count(value):
        return f"{value:,}" if type(value) is int else "—"

    rows = []
    for name, stage in sorted(
        stages.items(), key=lambda item: _stage_marker(item[1]) in ("ok", "skip")
    ):
        metrics = stage_metrics.get(name) or {}
        seconds = metrics.get("total_model_seconds")
        duration = f"{seconds:.2f}s" if type(seconds) in (float, int) else "—"
        status = stage.get("failure_kind") or stage.get("status", "unknown")
        rows.append(
            f'<tr><th scope="row"><a href="#stage-{quote(name, safe="")}">{_escape(name)}</a></th>'
            f'<td class="stage-status {_stage_marker(stage)}">{_escape(status)}</td>'
            f"<td>{_escape(stage.get('model') or '—')}</td>"
            f"<td>{count(metrics.get('model_turns'))}</td>"
            f"<td>{count(metrics.get('tool_calls'))}</td>"
            f"<td>{duration}</td>"
            f"<td>{count(metrics.get('total_input_tokens'))}</td>"
            f"<td>{count(metrics.get('total_output_tokens'))}</td></tr>"
        )
    return (
        '<div class="stage-table-wrap"><table class="stage-table"><thead><tr>'
        "<th>Stage</th><th>Status</th><th>Model</th><th>Turns</th><th>Tools</th>"
        "<th>Model time</th><th>Input tokens</th><th>Output tokens</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
    )


def _stage_html(name, stage, stage_output):
    title = f"{name}: {stage.get('status', 'unknown')}"
    if stage.get("model"):
        title += f" ({stage['model']})"
    marker = _stage_marker(stage)
    label = {"ok": " OK ", "unknown": " ?? "}.get(marker, marker.upper())
    raw_output = stage.get("raw_output")
    output_blocks = []
    if raw_output is not None:
        output_blocks.append(("<h4>Raw Output</h4>", raw_output))
    if stage_output is not None and stage_output != raw_output:
        output_blocks.append(("<h4>Stage Output</h4>", stage_output))
    outputs = "".join(
        f"{heading}{_reply_html(text)}" for heading, text in output_blocks
    )
    coverage = (
        _coverage_html(stage["coverage"])
        if isinstance(stage.get("coverage"), dict)
        else ""
    )
    error = _paragraphs(stage, (("error_message", "Error"),))
    if "http_status" in stage:
        error = f"<p>HTTP status: {_escape(stage['http_status'])}</p>" + error
    experiments = ""
    if name == "write_verifier":
        experiments = (
            "<h4>Experiment evidence</h4>"
            "<p>Experiments inform the final Major check. Inconclusive results "
            "do not prevent publication based on source evidence.</p>"
            + _json_html(
                {
                    "results": stage.get("results", []),
                    "execution": stage.get("execution", {}),
                }
            )
        )
    return (
        f'<details><summary><span class="stage-status {marker}">[{label}]</span> '
        f"{_escape(title)}</summary>"
        f'<div id="stage-{_escape(name)}"><a href="#stages">Back to stages</a></div>'
        f"{error}"
        f"{coverage}"
        f"{outputs}"
        f"{experiments}"
        f"<details><summary>Stage metadata</summary>{_json_html({key: value for key, value in stage.items() if key not in {'raw_output', 'execution', 'results'}})}</details>"
        "</details>"
    )


def _pr_link(record):
    label = f"PR #{record['pr']}"
    base = _source_repository_url(record)
    if base is None:
        return _escape(label)
    url = config.pull_request_url(base, record["pr"])
    return f'<a href="{_escape(url)}">{label}</a>'


def _html_archive(record, json_name, report_url, *, formal_section=None):
    verification_url = _safe_http_url((formal_section or {}).get("report_url"))
    if formal_section and not verification_url:
        verification_url = report_url + "#formal-verification"
    status = record.get("status", "unknown")
    outcome = (
        '<p class="notice"><strong>Review failed.</strong> '
        "Verified findings and review history may still be present.</p>"
        if status == "failed"
        else f"<p>Review status: <strong>{_escape(status)}</strong></p>"
    )
    profile = (
        f"<p>Review profile: {_escape(record['profile'])}</p>"
        if record.get("profile")
        else ""
    )
    selection = record.get("profile_selection") or {}
    if selection.get("requested") != selection.get("effective"):
        profile += (
            f"<p>Requested profile: {_escape(selection.get('requested', ''))}. "
            f"{_escape(selection.get('reason', ''))}</p>"
        )
    stages = record.get("stages", {})
    stage_outputs = record.get("stage_outputs", {})
    stage_sections = "".join(
        _stage_html(name, stage, stage_outputs.get(name))
        for name, stage in stages.items()
    )
    orphan_outputs = "".join(
        f"<details><summary>{_escape(name)}: stage output</summary>"
        f"<pre>{_escape(output)}</pre></details>"
        for name, output in stage_outputs.items()
        if name not in stages
    )
    if "stages" in record:
        engine_sections = f"""
<section id="stages"><h2>Stages</h2>
{_stage_table(stages, record.get("stage_metrics") or {})}</section>
<details><summary>Concept and Approach</summary>
{_concept_assessment_html(record.get("concept_assessment"))}</details>
<details><summary>Findings</summary>
{_findings_html(record.get("finding_attribution") or [])}</details>
<details><summary>Challenger outcomes</summary>
<section id="challenger">{_challenges_html(record.get("challenges"))}</section></details>
<details><summary>Final Decisions</summary>
{_decisions_html(record.get("decisions") or [])}</details>
<details><summary>Agent Outputs</summary>{stage_sections}{orphan_outputs}</details>
"""
    else:
        engine_sections = f"<section><h2>Findings export</h2>{_export_findings_html(record)}</section>"
    if record.get("backport_assessment"):
        engine_sections = (
            "<details><summary>Backport assessment</summary>"
            + _json_html(record["backport_assessment"])
            + "</details>"
            + engine_sections
        )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Run archive PR #{_escape(record["pr"])}</title>
<link rel="stylesheet" href="theme.css">
<link rel="stylesheet" href="{_report_stylesheet_url()}">
<script src="theme.js" defer></script>
</head>
<body>
{theme.BUTTON}
<header>
{
        theme.run_nav(
            "Execution",
            review=report_url,
            verification=verification_url,
            history=f"{record['pr']}/#run-{record.get('report_id', '')}",
        )
    }
<h1>Execution</h1>
<p>{_escape(record.get("repository") or record.get("repository_id") or "core")} · {
        _pr_link(record)
    } · {_escape_with_code(record.get("pr_title") or "")}</p>
{outcome}
<details><summary>Revisions and profile</summary>
<p>Head: <code>{_escape(record["head"])}</code><br>
Target: <code>{_escape(record["base"])}</code>
{_merge_metadata(record, full=True)}</p>
{profile}</details>
<p><a href="{_escape(json_name)}" download>Download run JSON</a> · <a href="{
        "../" if record.get("repository_id", "core") != "core" else ""
    }stats/">Review statistics</a></p>
</header>
<p class="notice">{_escape(record["notice"])}</p>
<p>{_escape(review_usage.summary(record))}</p>
<details><summary>Coverage · {
        _escape((record.get("coverage") or {}).get("status", "unknown"))
    }</summary>
<section id="coverage">{
        _coverage_html(record.get("coverage"), detailed=True)
    }</section></details>
{engine_sections}
{
        "<details><summary>Previous findings and replies</summary>"
        + _json_html(record["review_memory"])
        + "</details>"
        if record.get("review_memory")
        else ""
    }
<details><summary>Usage</summary>
{
        _json_html(
            {
                "metrics": record["metrics"],
                "stage_metrics": record.get("stage_metrics"),
                "usage": record.get("usage"),
            }
        )
    }
</details>
</body>
</html>
"""


def _source_repository_url(record):
    upstream = record.get("github_repository")
    if isinstance(upstream, str) and re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", upstream
    ):
        return f"https://github.com/{upstream}"
    return _safe_http_url(record.get("repository_url"))


def _merge_metadata(record, *, full=False):
    merge = record.get("merge_sha")
    if not merge:
        return ""
    if full:
        return (
            f"<br>Merge: <code>{_escape(merge)}</code>"
            f"<br>Merge base: <code>{_escape(record.get('merge_base'))}</code>"
        )
    return f" · Merge: <code>{_escape(merge[:12])}</code>"


def _commit_link(record, sha):
    if not isinstance(sha, str) or not sha:
        return "unknown"
    label = f"<code>{_escape(sha[:12])}</code>"
    repository_url = _source_repository_url(record)
    if not repository_url:
        return label
    url = f"{repository_url.rstrip('/')}/commit/{quote(sha, safe='')}"
    return f'<a href="{_escape(url)}">{label}</a>'


def refusal_notice(debug):
    """Explain refused stages without exposing provider payloads or review prose."""
    consequences = {
        "router": "The conservative full-review plan was used.",
        "challenger": "Challenges remain unresolved; source verification can continue.",
        "write_verifier": "Experiments remain incomplete; static verification can continue.",
        "verifier": "Source verification is unavailable; candidates remain unverified.",
        "judge": "The final assessment is unavailable.",
        "backport_assessment": "Backport fidelity remains unassessed.",
    }
    lines = []
    for name, stage in (debug.get("stages") or {}).items():
        if stage.get("status") not in {"failed", "invalid"}:
            continue
        kind = refusals.failure_kind(stage)
        if kind is None:
            continue
        consequence = consequences.get(name) or (
            "This advisory context is unavailable."
            if core_coverage.is_context_stage(name)
            else "These inspection checks remain incomplete."
        )
        # Stage names are internal identifiers, not provider-supplied prose.
        label = re.sub(r"[^a-zA-Z0-9_-]", "?", name)[:80]
        lines.append(f"{label}: {refusals.description(kind)} {consequence}")
    return "\n".join(lines)


def _failure_reason(record, verification):
    stage_labels = {
        "verifier": "source verification",
        "judge": "the final assessment",
        "backport_assessment": "backport assessment",
    }
    for name, stage in (record.get("stages") or {}).items():
        if stage.get("status") in {"failed", "invalid"} and name in stage_labels:
            return f"Review failed during {stage_labels[name]}."
    if verification.get("status") == "failed":
        return "Review failed because required verification did not complete."
    return "Review failed before an assessment could be completed."


def _feedback_form(finding, index):
    finding_id = _escape(finding["id"])
    return f"""<form class="finding-feedback" data-finding-id="{finding_id}" hidden>
<fieldset disabled>
<legend>Was this finding useful?</legend>
<div class="feedback-votes">
<button type="button" data-vote="1" aria-pressed="false" aria-label="Useful">+1<span data-count="up"></span></button>
<button type="button" data-vote="-1" aria-pressed="false" aria-label="Not useful">-1<span data-count="down"></span></button>
<span class="feedback-selection"></span>
</div>
<details class="feedback-explanation">
<summary>Why? <span class="feedback-optional">Optional</span></summary>
<label for="feedback-comment-{index}">What made this finding useful or unhelpful?</label>
<textarea id="feedback-comment-{index}" name="comment" maxlength="2000" rows="3" placeholder="For example, the PR description already explains this tradeoff."></textarea>
<p class="feedback-hint">Your explanation is private feedback for maintainers. Votes are anonymous and remembered in this browser.</p>
<button type="submit">Save explanation</button>
</details>
<button type="button" class="feedback-remove" hidden>Remove feedback</button>
</fieldset>
<p class="feedback-status" role="status" aria-live="polite"></p>
</form>"""


def formal_locations(trace_data):
    fields = ("candidate_id", "path", "line", "head_line", "provenance")
    return [
        _filtered(item, fields) for item in trace_data.get("surviving_findings") or []
    ]


def _formal_banner(section):
    verdict = section.get("status")
    styles = {
        "Bugs found": "bugs",
        "Incomplete": "incomplete",
        "No surviving findings": "neutral",
        "In progress": "pending",
        "Cancelled": "cancelled",
    }
    if verdict not in styles:
        return ""
    links = f'<a href="#formal-verification">Formal verification · {verdict}</a>'
    if verdict == "Bugs found":
        links = (
            "<strong>Formal verification · Bugs found</strong>"
            ' <a href="#formal-verification">View formal findings ↓</a>'
        )
        if url := _safe_http_url(section.get("report_url")):
            links += f' <a href="{_escape(url)}">Full verification report</a>'
    verification = section.get("verification")
    if not verification and verdict in ("No surviving findings", "Bugs found"):
        links += ' <span class="check-coverage">Structured checks unavailable</span>'
    if verification:
        label = (
            "Required checks passed"
            if verification["complete"]
            else "Verification incomplete"
        )
        links += f' <span class="check-coverage">{label} · reported by Pass 1</span>'
    return f'<div class="formal-verdict {styles[verdict]}">{links}</div>'


def _html_report(
    record, archive_url, history_url, *, github_repository=None, formal_section=None
):
    if github_repository and not record.get("github_repository"):
        record = {**record, "github_repository": github_repository}
    status = record.get("status", "unknown")
    coverage = record.get("coverage") or {}
    verification = coverage.get("verification") or {}
    failed = status == "failed" or verification.get("status") == "failed"
    incomplete = (
        coverage.get("status") != "complete" or verification.get("status") != "complete"
    )
    formal_section = formal_section or {}
    verification_url = _safe_http_url(formal_section.get("report_url"))
    nearby = formal_findings.nearby_links(
        record, formal_section.get("findings") or [], verification_url
    )
    finding_markers = {}
    finding_links = []

    def finding_marker(markup):
        # Substitute trusted controls only after sanitizing all review prose.
        marker = "ralphfinding" + secrets.token_hex(24)
        finding_markers[marker] = markup
        return "\n\n" + marker + "\n\n"

    def finding_prefix(finding):
        if not finding.get("id"):
            return ""
        anchor = "finding-" + finding["id"]
        href = "#" + quote(anchor, safe="")
        title = finding.get("presented_title") or finding["title"]
        severity = _escape(finding["severity"])
        finding_links.append(
            f'<li><span class="severity-tag {severity}">[{severity}]</span> '
            f'<a href="{href}">{_escape_with_code(title)}</a></li>'
        )
        return finding_marker(
            f'<section id="{_escape(anchor)}" class="report-finding">'
            f'<a class="finding-permalink" href="{href}" '
            f'aria-label="Link to {_escape(title)}">Link</a>'
        )

    def finding_suffix(finding):
        if not finding.get("id"):
            return ""
        return finding_marker(
            nearby.get(finding["id"], "")
            + _feedback_form(finding, len(finding_markers))
            + '</section><hr class="finding-divider">'
        )

    verdict = formal_section.get("status")
    formal_detail = ""
    if formal_section:
        markdown = formal_section["markdown"].replace(
            "### Formal verification (TLA+):", "### Formal verification:", 1
        )
        detail = formal_findings.annotate(markdown, record)
        verification_url = verification_url or "#formal-verification"
        formal_detail = (
            finding_marker(
                '<section id="formal-verification" class="report-finding">'
                '<a class="finding-permalink" href="#formal-verification" '
                'aria-label="Link to this section">Link</a>'
            )
            + detail.strip().removeprefix("#")
            + finding_marker("</section>")
        )
    notice = refusal_notice(record)
    warning = ""
    if notice:
        label = "Coverage incomplete" if incomplete else "Review limitations"
        warning = f"[{label}](#review-limitations)"
    elif incomplete and coverage:
        warning = f"[Coverage incomplete](<{archive_url}#coverage>)"
    promoted = ""
    concept = record.get("concept_assessment") or {}
    backport = record.get("backport_assessment")
    if record.get("merge_conflict"):
        review = "Review skipped because the PR conflicts with the target branch."
    elif record.get("findings_export_status") != "supported":
        review = "No approved findings export is available. See Execution."
        if failed:
            review = "Review failed. " + review
    else:
        if verdict == "Bugs found":
            promoted = formal_detail
        review = render_report(
            record["findings"],
            limitations=("incomplete",) if incomplete else (),
            concept_summary=concept.get("summary")
            if concept.get("status") == "verified"
            else None,
            backport=backport if not failed else None,
            review_memory=record.get("review_memory"),
            verification_failed=failed,
            failure_reason=_failure_reason(record, verification) if failed else None,
            repository_url=_source_repository_url(record),
            tree="blob" if record.get("github_repository") else "src/commit",
            base_sha=record.get("base"),
            head_sha=record["head"],
            coverage_url=archive_url + "#coverage",
            finding_prefix=finding_prefix,
            finding_suffix=finding_suffix,
            formal_findings=promoted,
            overview_notice=warning,
            historical_context=record.get("historical_context"),
            draft=record.get("draft") is True,
        )
    provisional = record.get("provisional_findings") or []
    if failed and provisional:
        review += (
            "\n\n## Provisional findings\n\n"
            "The final assessment failed. These findings passed source verification "
            "but have not received final adjudication. Severity and publication "
            "suitability remain provisional. The review remains failed.\n\n"
            + render_report(
                provisional,
                repository_url=_source_repository_url(record),
                tree="blob" if record.get("github_repository") else "src/commit",
                base_sha=record.get("base"),
                head_sha=record["head"],
            )
        )
    if formal_detail and not promoted:
        review += formal_detail
    if notice:
        review += (
            finding_marker('<section id="review-limitations">')
            + "## Review limitations\n\n"
            + "\n\n".join(notice.splitlines())
            + finding_marker("</section>")
        )
    content = nh3.clean(
        MarkdownIt("commonmark")
        .enable(["table", "strikethrough"])
        .disable("html_inline")
        .render(review)
    )
    for severity in SEVERITY_ORDER:
        content = content.replace(
            severity_label(severity),
            f'<span class="severity-tag {severity}">[{severity}]</span>',
        )
    for marker, markup in finding_markers.items():
        content = content.replace(f"<p>{marker}</p>", markup)
    navigation = ""
    if verdict == "Bugs found":
        count = len(formal_section.get("findings") or [])
        label = f"Formal findings ({count})" if count else "Formal findings"
        finding_links.insert(0, f'<li><a href="#formal-verification">{label}</a></li>')
    if len(finding_links) >= 5:
        navigation = (
            '<nav aria-label="Findings"><details>'
            f"<summary>Jump to a finding ({len(finding_links)})</summary>"
            f"<ol>{''.join(finding_links)}</ol></details></nav>"
        )
    usage = review_usage.summary(record)
    feedback_url = (
        "/feedback/"
        + quote(record.get("repository_id") or "core", safe="")
        + "/"
        + quote(record["report_id"], safe="")
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Review report PR #{_escape(record["pr"])}</title>
<link rel="stylesheet" href="theme.css">
<link rel="stylesheet" href="{_report_stylesheet_url()}">
<link rel="stylesheet" href="finding-feedback.css">
<script src="theme.js" defer></script>
<script src="finding-feedback.js" defer></script>
</head>
<body>
{theme.BUTTON}
<header>
{theme.run_nav("Review", verification=verification_url, execution=archive_url, history=history_url + "#run-" + record["report_id"])}
<h1>{_escape_with_code(record.get("pr_title") or "Review report")}</h1>
<p>{_escape(record.get("repository") or record.get("repository_id") or "core")}: {_pr_link(record)}</p>
<p class="report-metadata">PR head: {_commit_link(record, record.get("head"))} · Target: {_commit_link(record, record.get("base"))}{_merge_metadata(record)}<br>
{"Run ended" if failed else "Completed"}: {_escape(record.get("review_completed_at") or "unknown")}{" · " + _escape(usage) if usage else ""}</p>
{_formal_banner(formal_section)}
{navigation}
</header>
<main data-feedback-url="{_escape(feedback_url)}">{content}</main>
<footer>

<p><a href="{_escape(archive_url)}">Execution</a> · <a href="{_escape(history_url)}">History</a></p>
</footer>
</body>
</html>
"""


def _export_findings_html(record):
    findings = record.get("findings")
    if findings is None:
        return "<p>This engine does not provide a findings export.</p>"
    if not findings:
        return "<p>The supported findings export is empty.</p>"
    entries = []
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        location = finding.get("path", "")
        if finding.get("line") is not None:
            location = f"{location}:{finding['line']}"
        entries.append(
            "<details><summary>"
            f"{_escape_with_code(finding.get('presented_title') or finding.get('title', ''))}"
            f'<span class="entry-note">{_escape(finding.get("id", ""))} '
            f"{_escape(location)}<br>{_escape(finding.get('severity', 'unknown'))} "
            f"{_escape(finding.get('kind', 'unknown'))}</span></summary>"
            f"<p>{_escape(finding.get('presented_summary') or finding.get('summary', ''))}</p>"
            f"<p>{_escape(finding.get('presented_body') or finding.get('body', ''))}</p>"
            "</details>"
        )
    if not entries:
        return "<p>The supported findings export contained no readable items.</p>"
    return "".join(entries)


def _report_stylesheet_url():
    version = hashlib.sha256(_report_style().encode()).hexdigest()[:12]
    return f"report.css?v={version}"


def _report_style():
    return """body { margin: 2rem auto; max-width: 76rem; padding: 0 1rem; font-size: 16px; overflow-wrap: anywhere; }
header { border-bottom: 1px solid var(--border); padding-bottom: .5rem; margin-bottom: 1.5rem; }
footer { border-top: 1px solid var(--border); margin-top: 2rem; padding-top: .5rem; color: var(--muted); font-size: .875rem; }
@media (max-width: 750px) { h1 { font-size: 1.4rem; } }
.notice { border-left: 4px solid var(--accent); background: var(--raised); padding: .75rem 1rem; }
.formal-verdict { display: flex; flex-wrap: wrap; gap: .25rem 1.5rem; align-items: baseline; font-size: .875rem; }
.formal-verdict.bugs { color: var(--red); border-left: 4px solid; background: var(--raised); padding: .75rem 1rem; }
.formal-verdict.bugs strong { font-size: 1rem; margin-right: auto; text-wrap: balance; }
.formal-verdict .check-coverage { color: var(--text); }
.formal-verdict.pending { color: var(--cyan); }
.formal-verdict.cancelled { color: var(--muted); }
.formal-verdict.incomplete, main a[href="#review-limitations"] { color: var(--amber); }
header:has(.formal-verdict.bugs) + main #formal-verification h2 { color: var(--red); }
header nav { font-size: .875rem; }
header nav details { border: 0; padding: .5rem 0; }
header nav ol { margin-bottom: 0; padding-left: 2rem; }
header nav li + li { margin-top: .35rem; }
.report-metadata { font-size: .875rem; }
.report-finding { display: flow-root; scroll-margin-top: 1rem; }
.report-finding > p:first-of-type { margin-top: 0; }
.finding-permalink { float: right; margin-left: 1rem; font-size: .875rem; }
pre { white-space: pre-wrap; }
th, td { vertical-align: top; }
details { border-top: 1px solid var(--border); padding: .75rem 0; }
main > details { border-top: 0; border-bottom: 1px solid var(--border); margin-bottom: 1.5rem; }
summary { font-weight: 600; }
.entry-note { display: block; color: var(--muted); font-size: .875rem; font-weight: 400; }
:not(pre, a) > code { background: var(--raised); border: 1px solid var(--border); padding: 0 .35ch; }
.severity-tag { color: var(--cyan); }
summary:has(.stage-status) { color: var(--text); }
.stage-table-wrap { overflow-x: auto; }
.stage-table { font-size: .875rem; white-space: nowrap; }
.stage-table :is(th, td) { padding: .45rem .6rem; }
.stage-table td:nth-child(n+4) { text-align: right; }
.stage-table th[scope=row] { position: sticky; left: 0; background: var(--surface); text-transform: none; color: var(--text); }
.stage-status { white-space: pre; color: var(--muted); }
.stage-status.ok { color: var(--accent); }
.stage-status.fail { color: var(--red); }
.stage-status.wait { color: var(--amber); }
.stage-status.skip { color: var(--cyan); }
.severity-tag.minor { color: var(--violet); }
.severity-tag.major { color: var(--amber); }
.severity-tag.critical { color: var(--bg); background: var(--red); padding: 0 .3ch; }
"""


def _write_public_file(path, content, *, replace=True, skip_unchanged=False):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    data = content.encode("utf-8")
    if skip_unchanged:
        try:
            if path.read_bytes() == data:
                return
        except FileNotFoundError:
            pass
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fchmod(file.fileno(), 0o644)
            os.fsync(file.fileno())
        if replace:
            os.replace(tmp, path)
        else:
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass
            finally:
                tmp.unlink()
    except Exception:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


def formal_section_path(report_root, repository_id, *, source_report_id):
    """Bind a formal result to one run even when several runs share a PR head."""
    if not REPORT_ID.fullmatch(source_report_id):
        raise ValueError("invalid source report id")
    return (
        Path(report_root)
        / "formal"
        / "sections"
        / repository_id
        / f"{source_report_id}.json"
    )


def save_formal_section(
    report_root,
    repository_id,
    number,
    head_sha,
    section,
    *,
    source_report_id,
    github_repository=None,
    report_base_url=None,
    archive_base_url=None,
):
    """Update only the report that requested verification."""
    if not re.fullmatch(r"[0-9a-f]{40}", head_sha) or not source_report_id.startswith(
        f"{int(number)}-{head_sha}-"
    ):
        raise ValueError("source report does not match PR head")
    path = formal_section_path(
        report_root, repository_id, source_report_id=source_report_id
    )
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    payload = {**section, "source_report_id": source_report_id}
    _write_public_file(
        path, json.dumps(payload, ensure_ascii=False) + "\n", skip_unchanged=True
    )
    if not report_base_url or not archive_base_url:
        return
    subdir = config.RepositoryPaths(Path("."), repository_id).report_subdir(report_root)
    if (subdir / f"{source_report_id}.json").is_file():
        save_report(
            report_root,
            number,
            {},
            source_report_id,
            repository_id=repository_id,
            github_repository=github_repository,
            report_base_url=report_base_url,
            archive_base_url=archive_base_url,
            refresh=True,
        )


def save_report(
    report_dir,
    number,
    result,
    report_id,
    *,
    repository_id="core",
    repository=None,
    repository_url=None,
    github_repository=None,
    report_base_url="/report",
    archive_base_url="/traces",
    refresh=False,
):
    """Render report and archive from one public snapshot; return their relative name."""
    if not isinstance(report_id, str) or not REPORT_ID.fullmatch(report_id):
        raise ValueError("report_id must be a safe filename stem")
    if not isinstance(repository_id, str) or not re.fullmatch(
        r"[a-z][a-z0-9_-]*", repository_id
    ):
        raise ValueError("repository_id must be a safe repository key")
    paths = config.RepositoryPaths(Path("."), repository_id)
    root = Path(report_dir)
    report_dir = paths.report_subdir(root)
    review_dir = paths.report_subdir(root / "reports")
    for directory in (report_dir, review_dir):
        directory.mkdir(mode=0o755, parents=True, exist_ok=True)
        theme.save_assets(directory)
        _write_public_file(
            directory / "report.css", _report_style(), skip_unchanged=True
        )
    for asset in ("finding-feedback.js", "finding-feedback.css"):
        _write_public_file(
            review_dir / asset,
            (Path(__file__).parent / asset).read_text(encoding="utf-8"),
        )
    html_name = f"{report_id}.html"
    json_name = f"{report_id}.json"
    json_path, html_path = report_dir / json_name, report_dir / html_name
    review_path = review_dir / html_name
    if (html_path.exists() or review_path.exists()) and not json_path.exists():
        raise OSError(f"Existing report has no JSON snapshot: {html_name}")
    if not json_path.exists():
        record = _public_record(
            number,
            result,
            report_id,
            repository_id=repository_id,
            repository=repository,
            repository_url=repository_url,
            github_repository=github_repository,
        )
        json_text = json.dumps(record, ensure_ascii=False, indent=2)
        _write_public_file(json_path, json_text + "\n", replace=False)
    # A retry, including recovery after writing JSON alone, must render the
    # saved snapshot rather than a potentially changed result or projection.
    record = json.loads(json_path.read_text(encoding="utf-8"))
    try:
        section_path = formal_section_path(
            root, repository_id, source_report_id=report_id
        )
        formal_section = json.loads(section_path.read_text(encoding="utf-8"))
        if formal_section["source_report_id"] != report_id:
            raise ValueError("formal result belongs to a different review")
    except FileNotFoundError:
        formal_section = None
    name = paths.report_relpath(html_name)
    report_url = report_base_url.rstrip("/") + "/" + name
    archive_url = archive_base_url.rstrip("/") + "/" + name
    history_url = (
        archive_base_url.rstrip("/") + "/" + paths.report_relpath(f"{number}/")
    )
    # Write the archive first: the new human page marks completed backfill of
    # an older combined page, including recovery after an interrupted refresh.
    refresh_archive = refresh or not review_path.exists()
    _write_public_file(
        html_path,
        _html_archive(record, json_name, report_url, formal_section=formal_section),
        replace=refresh_archive,
        skip_unchanged=refresh_archive,
    )
    _write_public_file(
        review_path,
        _html_report(
            record,
            archive_url,
            history_url,
            github_repository=github_repository,
            formal_section=formal_section,
        ),
        replace=refresh,
        skip_unchanged=refresh,
    )
    return name
