"""Outcomes, reviews, production trends, follow-up and formal runs page rendering."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlsplit

from . import formal_findings, report
from .stats_html import (
    LIST_PAGE_SIZE,
    _cells,
    _compare_link,
    _escape,
    _field,
    _fmt_decimal,
    _fmt_int,
    _fmt_percent,
    _fmt_tokens,
    _interactive_table,
    _link,
    _list,
    _mapping,
    _number,
    _page,
    _pr_link,
    _pr_number,
    _report_name_link,
    _report_url,
    _review_sort_key,
    _safe_report_name,
    _section_note,
    _sorted_reviews,
    _valid_sha,
)


def _concept_section(summary):
    archaeology = _mapping(_mapping(summary.get("overview")).get("archaeology"))
    by_status = _mapping(archaeology.get("assessment_status_counts"))
    distributions = _mapping(summary.get("distributions"))
    citation_counts = _mapping(
        distributions.get("saved_review_conceptual_concern_citations")
    )
    alternative_counts = _mapping(
        distributions.get("saved_review_conceptual_concern_alternatives")
    )
    if not archaeology:
        body = "<p>No archaeology counts were recorded.</p>"
    else:
        rows = "".join(
            f"<tr><td>{_escape(status)}</td><td>{_fmt_int(count)}</td></tr>"
            for status, count in sorted(by_status.items())
        )
        status_table = (
            "<p>No conceptual assessment statuses were recorded.</p>"
            if not rows
            else "<table><thead><tr><th>Status</th><th>Reviews</th></tr></thead>"
            f"<tbody>{rows}</tbody></table>"
        )
        body = (
            f"<p>{_fmt_int(_field(archaeology, 'research_completed'))} saved reviews "
            "completed archaeology research; "
            f"{_fmt_int(_field(archaeology, 'saved_concerns'))} saved and "
            f"{_fmt_int(_field(archaeology, 'published_concerns'))} published "
            "a conceptual concern.</p>" + status_table + '<p class="note">'
            f"Median citations: {_fmt_decimal(_field(citation_counts, 'median'))}; "
            f"median alternatives: {_fmt_decimal(_field(alternative_counts, 'median'))}."
            "</p>"
        )
    return (
        '<section id="concepts"><h2>Conceptual concerns</h2>'
        + _section_note(
            "The archaeology pass can complete without publishing a concern. "
            "Published conceptual concerns are tracked separately from code findings."
        )
        + body
        + "</section>"
    )


def _addressed_findings(summary):
    addressed = _mapping(summary.get("addressed_findings"))
    return [item for item in _list(addressed.get("findings")) if isinstance(item, dict)]


def _assessment_chunks(findings, write):
    # Keep related findings together. Content-addressed URLs prevent an open
    # dashboard from silently showing evidence for a different assessment.
    groups = {}
    for index, finding in enumerate(findings):
        groups.setdefault(finding["source_job_id"] // 10, []).append(index)
    urls = {}
    for indexes in groups.values():
        payload = json.dumps(
            [
                {
                    key: findings[i].get(key)
                    for key in (
                        "reason",
                        "evidence",
                        "source_evidence",
                        "model",
                        "assessed_at",
                    )
                }
                for i in indexes
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        name = "evidence-" + hashlib.sha256(payload.encode()).hexdigest()[:24] + ".json"
        write("addressed/" + name, payload)
        for offset, index in enumerate(indexes):
            urls[index] = (name, offset)
    return urls


def _addressed_table(findings, repository_url, report_base_url, urls):
    if not findings:
        return "<p>No addressed-finding assessments were recorded.</p>"
    index = []
    for i, finding in enumerate(findings):
        name = _safe_report_name(finding, "source_report_name")
        status = finding.get("status", "unclear")
        title = finding.get("title") or finding.get("finding_id") or "Unknown"
        path = finding.get("path") or ""
        file, offset = urls[i]
        links = _report_name_link(name, report_base_url, "Source report")
        links += " · " + _compare_link(finding, repository_url)
        pr = _pr_link(finding, repository_url)
        row = _cells(
            [
                pr,
                report._escape_with_code(title)
                + '<span class="subline">'
                + _escape(path)
                + "</span>",
                _escape(status.replace("_", " ").capitalize()),
                (
                    f'<details data-file="{file}" data-index="{offset}"><summary>Assessment</summary>'
                    f"<p>{links}</p></details>"
                ),
            ]
        )
        index.append([status, f"{_pr_number(finding)} {title} {path}", row])
    # The index holds only escaped row markup and searchable labels.
    data = json.dumps(index, ensure_ascii=False, separators=(",", ":")).replace(
        "<", "\\u003c"
    )
    return _interactive_table(
        ["PR", "Finding", "Outcome", "Evidence"],
        [item[2] for item in index[:LIST_PAGE_SIZE]],
        "outcomes",
        [
            (v, v.replace("_", " ").capitalize())
            for v in ("addressed", "partially_addressed", "still_present", "unclear")
        ],
        controls=f'<script type="application/json" data-outcomes>{data}</script>',
        phone_cards="outcome-cards",
    )


def _addressed_section(summary):
    addressed = _mapping(summary.get("addressed_findings"))
    counts = _mapping(addressed.get("status_counts"))
    assessed = addressed.get("evaluated_findings")
    count_rows = "".join(
        f'<tr><td><a href="#status={status}">{status.replace("_", " ").capitalize()}</a></td>'
        f"<td>{_fmt_int(counts.get(status))}</td><td>{_fmt_percent(counts.get(status), assessed)}</td></tr>"
        for status in ("addressed", "partially_addressed", "still_present", "unclear")
    )
    coverage = (
        f"{_fmt_int(_field(addressed, 'evaluated_findings'))} assessed findings from "
        f"{_fmt_int(_field(addressed, 'source_published_findings'))} published findings "
        f"across {_fmt_int(_field(addressed, 'assessed_source_reviews'))} source reviews."
    )
    unsupported = _field(addressed, "unsupported_exports", 0)
    if unsupported:
        coverage += (
            f" Follow-up was unavailable for {_fmt_int(unsupported)} reviews "
            "because their engine did not export findings."
        )
    return (
        '<section id="addressed"><h2>Addressed after review</h2>'
        + _section_note(
            _field(
                addressed,
                "note",
                default=(
                    "Best-effort automated assessment. This is not a causal "
                    "claim or human validation."
                ),
            )
        )
        + f"<p>{coverage}</p>"
        + "<table><thead><tr><th>Status</th><th>Findings</th><th>Of assessed</th></tr></thead>"
        + f"<tbody>{count_rows}</tbody></table></section>"
    )


def _assessment_usage(summary):
    addressed = _mapping(summary.get("addressed_findings"))
    usage = _mapping(addressed.get("usage"))
    return (
        "<details><summary>Follow-up usage</summary>"
        f"<p>{_fmt_int(addressed.get('assessment_jobs'))} assessment jobs · "
        f"{_fmt_int(usage.get('request_count'))} request records · "
        f"{_fmt_tokens(usage, 'input')} input tokens · "
        f"{_fmt_tokens(usage, 'output')} output tokens</p></details>"
    )


_OUTCOME_SVGS = {
    "cyber": (
        "<svg viewBox='0 0 16 16' width='14' height='14' fill='none' "
        "stroke='currentColor' stroke-width='1.5' stroke-linecap='square' "
        "stroke-linejoin='miter' aria-hidden='true'>"
        "<path d='M8 1.5 13.5 3.5V8L12 11 8 14.5 4 11 2.5 8V3.5Z M2 2 14 14'/>"
        "</svg>"
    ),
    "refused": (
        "<svg viewBox='0 0 16 16' width='14' height='14' fill='none' "
        "stroke='currentColor' stroke-width='1.5' stroke-linecap='square' "
        "stroke-linejoin='miter' aria-hidden='true'>"
        "<path d='M5 1.75H11L14.25 5V11L11 14.25H5L1.75 11V5Z M5.5 8H10.5'/>"
        "</svg>"
    ),
    "provisional": (
        "<svg viewBox='0 0 16 16' width='14' height='14' fill='none' "
        "stroke='currentColor' stroke-width='1.5' stroke-linecap='square' "
        "stroke-linejoin='miter' aria-hidden='true'>"
        "<path d='M8 1.5 14.5 8 8 14.5 1.5 8Z'/>"
        "<path fill='currentColor' stroke='none' d='M7 7H9V9H7Z'/>"
        "</svg>"
    ),
    "unverified": (
        "<svg viewBox='0 0 16 16' width='14' height='14' fill='none' "
        "stroke='currentColor' stroke-width='1.5' stroke-linecap='square' "
        "stroke-linejoin='miter' aria-hidden='true'>"
        "<path d='M8 2 14.5 13.75H1.5Z M8 6.5V8.5 M8 11V11.1'/>"
        "</svg>"
    ),
    "failed": (
        "<svg viewBox='0 0 16 16' width='14' height='14' fill='none' "
        "stroke='currentColor' stroke-width='1.5' stroke-linecap='square' "
        "stroke-linejoin='miter' aria-hidden='true'>"
        "<path d='M1.75 1.75H14.25V14.25H1.75Z M5.5 5.5 10.5 10.5 M10.5 5.5 5.5 10.5'/>"
        "</svg>"
    ),
}


def _outcome_tag(review):
    """Show the most specific cause, with every cause in the tooltip."""
    status = review.get("review_status", "unknown")
    causes = [
        (
            tag,
            f"{label}: "
            + "; ".join(
                f"{item['stage']} / {item.get('model') or 'unknown model'}"
                for item in _list(review.get(field))
            ),
        )
        for tag, label, field in (
            ("cyber", "Cyber refusal", "cyber_refusals"),
            ("refused", "Provider refusal", "provider_refusals"),
        )
        if review.get(field)
    ]
    provisional = review.get("provisional_findings")
    if status == "failed" and provisional:
        causes.append(("provisional", f"Provisional findings: {provisional}"))
    verification = review.get("verification_status")
    if status == "completed" and verification == "failed":
        causes.append(("unverified", "Verification failed"))
    tag = causes[0][0] if causes else status
    details = _escape(". ".join([f"Review {status}", *(text for _, text in causes)]))
    if tag == "completed":
        return tag, ""
    style = "failed" if status == "failed" else "caution"
    icon = _OUTCOME_SVGS.get(tag, _OUTCOME_SVGS["unverified"])
    return tag, (
        f'<span class="outcome-badge {style}" title="{details}"'
        f' data-search-text="{details} [{_escape(tag)}]">'
        f'{icon}<span class="sr-only">[{_escape(tag)}]</span></span>'
    )


def _reviews_table(
    reviews, repository_url, report_base_url, *, scoped=False, per_pr=False
):
    if not reviews:
        return "<p>No saved reviews were recorded.</p>"
    levels = ["critical", "major", "minor", "suggestion"]
    labels = {"suggestion": "Suggestions"}
    rows = []
    latest = {}
    runs = {}
    for review in reviews:
        number = _pr_number(review)
        key = (review.get("repository_id", "core"), number)
        runs[key] = runs.get(key, 0) + 1
        if (
            number is not None
            and (
                key not in latest
                or _review_sort_key(review) > _review_sort_key(latest[key])
            )
        ):
            latest[key] = review
    for review in reviews:
        severities = review.get("report_severities")
        counts = _mapping(severities)
        counts = {
            level: sum(value for key, value in counts.items() if key == level)
            for level in levels
        }
        severity_cells = "".join(
            f'<td class="numeric severity {level if counts[level] else "zero"}">'
            + (str(counts[level]) if counts[level] else '<span aria-label="0">·</span>')
            + "</td>"
            if severities is not None
            else '<td class="numeric severity zero"><span title="Severity unavailable">?</span></td>'
            for level in levels
        )
        title = _escape(review.get("pr_title") or "Unknown")
        head = review.get("head")
        commit_text = _escape(head[:8]) if _valid_sha(head) else "N/A"
        commit_cell = f'<code data-search-text="{head if _valid_sha(head) else ""}">{commit_text}</code>'
        report_url = _report_url(review, report_base_url)
        number = _pr_number(review)
        repo = review.get("repository_id", "core")
        key = (repo, number)
        newest = latest.get(key) is review
        pr_cell = _pr_link(review, repository_url)
        runs_cell = ""
        if not per_pr and number:
            prefix = (
                ""
                if scoped or not review.get("repository")
                else f"../repos/{quote(repo, safe='')}/reviews/"
            )
            label = "1 run" if runs[key] == 1 else f"{runs[key]} runs"
            runs_cell = (
                f'<td class="numeric run-count"><a href="{prefix}pr-{number}.html" '
                f'aria-label="{label} for PR #{number}">{runs[key]}</a></td>'
            )
        elif not per_pr:
            runs_cell = "<td>—</td>"
        tag, badge = _outcome_tag(review)
        status = review.get("review_status", "unknown")
        if review.get("skipped"):
            status = "skipped"
        elif (
            _mapping(review.get("routing")).get("mode") == "draft"
            and status == "completed"
        ):
            status = "concept"
        warnings = [
            label
            for field, label in [
                ("cyber_refusals", "cyber"),
                ("provider_refusals", "refused"),
                ("provisional_findings", "provisional"),
            ]
            if review.get(field)
        ]
        if review.get("verification_status") == "failed":
            warnings.append("unverified")
        if report_url:
            title = _link(report_url, review.get("pr_title") or "Unknown")
        else:
            title = f'<span title="Report unavailable">{title}</span>'
        title_cell = (
            f'<span class="review-title-cell">'
            f'<span class="review-title" title="{_escape(review.get("pr_title") or "Unknown")}">{title}</span>{badge}</span>'
        )
        row_attrs = (
            "<tr"
            + (
                ' class="clickable-row" data-href="' + _escape(report_url) + '"'
                if report_url
                else ""
            )
            + f' data-pr="{number}" data-latest="{int(newest)}"'
            + f' data-status="{_escape(status)}" data-warning="{" ".join(warnings)}"'
            + ' data-filter="'
            + _escape(tag)
            + '" data-repository="'
            + _escape(review.get("repository_id", "core"))
            + '" data-severities="'
            + _escape(json.dumps(counts))
            + '">'
        )
        rows.append(
            row_attrs
            + f"<td>{pr_cell}</td>"
            + f"<td>{title_cell}</td>"
            + severity_cells
            + f"<td>{commit_cell}</td>"
            + runs_cell
            + "</tr>"
        )
    return _interactive_table(
        [
            "PR",
            "Title",
            *[labels.get(level, level.title()) for level in levels],
            "Commit",
            *([] if per_pr else ["Runs"]),
        ],
        rows,
        "reviews",
        filters=(
            ("saved", "Non-skipped"),
            ("completed", "Completed"),
            ("concept", "Concept only"),
            ("skipped", "Skipped"),
            ("failed", "Failed"),
        ),
        controls=(
            (
                ""
                if per_pr
                else '<label>Runs <select data-runs><option value="latest">Latest per PR</option><option value="all">All runs</option></select></label>'
            )
            + '<label>Warning <select data-warning-filter><option value="">Any</option>'
            '<option value="cyber">Cyber refusals</option><option value="refused">Other refusals</option>'
            '<option value="provisional">Provisional findings</option><option value="unverified">Unverified</option>'
            '</select></label><label>Severity <select data-severity><option value="">Any</option>'
        )
        + "".join(
            f'<option value="{level}">{labels.get(level, level.title())}</option>'
            for level in levels
        )
        + "</select></label><label>Sort <select data-review-sort>"
        '<option value="newest">Newest first</option><option value="severity">Severity</option>'
        "</select></label>",
        phone_cards="review-cards",
    )


def _valid_period(value):
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d") == value
    except ValueError:
        return False


def _time_series(summary):
    records = []
    for record in _list(summary.get("time_series")):
        if not isinstance(record, dict):
            continue
        period = _field(record, "period")
        if not _valid_period(period):
            continue
        records.append(
            {
                "period": period,
                "reviews": max(0, int(_number(_field(record, "reviews")) or 0)),
                "verified_reviews": (
                    max(0, int(_number(_field(record, "verified_reviews"))))
                    if _number(_field(record, "verified_reviews")) is not None
                    else None
                ),
                "findings": (
                    max(0, int(_number(_field(record, "findings"))))
                    if _number(_field(record, "findings")) is not None
                    else None
                ),
                "addressed": max(0, int(_number(_field(record, "addressed")) or 0)),
            }
        )
    return sorted(records, key=lambda item: item["period"])


def _time_series_notes(summary):
    notes = [
        note
        for note in _list(summary.get("time_series_notes"))
        if isinstance(note, str) and note
    ]
    undated = _mapping(summary.get("time_series_undated"))
    excluded = []
    if _number(undated.get("reviews")):
        excluded.append(f"{_fmt_int(undated.get('reviews'))} reviews")
    if _number(undated.get("addressed")):
        excluded.append(f"{_fmt_int(undated.get('addressed'))} addressed findings")
    if excluded:
        notes.append(f"Undated records are excluded: {', '.join(excluded)}.")
    return "".join(f'<p class="note">{_escape(note)}</p>' for note in notes)


def _started(values):
    """Drop what precedes the first recorded activity."""
    first = next((index for index, (_, value) in enumerate(values) if value), 0)
    return values[first:]


def _weekly_series(records, field):
    """Add up weeks from Monday. A week with an unknown day is unknown."""
    weeks = {}
    for record in records:
        day = datetime.fromisoformat(record["period"]).date()
        week = weeks.setdefault((day - timedelta(days=day.weekday())).isoformat(), [])
        week.append(record[field])
    return _started(
        [
            [week, None if None in values else sum(values)]
            for week, values in weeks.items()
        ]
    )


def _cumulative_series(records, field):
    """Add up the days after the last unknown one."""
    total = 0
    values = []
    for record in records:
        if record[field] is None:
            total, values = 0, []
            continue
        total += record[field]
        values.append([record["period"], total])
    return _started(values)


def _charts_section(summary):
    records = _time_series(summary)
    if not records:
        return (
            '<section id="trends"><h2>Production trends</h2>'
            "<p>No daily review history is available yet.</p>"
            + _time_series_notes(summary)
            + "</section>"
        )
    charts = ""
    for field, title in (
        ("reviews", "Reviews"),
        ("verified_reviews", "Verified reviews"),
        ("findings", "Findings"),
        ("addressed", "Addressed findings"),
    ):
        data = {
            "weekly": _weekly_series(records, field),
            "cumulative": _cumulative_series(records, field),
        }
        charts += (
            f'<figure class="chart"><figcaption>{title}</figcaption>'
            f'<div data-production="{_escape(json.dumps(data, separators=(",", ":")))}" '
            f'data-label="{title}" data-height="200"></div></figure>'
        )
    return (
        '<section id="trends"><div class="section-heading"><h2>Production trends</h2>'
        '<div class="chart-controls" role="group" aria-label="Production trend view" hidden>'
        '<button type="button" data-trend-mode="weekly" aria-pressed="true">Weekly</button>'
        '<button type="button" data-trend-mode="cumulative" aria-pressed="false">Cumulative</button>'
        "</div></div>"
        + _section_note(
            "All dates for this repository scope, independent of filters above. Weeks start Monday UTC. * marks the current week. Reviews use completion dates and addressed findings use PR commit dates."
        )
        + f'<div class="token-charts">{charts}</div>'
        + '<details class="trend-notes"><summary>Dates and missing data</summary>'
        + _section_note(
            "Verified reviews used the current engine and completed their verifier and judge passes. "
            "Findings come from supported engine exports. "
            "Undated records are excluded. Addressed findings use the PR head commit date. "
            "Weeks with a missing daily count leave gaps, and cumulative totals start after the last missing day."
        )
        + _time_series_notes(summary)
        + "</details></section>"
    )


def _formal_base_url(report_base_url):
    parsed = urlsplit(str(report_base_url or ""))
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}/formal"
    return "/formal"


def _formal_runs_section(runs, report_base_url):
    if not runs:
        return ""
    base = _formal_base_url(report_base_url).rstrip("/")
    rows = []
    for run in runs:
        head = _escape(str(run.get("head") or "")[:12])
        models = _escape(", ".join(run.get("models") or []))
        verdict = formal_findings.verdict_label(run.get("verdict"))
        checks = _escape(run.get("checks") or "Check coverage unavailable")
        relpath = str(run.get("report_relpath") or "").lstrip("/")
        link = (
            f'<a href="{_escape(f"{base}/{relpath}")}">Formal report</a>'
            if relpath
            else ""
        )
        completed = run.get("completed_at")
        when = (
            datetime.fromtimestamp(completed, UTC).strftime("%Y-%m-%d %H:%M UTC")
            if isinstance(completed, (int, float))
            else ""
        )
        rows.append(
            f"<tr><td><code>{head}</code></td><td><code>{models}</code></td>"
            f"<td><strong>{verdict}</strong><br>{checks}</td><td>{_escape(when)}</td>"
            f"<td>{link}</td></tr>"
        )
    return (
        '<section class="formal-runs"><h2>Formal verification</h2>'
        "<table><thead><tr><th>Commit</th><th>Models</th><th>Verdict</th>"
        "<th>Completed</th><th>Report</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></section>"
    )


def _reviews_html(summary, repository_url, report_base_url, *, number=None):
    title = "Reviews" if number is None else f"Reviews for PR #{number}"
    description = (
        "Ralph reviews pull requests automatically. Check findings against the code. "
        "Search by PR, commit prefix or title. Filters apply to the selected runs. "
        if number is None
        else ""
    )
    formal_section = ""
    navigation = ""
    if number is not None:
        links = ['<a data-back-reviews href="./">← Reviews</a>']
        repos = {
            review.get("repository_id", "core")
            for review in _list(summary.get("reviews"))
            if review.get("archive_name") or review.get("report_name")
        }
        for repo in sorted(repos):
            prefix = "" if repo == "core" else quote(repo, safe="") + "/"
            label = "PR history" if len(repos) == 1 else f"{repo} history"
            links.append(_link(f"/traces/{prefix}{number}/", label))
        navigation = "<p>" + " · ".join(links) + "</p>"
        pr_formal = [
            item
            for item in _list(summary.get("formal_runs"))
            if isinstance(item, dict) and item.get("number") == number
        ]
        formal_section = _formal_runs_section(pr_formal, report_base_url)
    body = (
        navigation
        + f'<h1>{title}</h1><p class="subtitle">{description}Severity is estimated by Ralph.</p>'
        + '<section class="reviews-list">'
        + _reviews_table(
            _sorted_reviews(summary),
            repository_url,
            report_base_url,
            scoped=bool(summary.get("repository_id")),
            per_pr=number is not None,
        )
        + "</section>"
        + formal_section
        + '<p><a href="/traces/">Search archived executions</a> · <a href="/formal/">Formal verification runs</a></p>'
    )
    return _page(title, summary, body, "../", "Reviews")


def _addressed_html(summary, repository_url, report_base_url, urls):
    body = (
        '<h1>Outcomes</h1><p class="subtitle">Automated follow-up on later revisions. <a href="#concepts">Conceptual concerns ↓</a></p>'
        + _addressed_section(summary)
        + "<section><h2>Finding assessments</h2>"
        + _addressed_table(
            _addressed_findings(summary), repository_url, report_base_url, urls
        )
        + "</section>"
        + '<div id="concepts">'
        + _concept_section(summary)
        + "</div>"
    )
    return _page("Outcomes", summary, body, "../", "Outcomes")
