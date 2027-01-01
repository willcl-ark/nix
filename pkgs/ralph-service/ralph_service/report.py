"""Static public review reports."""

import json
import re
import secrets
from pathlib import Path
from urllib.parse import quote

import nh3
from markdown_it import MarkdownIt
from ralph import trace as core_trace
from ralph.final_comment import SEVERITY_ORDER, render_report, severity_label

from . import config, formal_findings, review_usage, theme
from .execution_page import (
    _challenges_html,
    _concept_assessment_html,
    _concept_value_html,
    _coverage_causes_html,
    _coverage_html,
    _decisions_html,
    _export_findings_html,
    _finding_detail,
    _findings_html,
    _html_archive,
    _json_html,
    _paragraphs,
    _parsed_findings_html,
    _reply_html,
    _reply_json,
    _source_evidence_html,
    _stage_html,
    _stage_marker,
    _stage_table,
    _summary_list,
)
from .public_record import (
    ATTRIBUTION_FIELDS,
    CANDIDATE_FIELDS,
    CONCEPT_ALTERNATIVE_FIELDS,
    CONCEPT_CITATION_FIELDS,
    CONCEPT_FIELDS,
    COVERAGE_CATEGORIES,
    COVERAGE_KINDS,
    COVERAGE_STATUSES,
    FINDING_FIELDS,
    REPORT_ID,
    TOOL_FIELDS,
    _coverage_status,
    _escape,
    _escape_with_code,
    _filtered,
    _merge_metadata,
    _pr_link,
    _provisional_findings,
    _public_attribution,
    _public_challenges,
    _public_concept_assessment,
    _public_concept_brief,
    _public_concept_citation,
    _public_coverage,
    _public_decisions,
    _public_finding,
    _public_historical_context,
    _public_historical_sources,
    _public_record,
    _public_source_evidence,
    _public_stage_outputs,
    _public_stages,
    _public_tools,
    _public_validation_errors,
    _report_style,
    _report_stylesheet_url,
    _safe_http_url,
    _scalar,
    _source_repository_url,
    _strings,
    _text_or_strings,
    _unknown_coverage,
    _write_public_file,
    formal_locations,
    formal_section_path,
    public_limits,
    refusal_notice,
)


def _commit_link(record, sha):
    if not isinstance(sha, str) or not sha:
        return "unknown"
    label = f"<code>{_escape(sha[:12])}</code>"
    repository_url = _source_repository_url(record)
    if not repository_url:
        return label
    url = f"{repository_url.rstrip('/')}/commit/{quote(sha, safe='')}"
    return f'<a href="{_escape(url)}">{label}</a>'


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
<link rel="stylesheet" href="{_report_stylesheet_url(_report_style())}">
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
