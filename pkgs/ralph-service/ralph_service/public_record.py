"""Public record projection, sanitization, and shared report helpers."""

import hashlib
import html
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from ralph import coverage as core_coverage, refusals
from ralph import trace as core_trace

from . import comments, config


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
_REPORT_STYLE = (Path(__file__).parent / "report.css").read_text(encoding="utf-8")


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


def _source_repository_url(record):
    upstream = record.get("github_repository")
    if isinstance(upstream, str) and re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", upstream
    ):
        return f"https://github.com/{upstream}"
    return _safe_http_url(record.get("repository_url"))


def _pr_link(record):
    label = f"PR #{record['pr']}"
    base = _source_repository_url(record)
    if base is None:
        return _escape(label)
    url = config.pull_request_url(base, record["pr"])
    return f'<a href="{_escape(url)}">{label}</a>'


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


def formal_locations(trace_data):
    fields = ("candidate_id", "path", "line", "head_line", "provenance")
    return [
        _filtered(item, fields) for item in trace_data.get("surviving_findings") or []
    ]


def _report_stylesheet_url(style=None):
    content = _report_style() if style is None else style
    version = hashlib.sha256(content.encode()).hexdigest()[:12]
    return f"report.css?v={version}"


def _report_style():
    return _REPORT_STYLE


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
