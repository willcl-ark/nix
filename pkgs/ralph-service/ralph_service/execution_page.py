"""Execution and run-archive HTML page rendering."""

import json
from urllib.parse import quote

from . import review_usage, theme
from .public_record import (
    CANDIDATE_FIELDS,
    COVERAGE_KINDS,
    FINDING_FIELDS,
    _escape,
    _escape_with_code,
    _filtered,
    _merge_metadata,
    _pr_link,
    _report_stylesheet_url,
    _safe_http_url,
)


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
