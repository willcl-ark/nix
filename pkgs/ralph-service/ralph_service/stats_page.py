"""Static public production statistics dashboard."""

import hashlib
import html
import json
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

from ralph import stages as ralph_stages

from . import config, formal_findings, report, theme


MISSING = object()
NUMBER = r"\$?\d[\d,]*(?:\.\d+)?%?"
NUMERIC_CELL = re.compile(rf"{NUMBER}(?: ?/ ?{NUMBER})?(?: \(partial\))?")
PLACEHOLDER_CELLS = {"N/A", "Unknown"}


def _escape(value):
    return html.escape("" if value is None else str(value), quote=True)


def _field(record, name, default=MISSING):
    if not isinstance(record, dict):
        return default
    if name in record:
        return record[name]
    return default


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return float(value) if "." in value else int(value)
        except ValueError:
            return None
    return None


def _fmt_int(value):
    number = _number(value)
    return "N/A" if number is None else f"{int(number):,}"


def _fmt_decimal(value, digits=1):
    number = _number(value)
    return "N/A" if number is None else f"{number:,.{digits}f}"


def _fmt_percent(numerator, denominator):
    numerator = _number(numerator)
    denominator = _number(denominator)
    if numerator is None or not denominator:
        return "N/A"
    return f"{100 * numerator / denominator:.1f}%"


def _fmt_tokens(record, name):
    tokens = _mapping(record.get("tokens"))
    value = tokens.get(name)
    if value is None:
        return "N/A"
    missing = _number(_mapping(record.get("unknown_token_counts")).get(name)) or 0
    if missing:
        if missing >= (_number(record.get("request_count")) or 0):
            return "N/A"
        return _fmt_int(value) + " (partial)"
    return _fmt_int(value)


def _cache_rate(record):
    """Cached share of input, over requests that reported both."""
    return _fmt_percent(
        _mapping(record.get("tokens")).get("cached"), record.get("cache_input")
    )


def _generated_at(summary):
    value = _field(summary, "generated_at")
    if isinstance(value, str) and value:
        return value
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _valid_http_base(url):
    if not isinstance(url, str):
        return None
    parsed = urlsplit(url.rstrip("/"))
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return None
    return url.rstrip("/")


def _safe_report_name(review, field="report_name"):
    name = _field(review, field)
    if (
        isinstance(name, str)
        and all(
            part not in {".", ".."} and report.REPORT_ID.fullmatch(part)
            for part in name.split("/")
        )
        and len(name.split("/")) <= 2
        and name.endswith(".html")
    ):
        return name
    return None


def _valid_sha(value):
    return (
        isinstance(value, str)
        and len(value) == 40
        and all(char in "0123456789abcdefABCDEF" for char in value)
    )


def _pr_number(review):
    value = _field(review, "number")
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    return None


def _link(url, text):
    return f'<a href="{_escape(url)}">{_escape(text)}</a>'


def _pr_link(review, repository_url):
    number = _pr_number(review)
    base = _valid_http_base(review.get("repository_url") or repository_url)
    repository_id = review.get("repository_id", "core")
    label = f"{'bitcoin' if repository_id == 'core' else repository_id}#{number}"
    if number is None or base is None:
        return _escape(label if number is not None else "N/A")
    return _link(config.pull_request_url(base, number), label)


def _report_url(review, report_base_url):
    name = _safe_report_name(review)
    base = _valid_http_base(report_base_url)
    if name is None or base is None:
        return None
    return f"{base}/{quote(name, safe='/._-')}"


def _report_link(review, report_base_url):
    name = _safe_report_name(review)
    return _report_name_link(name, report_base_url, "report")


def _report_name_link(name, report_base_url, text, *, anchor=""):
    base = _valid_http_base(report_base_url)
    if name is None or base is None:
        return "N/A"
    fragment = "#" + quote(anchor) if anchor else ""
    return _link(f"{base}/{quote(name, safe='/._-')}{fragment}", text)


def _compare_link(assessment, repository_url):
    old_head = _field(assessment, "old_head")
    new_head = _field(assessment, "new_head")
    if not _valid_sha(old_head) or not _valid_sha(new_head):
        return "N/A"
    text = f"{old_head[:12]}..{new_head[:12]}"
    base = _valid_http_base(assessment.get("repository_url") or repository_url)
    if base is None:
        return _escape(text)
    return _link(f"{base}/compare/{old_head}..{new_head}", text)


def _record_rows(records):
    if isinstance(records, dict):
        return [
            (
                {"name": key, **value}
                if isinstance(value, dict)
                else {"name": key, "count": value}
            )
            for key, value in sorted(records.items())
        ]
    return [record for record in _list(records) if isinstance(record, dict)]


def _section_note(text):
    return f'<p class="note">{_escape(text)}</p>'


def _internal_link(href, text):
    return f'<a href="{href}">{_escape(text)}</a>'


def _candidate_denominator(counts):
    values = [counts.get("publish"), counts.get("drop"), counts.get("unresolved")]
    if any(_number(value) is None for value in values):
        return None
    return sum(_number(value) for value in values)


def _analysis(summary):
    inventory = _mapping(summary.get("inventory"))
    overview = _mapping(summary.get("overview"))
    usage = _mapping(summary.get("usage"))
    month = _mapping(usage.get("current_month"))
    lifetime = _mapping(usage.get("lifetime"))
    saved_reviews = _field(overview, "saved_reviews")
    archaeology = _mapping(overview.get("archaeology"))
    unique_prs = _field(inventory, "unique_prs")
    jobs = _field(inventory, "jobs_total")
    attempts = _field(lifetime, "request_count")
    failed = _field(inventory, "recorded_failed_attempts")
    if _number(saved_reviews):
        sentence = (
            f"{_fmt_int(saved_reviews)} saved reviews; {_fmt_int(unique_prs)} pull requests have been queued. "
            f"{_fmt_int(_field(archaeology, 'research_completed'))} completed archaeology research. "
            f"Current month review usage is {_fmt_int(month.get('request_count'))} request records."
        )
    else:
        sentence = "No saved reviews are in this summary yet."
    if _number(attempts) is not None and _number(jobs) is not None:
        sentence += (
            f" Lifetime tracking has {_fmt_int(attempts)} request records for "
            f"{_fmt_int(jobs)} review jobs, including {_fmt_int(failed)} recorded failed attempts or retries."
        )
    return sentence


def _kpi(label, value, detail="", href=None):
    value = _internal_link(href, value) if href else _escape(value)
    return (
        '<article class="card">'
        f'<div class="kpi-label">{_escape(label)}</div>'
        f'<div class="kpi-value">{value}</div>'
        f'<div class="kpi-detail">{_escape(detail)}</div>'
        "</article>"
    )


def _top_kpis(summary):
    overview = _mapping(summary.get("overview"))
    inventory = _mapping(summary.get("inventory"))
    assessed = _mapping(summary.get("addressed_findings"))
    counts = _mapping(assessed.get("status_counts"))
    total = assessed.get("evaluated_findings")
    groups = _mapping(summary.get("health")).get("groups", [])
    return "".join(
        [
            _kpi(
                "Saved reviews",
                _fmt_int(overview.get("saved_reviews")),
                f"{_fmt_int(inventory.get('unique_prs'))} queued PRs · skipped runs excluded",
                "reviews/#status=saved&amp;runs=all",
            ),
            _kpi(
                "Published findings",
                _fmt_int(overview.get("published_findings")),
                "Automated decisions · view attribution",
                "agents/",
            ),
            _kpi(
                "Addressed after review",
                _fmt_percent(counts.get("addressed"), total),
                f"{_fmt_int(counts.get('addressed'))} of {_fmt_int(total)} assessed",
                "addressed/",
            ),
            _kpi(
                "Health alerts",
                _fmt_int(sum(g["alert"] for g in groups)) if groups else "Unknown",
                f"{len(groups)} stage and model groups · 24h",
                "health/",
            ),
        ]
    )


def _source_status(summary):
    inventory = _mapping(summary.get("inventory"))
    missing = _mapping(inventory.get("missing_sources"))
    if not missing:
        return "Datasets present: N/A."
    present = [name for name, is_missing in missing.items() if not is_missing]
    absent = [name for name, is_missing in missing.items() if is_missing]
    missing_text = "none" if not absent else ", ".join(sorted(absent))
    return f"Datasets present: {len(present)}/{len(missing)}. Missing: {missing_text}."


def _coverage_table(summary):
    coverage = _mapping(_mapping(summary.get("overview")).get("coverage"))
    context = _mapping(_mapping(summary.get("overview")).get("context_coverage"))
    verification = _mapping(
        _mapping(summary.get("overview")).get("verification_status")
    )
    statuses = sorted(set(coverage) | set(context) | set(verification))
    if not statuses:
        return "<p>No coverage counts were recorded.</p>"
    rows = "".join(
        "<tr>"
        f"<td>{_escape(status)}</td>"
        f"<td>{_fmt_int(coverage.get(status))}</td>"
        f"<td>{_fmt_int(context.get(status))}</td>"
        f"<td>{_fmt_int(verification.get(status))}</td>"
        "</tr>"
        for status in statuses
    )
    return (
        "<table><thead><tr><th>Status</th><th>Code review</th>"
        "<th>Historical context</th><th>Verification</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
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


def _failed_requests(record):
    statuses = _mapping(record.get("status_counts"))
    return sum(statuses.get(status, 0) for status in ("failed", "uncertain"))


def _compact(value):
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        # Round first, so 999,999 becomes 1M and not 1000K.
        if float(f"{value:.3g}") >= size:
            return f"{value / size:.3g}{suffix}"
    return f"{value:,}"


def _token_cell(record, name):
    """Show a short total with the exact one on hover."""
    exact = _fmt_tokens(record, name)
    if exact == "N/A":
        return '<td class="placeholder">N/A</td>'
    partial = "*" if exact.endswith(" (partial)") else ""
    value = _compact(_mapping(record.get("tokens")).get(name))
    return (
        f'<td class="numeric"><details class="exact"><summary title="{_escape(exact)}">{value}{partial}</summary>'
        f"{_escape(exact)}</details></td>"
    )


def _usage_table(records, name):
    """List request records and tokens of each provider or model."""
    rows = []
    for record in records:
        counts = (
            _failed_requests(record),
            record.get("rate_limit_count"),
            record.get("unknown_usage_count"),
        )
        rows.append(
            "<tr>"
            + f'<td class="nowrap">{_escape(record.get(name, "unknown"))}</td>'
            + f'<td class="numeric">{_fmt_int(record.get("request_count"))}</td>'
            + _token_cell(record, "input")
            + _token_cell(record, "cached")
            + f'<td class="numeric">{_cache_rate(record)}</td>'
            + _token_cell(record, "output")
            + _token_cell(record, "reasoning")
            + "".join(f'<td class="numeric">{_fmt_int(count)}</td>' for count in counts)
            + "</tr>"
        )
    return _data_table(
        [
            name.capitalize(),
            "Requests",
            "Input",
            "Cached",
            "Cache rate",
            "Output",
            "Reasoning",
            "Failed",
            "429s",
            "No usage",
        ],
        rows,
    )


def _provider_table(records):
    rows = [
        {"provider": record.get("name", "unknown"), **record}
        for record in _record_rows(records)
    ]
    if not rows:
        return "<p>No provider usage was recorded.</p>"
    return _usage_table(rows, "provider")


def _usage_trends_section(summary):
    trends = _mapping(summary.get("usage_trends"))
    cards = []
    for key, label in (
        ("current_day", "Today"),
        ("current_week", "This week"),
        ("current_month", "This month"),
    ):
        period = _mapping(trends.get(key))
        cards.append(
            _kpi(
                label,
                _fmt_int(period.get("request_count")),
                "Reviews + follow-ups · UTC",
            )
        )
    days = [
        [record["period"], record["request_count"]]
        for record in _list(trends.get("days"))
    ]
    chart = (
        "<h3>Request records per day</h3>"
        + _section_note(
            "Dots are single days. The line averages the seven days up to each day, or fewer at the start, and leaves out today."
        )
        + f'<div data-requests="{_escape(json.dumps(days, separators=(",", ":")))}" data-height="260"></div>'
        if days
        else ""
    )
    undated = _mapping(trends.get("undated"))
    note = ""
    if _number(undated.get("request_count")):
        note = _section_note(
            f"{_fmt_int(undated.get('request_count'))} request records have no timestamp and count only towards the month."
        )
    return (
        '<section id="usage-trends"><h2>Request activity</h2>'
        + _section_note(
            "Ralph request records include review and follow-up retries and failed requests; duplicate response usage is counted once. All periods use UTC."
        )
        + '<div class="cards usage-cards">'
        + "".join(cards)
        + "</div>"
        + note
        + chart
        + "</section>"
    )


def _usage_section(summary):
    usage = _mapping(summary.get("usage"))
    return (
        '<section id="requests"><h2>Review usage</h2>'
        + _section_note(
            "Review requests, without follow-up assessments. * marks totals for which some requests omitted the "
            "field. Select a total for the exact number."
        )
        + f"<h3>This month · {_fmt_int(_mapping(usage.get('current_month')).get('request_count'))} review requests</h3>"
        + _provider_table(_mapping(usage.get("current_month")).get("providers"))
        + "<h3>Lifetime</h3>"
        + _provider_table(_mapping(usage.get("lifetime")).get("providers"))
        + '<details class="trend-notes"><summary>How usage is counted</summary>'
        + _section_note(
            "Durable Ralph ledgers include retries and failed requests; duplicate response usage is counted once. "
            "Reasoning tokens are part of output tokens, not an additional total. "
            "Failed requests include timeouts and other uncertain outcomes; 429s (rate limits) are a subset. "
            "Provider is the model family, not the account or authentication method."
        )
        + "</details></section>"
    )


def _stage_filename(stage):
    identity = json.dumps(
        [stage.get("stage"), stage.get("configured_model")], ensure_ascii=True
    )
    return "agent-" + hashlib.sha256(identity.encode()).hexdigest()[:20] + ".html"


def _stage_label(stage, prefix=""):
    return (
        _link(prefix + _stage_filename(stage), stage.get("stage", "unknown"))
        + '<span class="subline">'
        + _escape(stage.get("configured_model", "unknown"))
        + "</span>"
    )


def _data_table(headers, rows):
    numeric = {
        "Runs",
        "Raised",
        "Accepted",
        "Accept %",
        "Unique",
        "Shared",
        "Completion",
        "Executed",
        "Failed",
        "Findings",
        "Critical",
        "Major",
        "Minor",
        "Suggestions",
        "Unclassified",
        "Sole accepted",
        "Shared accepted",
    }
    cell_classes = [re.findall(r"<td\b([^>]*)>", row) for row in rows]
    numeric_columns = {
        index
        for index in range(len(headers))
        if cell_classes
        and all(
            index < len(cells) and re.search(r"numeric|placeholder", cells[index])
            for cells in cell_classes
        )
    }

    def align_placeholders(row):
        index = -1

        def align(match):
            nonlocal index
            index += 1
            if match[0] != '<td class="placeholder">':
                return match[0]
            return '<td class="numeric">' if index in numeric_columns else "<td>"

        return re.sub(r"<td\b[^>]*>", align, row)

    return (
        "<table><thead><tr>"
        + "".join(
            '<th scope="col"'
            + (' class="numeric"' if h in numeric or i in numeric_columns else "")
            + f">{_escape(h)}</th>"
            for i, h in enumerate(headers)
        )
        + "</tr></thead><tbody>"
        + "".join(align_placeholders(row) for row in rows)
        + "</tbody></table>"
    )


def _cells(values):
    return (
        "<tr>"
        + "".join(
            (
                '<td class="numeric">'
                if NUMERIC_CELL.fullmatch(value)
                else '<td class="placeholder">'
                if value in PLACEHOLDER_CELLS
                else "<td>"
            )
            + value
            + "</td>"
            for value in values
        )
        + "</tr>"
    )


LIST_PAGE_SIZE = 50


def _interactive_table(headers, rows, label, filters=(), controls="", phone_cards=""):
    rows = [
        row if index < LIST_PAGE_SIZE else row.replace("<tr", "<tr hidden", 1)
        for index, row in enumerate(rows)
    ]
    options = "".join(
        f'<option value="{_escape(value)}">{_escape(text)}</option>'
        for value, text in filters
    )
    select = (
        (
            '<label>Show <select data-filter><option value="">All</option>'
            + options
            + "</select></label>"
        )
        if filters
        else ""
    )
    return (
        f'<div class="data-list {phone_cards}"><div class="list-controls" hidden>'
        f'<label>Search {_escape(label)} <input type="search" data-search></label>'
        + select
        + controls
        + "</div>"
        + _data_table(headers, rows)
        + '<div class="pagination" hidden><button type="button" data-prev>Previous</button>'
        + '<span data-page role="status" aria-live="polite"></span>'
        + '<button type="button" data-next>Next</button></div></div>'
    )


def _stage_findings_details(stage, repository_url, archive_base_url):
    findings = [item for item in _list(stage.get("findings")) if isinstance(item, dict)]
    if not findings:
        return "<p>No candidate findings were recorded for this agent.</p>"
    rows = []
    for finding in sorted(findings, key=_review_sort_key, reverse=True):
        decision = finding.get("disposition", "undisposed")
        accepted = finding.get("accepted")
        group = "accepted" if accepted else decision
        attribution = (
            "Accepted, " + str(finding.get("attribution") or "unknown")
            if accepted
            else "Not accepted"
        )
        title = _escape(finding.get("title", "unknown"))
        location = ":".join(
            str(finding[k]) for k in ("path", "line") if finding.get(k) is not None
        )
        title += '<span class="subline">' + _escape(location) + "</span>"
        title += (
            '<span class="subline">'
            + _escape(finding.get("candidate_id", "unknown"))
            + "</span>"
        )
        row = _cells(
            [
                _pr_link(finding, repository_url),
                title,
                _escape("Unassessed" if decision == "undisposed" else decision),
                _escape(attribution),
                _report_name_link(
                    _safe_report_name(finding, "archive_name"),
                    archive_base_url,
                    "Execution",
                    anchor="stage-" + stage["stage"],
                ),
            ]
        )
        rows.append(row.replace("<tr>", f'<tr data-filter="{_escape(group)}">', 1))
    return (
        '<p class="note">Candidate rows can merge into one accepted finding. Publish is the final '
        "decision; accepted attribution is recorded separately.</p>"
        + _interactive_table(
            ["PR", "Finding", "Judge decision", "Attribution", "Report"],
            rows,
            "findings",
            [
                ("accepted", "Accepted"),
                ("drop", "Dropped"),
                ("unresolved", "Unresolved"),
                ("undisposed", "Unassessed"),
                ("publish", "Published without accepted attribution"),
            ],
        )
    )


def _challenge_details(tracking, repository_url, archive_base_url):
    outcomes = _mapping(tracking.get("outcomes"))
    final = _mapping(tracking.get("refuted_final_decisions"))
    rows = []
    for item in sorted(
        _list(tracking.get("candidates")), key=_review_sort_key, reverse=True
    ):
        outcome = item["outcome"]
        decision = item.get("final_disposition") or "unassessed"
        group = f"refuted_{decision}" if outcome == "refuted" else outcome
        title = report._escape_with_code(item.get("title"))
        location = ":".join(
            str(item[key]) for key in ("path", "line") if item.get(key) is not None
        )
        title += '<span class="subline">' + _escape(location) + "</span>"
        title += (
            '<span class="subline">' + _escape(item.get("candidate_id")) + "</span>"
        )
        row = _cells(
            [
                _pr_link(item, repository_url),
                title,
                _escape(outcome.replace("_", " ").capitalize()),
                _escape(
                    (item.get("verifier_disposition") or "unassessed").capitalize()
                ),
                _escape(
                    {
                        "publish": "Approved for publication",
                        "drop": "Dropped",
                        "unresolved": "Unresolved",
                        "unassessed": "Unassessed",
                    }[decision]
                ),
                _report_name_link(
                    _safe_report_name(item, "archive_name"),
                    archive_base_url,
                    "evidence",
                    anchor="challenger",
                ),
            ]
        )
        rows.append(row.replace("<tr>", f'<tr data-filter="{_escape(group)}">', 1))
    return (
        "<section><h2>Challenged candidates</h2>"
        + _key_value_table(
            {
                "Tracked runs": _fmt_int(tracking.get("runs")),
                "Refuted": _fmt_int(outcomes.get("refuted")),
                "Not refuted": _fmt_int(outcomes.get("not_refuted")),
                "Unresolved challenges": _fmt_int(outcomes.get("unresolved")),
                "Refuted, then approved": _fmt_int(final.get("publish")),
                "Refuted, then dropped": _fmt_int(final.get("drop")),
                "Refuted, final decision unresolved": _fmt_int(final.get("unresolved")),
                "Refuted, final decision unassessed": _fmt_int(final.get("unassessed")),
            }
        )
        + '<p class="note">Counts are candidates, including merged candidates separately. '
        "Older discovery runs without challenge records are excluded. These are agent "
        "decisions, not measured accuracy or confirmed publication.</p>"
        + (
            _interactive_table(
                [
                    "PR",
                    "Candidate",
                    "Challenger",
                    "Source verification",
                    "Final decision",
                    "Report",
                ],
                rows,
                "challenges",
                [
                    ("refuted_publish", "Refuted, then approved"),
                    ("refuted_drop", "Refuted, then dropped"),
                    ("refuted_unresolved", "Refuted, final decision unresolved"),
                    ("refuted_unassessed", "Refuted, final decision unassessed"),
                    ("not_refuted", "Not refuted"),
                    ("unresolved", "Challenge unresolved"),
                ],
            )
            if rows
            else "<p>No candidates required a challenge in these runs.</p>"
        )
        + "</section>"
    )


def _challenger_section(summary):
    rows = []
    for stage in _list(summary.get("stages")):
        if not isinstance(stage, dict):
            continue
        tracking = _mapping(stage.get("challenge_tracking"))
        if not tracking:
            continue
        outcomes = _mapping(tracking.get("outcomes"))
        final = _mapping(tracking.get("refuted_final_decisions"))
        rows.append(
            _cells(
                [
                    _stage_label(stage),
                    _fmt_int(tracking.get("runs")),
                    _fmt_int(outcomes.get("refuted")),
                    _fmt_int(outcomes.get("not_refuted")),
                    _fmt_int(outcomes.get("unresolved")),
                    _fmt_int(final.get("publish")),
                ]
            )
        )
    if not rows:
        return ""
    return (
        '<section><h2>Challenger outcomes</h2><p class="note">Open the challenger to inspect '
        "refutations alongside source verification and final decisions. Counts exclude "
        "older discovery runs and do not measure correctness.</p>"
        + _data_table(
            [
                "Agent / model",
                "Tracked runs",
                "Refuted",
                "Not refuted",
                "Unresolved",
                "Refuted, then approved",
            ],
            rows,
        )
        + "</section>"
    )


def _table_filter(key, values):
    options = "".join(
        f"<option>{_escape(value)}</option>" for value in sorted(set(values))
    )
    return (
        f'<label>{key.title()} <select data-{key}-filter><option value="">All</option>'
        + options
        + "</select></label>"
    )


def _leaderboard_section(summary):
    stages = sorted(
        _list(summary.get("stages")),
        key=lambda item: item.get("accepted_findings") or 0,
        reverse=True,
    )
    recent = {
        (g["stage"], g["model"])
        for g in _mapping(summary.get("health")).get("groups", [])
    }
    maximum = max((stage.get("accepted_findings") or 0 for stage in stages), default=0)
    rows = []
    for stage in stages:
        counts = _mapping(stage.get("candidate_counts"))
        statuses = _mapping(stage.get("status_counts"))
        runs = stage.get("executed_runs")
        accepted = stage.get("accepted_findings")
        raised = _candidate_denominator(counts)
        published = counts.get("publish")
        meter = ""
        if maximum and accepted is not None:
            meter = (
                f'<meter min="0" max="{maximum}" value="{accepted}" '
                'aria-label="Accepted findings"></meter>'
            )
        activity = (
            "recent"
            if (stage["stage"], stage["configured_model"]) in recent
            else "older"
        )
        row = _cells(
            [
                _stage_label(stage),
                _fmt_int(runs),
                _fmt_percent(statuses.get("completed", 0), runs),
                _fmt_int(statuses.get("failed", 0)),
                f'<span class="finding-score">{meter}<span class="finding-count">{_fmt_int(accepted)}</span></span>',
                _fmt_int(stage.get("sole_source_findings")),
                _fmt_decimal(stage.get("accepted_per_executed_run"), 3),
                _fmt_int(raised),
                _fmt_int(published),
                _fmt_percent(published, raised),
                _fmt_int(_mapping(stage.get("ledger")).get("request_count")),
            ]
        )
        role = ralph_stages.stage_role(stage["stage"])
        rows.append(
            row.replace(
                "<tr>",
                f'<tr data-filter="{activity}" data-role="{_escape(role)}" data-stage="{_escape(stage["stage"])}">',
                1,
            )
        )
    if not rows:
        return "<p>No agent stage statistics were recorded.</p>"
    return (
        '<section id="leaderboard"><h2>All agents</h2>'
        '<p class="note">Role groups related passes. Search by stage or model. Activity uses eligible health samples in the last 24 hours. '
        "Runs exclude skips. Accepted counts findings, unique counts sole contributions. "
        "Accept % divides published candidates by assessed candidates raised. Multiple candidates can merge into one finding. "
        "Compare agents on similar work using the paired results below.</p>"
        + _interactive_table(
            [
                "Agent / model",
                "Runs",
                "Completion",
                "Failed",
                "Accepted",
                "Unique",
                "Per run",
                "Raised",
                "Published",
                "Accept %",
                "Requests",
            ],
            rows,
            "agents",
            [("recent", "Active in 24h"), ("older", "No sample in 24h")],
            controls=(
                _table_filter(
                    "role", (ralph_stages.stage_role(s["stage"]) for s in stages)
                )
                + _table_filter("stage", (s["stage"] for s in stages))
            ),
        )
        + "</section>"
    )


def _paired_section(summary):
    paired = _mapping(summary.get("adversarial_comparison"))
    names = sorted(
        set(_mapping(paired.get("sole_accepted")))
        | set(_mapping(paired.get("shared_accepted")))
    )
    if not names:
        body = "<p>No adversarial model comparison was recorded.</p>"
    else:
        rows = []
        sole = _mapping(paired.get("sole_accepted"))
        shared = _mapping(paired.get("shared_accepted"))
        for name in names:
            rows.append(
                _cells(
                    [
                        _escape(name),
                        _fmt_int(sole.get(name)),
                        _fmt_int(shared.get(name)),
                    ]
                )
            )
        body = _data_table(
            [
                "Model group",
                "Sole accepted",
                "Shared accepted",
            ],
            rows,
        )
    note = _field(
        paired,
        "note",
        default="Observed reviews with at least two completed adversarial passes across providers; this is not recall or causality.",
    )
    return (
        '<section id="paired"><h2>Adversarial model comparison</h2>'
        + _section_note(note)
        + f"<p>Completed reviews: {_fmt_int(_field(paired, 'completed_reviews'))}</p>"
        + body
        + "</section>"
    )


def _model_section(summary):
    models = _list(_mapping(summary.get("usage")).get("models"))
    return (
        '<section id="models"><h2>Model usage</h2>'
        + (
            _usage_table(models, "model")
            if models
            else "<p>No model usage was recorded.</p>"
        )
        + "</section>"
    )


def _routing_section(summary):
    tiers = summary.get("routing_tiers")
    rows = []
    for tier in _record_rows(tiers):
        rows.append(
            "<tr>"
            f"<td>{_escape(_field(tier, 'name', default='unknown'))}</td>"
            f"<td>{_fmt_int(_field(tier, 'count'))}</td>"
            "</tr>"
        )
    body = (
        "<p>No routing tier statistics were recorded.</p>"
        if not rows
        else "<table><thead><tr><th>Tier</th><th>Reviews</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )
    return '<section id="routing"><h2>Routing outcomes</h2>' + body + "</section>"


def _distribution_section(summary):
    distributions = _mapping(summary.get("distributions"))
    if not distributions:
        return '<section id="distributions"><h2>Review distributions</h2><p>No distributions were recorded.</p></section>'
    labels = {
        "saved_review_tools": "Tool calls",
        "saved_review_model_seconds": "Model seconds",
        "saved_review_conceptual_concern_citations": "Conceptual concern citations",
        "saved_review_conceptual_concern_alternatives": "Conceptual concern alternatives",
    }
    rows = []
    for key, label in labels.items():
        record = _mapping(distributions.get(key))
        formatter = _fmt_decimal
        rows.append(
            "<tr>"
            f"<td>{_escape(label)}</td>"
            f"<td>{_fmt_int(_field(record, 'count'))}</td>"
            f"<td>{formatter(_field(record, 'median'))}</td>"
            f"<td>{formatter(_field(record, 'p90'))}</td>"
            f"<td>{formatter(_field(record, 'max'))}</td>"
            "</tr>"
        )
    return (
        '<section id="distributions"><h2>Review distributions</h2>'
        "<table><thead><tr><th>Metric</th><th>Count</th><th>Median</th><th>P90</th><th>Max</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></section>"
    )


def _review_sort_key(review):
    number = _number(_field(review, "job_id"))
    return number if number is not None else -1


def _sorted_reviews(summary):
    reviews = [
        review for review in _list(summary.get("reviews")) if isinstance(review, dict)
    ]
    return sorted(reviews, key=_review_sort_key, reverse=True)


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


def _stats_style():
    return """header { position: fixed; inset: 0 auto 0 0; width: 15rem; background: var(--surface); border-right: 1px solid var(--rule); padding: 1.5rem 1rem; display: flex; flex-direction: column; z-index: 5; overflow-y: auto; }
.brand { display: flex; align-items: baseline; gap: .6ch; font-size: 1.35rem; font-weight: 800; text-decoration: none; color: var(--accent); text-shadow: 0 0 .5em var(--glow); }
.brand:hover { background: none; color: var(--accent); }
.brand-mark { color: var(--muted); font-weight: 400; text-shadow: none; }
.cursor { display: inline-block; width: .6em; height: 1em; margin-left: .1ch; vertical-align: -.12em; background: var(--accent); box-shadow: 0 0 .5em var(--glow); animation: blink 1.1s steps(1) infinite; }
@keyframes blink { 50% { opacity: 0; } }
@media (prefers-reduced-motion: reduce) { .cursor { animation: none; } }
.header-top { padding: 0 .4rem 2rem; }
.mobile-menu { display: none; }
.as-of { display: flex; flex-wrap: wrap; justify-content: space-between; color: var(--muted); font-size: .76rem; margin-bottom: .75rem; }
.nav-label { color: var(--muted); font-size: .72rem; padding: 0 .4rem; }
.nav-label::before { content: "# "; }
.nav-label { text-transform: lowercase; }
nav { display: grid; gap: 0; margin: .4rem 0 0; }
nav a { display: flex; align-items: center; gap: 1ch; text-decoration: none; color: var(--text); padding: .3rem .4rem; }
nav a::before { content: " "; white-space: pre; width: 1ch; color: var(--accent); }
nav svg { display: none; }
nav a:hover { background: var(--raised); color: var(--accent); }
nav a[aria-current] { background: var(--accent); color: var(--bg); font-weight: 700; }
nav a[aria-current]::before { content: ">"; color: var(--bg); }
nav[aria-label="Repositories"] { margin-bottom: 1.5rem; }
.sidebar-tools { margin-top: auto; padding: 2rem .4rem 0; display: grid; gap: .6rem; font-size: .78rem; justify-items: start; }
.sidebar-tools a { color: var(--muted); text-decoration: none; }
.sidebar-tools a:hover { color: var(--bg); }
main { max-width: 112rem; margin-left: 15rem; padding: 2rem clamp(1rem, 3vw, 3rem) 3rem; }
h1 { font-size: 1.6rem; margin: 0; }
h1::before { content: "$ "; color: var(--muted); text-shadow: none; }
h2 { font-size: 1rem; margin: 0 0 .7rem; }
h3 { font-size: .95rem; }
p { margin: .6rem 0 1rem; }
.subtitle, .note, .subline, .kpi-detail { color: var(--muted); }
.subline { display: block; font-size: .78rem; margin-top: .15rem; overflow-wrap: anywhere; }
.subtitle { margin: .3rem 0 1.6rem; }
.subtitle::before { content: "# "; }
.cards { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 1rem; margin: 1.5rem 0; }

.cards.usage-cards { grid-template-columns: repeat(auto-fit, minmax(min(100%, 15rem), 1fr)); }
.card, section { background: var(--surface); border: 1px solid var(--rule); padding: 1.25rem; }
section { margin-top: 1.75rem; }
.card { position: relative; border-left: 3px solid var(--card-accent, var(--accent)); }
.card:nth-child(2) { --card-accent: var(--violet); }
.card:nth-child(3) { --card-accent: var(--amber); }
.card:nth-child(4) { --card-accent: var(--cyan); }
.kpi-label { color: var(--muted); font-size: .72rem; text-transform: lowercase; }
.kpi-label::before { content: "> "; color: var(--card-accent, var(--accent)); }
.kpi-value, .big { overflow-wrap: anywhere; font-size: clamp(1.5rem, 2.5vw, 2.2rem); font-weight: 700; color: var(--card-accent, var(--accent)); text-shadow: 0 0 .5em var(--glow); font-variant-numeric: tabular-nums; }
.kpi-detail { font-size: .8rem; }
.split { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 22rem), 1fr)); gap: 1.25rem; }
.split > section { min-width: 0; }
.table-wrap { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-size: .85rem; }
th, td { padding: .55rem .8rem; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }
th { font-size: .72rem; font-weight: 400; color: var(--muted); background: transparent; white-space: nowrap; border-bottom: 1px dashed var(--rule); }
tbody tr:last-child > td { border-bottom: 0; }
tbody tr:hover { background: var(--raised); box-shadow: inset 2px 0 var(--accent); }
td { font-variant-numeric: tabular-nums; }
.outcome-cards details[open] { min-width: min(25rem, 65vw); overflow-wrap: anywhere; }
.outcome-cards pre { white-space: pre-wrap; }
.reviews-list td { padding-top: .35rem; padding-bottom: .35rem; white-space: nowrap; }
.review-title { display: block; max-width: 50ch; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.severity.zero { color: var(--muted); }
.severity.minor { color: var(--violet); }
.severity.suggestion { color: var(--cyan); }
.severity.major { color: var(--amber); font-weight: 700; }
.severity.critical { color: var(--bg); background: var(--red); font-weight: 700; }
.exact summary { color: inherit; text-decoration: underline dotted var(--rule); }
.exact summary::before { content: ""; }
.numeric { text-align: right; white-space: nowrap; }
.nowrap { white-space: nowrap; }
td:first-child { min-width: 5rem; }
.key-values { display: grid; grid-template-columns: minmax(8rem, 1fr) 1fr; gap: .4rem 1rem; margin: .5rem 0; min-width: 15rem; }
.key-values dt { color: var(--muted); }
.key-values dt::after { content: ":"; }
.key-values dd { margin: 0; overflow-wrap: anywhere; }
details { margin: .2rem 0; }
main > details { margin: 1.25rem 0; }
details[open] > summary { margin-bottom: .75rem; }
.list-controls, .pagination { display: flex; gap: 1rem; align-items: end; flex-wrap: wrap; margin: 1rem 0; }
.list-controls:first-child { margin-top: 0; }
.list-controls label { display: flex; flex-direction: column; gap: .3rem; font-size: .75rem; color: var(--muted); }
input, select, button { font: inherit; padding: .4rem .7rem; border: 1px solid var(--rule); background: var(--bg); color: var(--text); border-radius: 0; }
input { width: min(23rem, 100%); caret-color: var(--accent); }
input::placeholder { color: var(--muted); }
button { cursor: pointer; }
button:disabled { opacity: .4; cursor: default; }
a:focus-visible, summary:focus-visible, button:focus-visible, input:focus-visible, select:focus-visible { outline: 1px solid var(--accent); outline-offset: 2px; }
.pagination { justify-content: flex-end; font-size: .8rem; }
[hidden] { display: none !important; }
footer { margin-left: 15rem; padding: 0 1.2rem 2rem; color: var(--muted); font-size: .75rem; }
footer::before { content: "-- "; }
.preview { background: var(--amber); color: var(--bg); padding: .5rem; }
.chart { margin: 0; padding: 1rem; background: var(--bg); border: 1px solid var(--border); }
.chart figcaption { font-weight: 700; }
.section-heading { display: flex; justify-content: space-between; align-items: center; gap: 1rem; flex-wrap: wrap; }
.section-heading h2 { margin: 0; }
.chart-controls { display: flex; gap: 0; border: 1px solid var(--rule); }
.chart-controls button { border: 0; background: transparent; padding: .25rem .7rem; font-size: .78rem; color: var(--muted); }
.chart-controls button[aria-pressed="true"] { background: var(--accent); color: var(--bg); }
.trend-notes { margin-top: 1rem; font-size: .78rem; }
.note { font-size: .8rem; max-width: 100ch; }
.token-filters { margin: 0; padding: .75rem 0; background: var(--bg); border-bottom: 1px dashed var(--rule); display: grid; grid-template-columns: repeat(auto-fit, minmax(7rem, 1fr)); gap: .75rem; }
.token-filters label { min-width: 0; }
.token-filters select { width: 100%; padding: .4rem; font-size: .85rem; text-overflow: ellipsis; }
.token-charts { margin: 1.25rem 0; display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 30rem), 1fr)); gap: 1.25rem; }
.token-charts section { margin: 0; min-width: 0; }
.token-charts section:first-child:nth-last-child(odd) { grid-column: 1 / -1; }
#tokens form { position: sticky; top: 0; z-index: 4; margin: 0 0 1rem; background: var(--bg); }
.token-more { align-self: end; overflow-wrap: anywhere; }
.token-more[open] { grid-column: 1 / -1; }
.token-more summary { padding: .4rem 0; font-size: .85rem; }
.token-more .token-filters { border: 0; padding: .5rem 0 0; }
.token-help { margin: 0 0 1rem; }
#tokens { transition: opacity .15s; }
#tokens.loading { opacity: .6; }
.token-plot { position: relative; }
.token-plot svg { display: block; max-width: 100%; touch-action: pan-y; }
.token-plot svg:focus-visible { outline: 1px solid var(--accent); }
.token-plot text { fill: var(--muted); font: 11px var(--mono); }
.token-grid { stroke: var(--border); }
.token-rule { stroke: var(--text); }
.token-line { fill: none; stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
.token-change { stroke: var(--amber); stroke-dasharray: 2 4; opacity: .55; }
.token-update { stroke: var(--muted); }
.token-point { opacity: .5; }
.token-ring { fill: none; stroke: var(--text); }
.token-tabs { display: flex; flex-wrap: wrap; gap: 0 .4rem; margin: 0 0 .75rem; padding: 0; border: 0; border-bottom: 1px solid var(--rule); }
.token-tabs label { position: relative; cursor: pointer; }
.token-tabs input { position: absolute; inset: 0; margin: 0; opacity: 0; cursor: pointer; }
.token-tabs span { display: block; padding: .5rem .9rem; border-bottom: 2px solid transparent; color: var(--muted); }
.token-tabs input:checked + span { border-color: var(--accent); color: var(--text); font-weight: 700; }
.token-tabs input:focus-visible + span { outline: 1px solid var(--accent); }
.token-changes td:first-child { white-space: nowrap; }
.token-day { opacity: .35; }
.token-area { stroke: var(--surface); stroke-width: 1; }
.token-spark { display: block; margin-left: auto; }
.token-spark polyline { fill: none; stroke: var(--accent); stroke-width: 1.5; }
.token-spark circle { fill: var(--accent); }
.token-moved { white-space: nowrap; font-size: .8rem; display: flex; justify-content: space-between; align-items: end; gap: 1ch; margin-top: .4rem; color: var(--text); }
.token-expanded { padding: .5rem 0; max-width: 64rem; }
.token-open:hover { background: none; }
.token-dot { stroke: var(--surface); stroke-width: 2; }
.token-legend { display: flex; flex-wrap: wrap; gap: .2rem 1.2rem; font-size: .78rem; margin-bottom: .5rem; }
.token-legend i, .token-tooltip i { display: inline-block; width: 1ch; height: 1ch; margin-right: .7ch; background: var(--key); }
.token-legend i.line { width: 2ch; height: 2px; vertical-align: middle; }
.token-legend i.dashed { background: repeating-linear-gradient(to right, var(--key) 0 5px, transparent 5px 8px); }
.token-tooltip { position: absolute; top: .5rem; z-index: 3; box-sizing: border-box; width: max-content; padding: .5rem .7rem; background: var(--raised); border: 1px solid var(--rule); font-size: .78rem; pointer-events: none; }
.token-tooltip i { width: 1.6ch; height: 2px; vertical-align: middle; }
.token-tooltip b { margin-right: 1ch; }
.token-tooltip-title { color: var(--muted); }
.token-stage { padding: 0; border: 0; background: none; font-weight: 700; text-align: left; overflow-wrap: anywhere; }
.token-stage[aria-expanded="true"] { color: var(--accent); }
.token-stage::before { content: "[+] "; color: var(--muted); font-weight: 400; }
.token-stage[aria-expanded="true"]::before { content: "[-] "; }
[data-table] td { white-space: nowrap; }
[data-table] .review-title { max-width: 44ch; }
.review-title-cell { display: inline-flex; align-items: center; gap: .5rem; max-width: 100%; }
.outcome-badge { display: inline-flex; align-items: center; flex: 0 0 auto; cursor: help; }
.outcome-badge.caution { color: var(--amber); }
.outcome-badge.failed { color: var(--red); }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
tr.clickable-row { cursor: pointer; }
tr.clickable-row:hover { background: var(--raised); }
.token-lower { text-transform: lowercase; }
[data-table] th, [data-table] td { padding-left: .5rem; padding-right: .5rem; }
#leaderboard td:first-child { width: 30%; }
.finding-score { display: flex; align-items: center; justify-content: flex-end; gap: .8rem; font-variant-numeric: tabular-nums; }
.finding-score meter { width: 5rem; height: .6rem; flex: 0 0 auto; }
.finding-count { min-width: 5.5ch; text-align: right; }
meter { --meter: var(--accent); appearance: none; border: 0; height: .7rem; background: repeating-linear-gradient(to right, var(--raised) 0 .4rem, transparent .4rem .5rem); }
meter::-webkit-meter-bar { background: repeating-linear-gradient(to right, var(--raised) 0 .4rem, transparent .4rem .5rem); border: 0; border-radius: 0; height: inherit; }
meter::-webkit-meter-optimum-value { background: repeating-linear-gradient(to right, var(--meter) 0 .4rem, transparent .4rem .5rem); border-radius: 0; }
meter::-moz-meter-bar { background: repeating-linear-gradient(to right, var(--meter) 0 .4rem, transparent .4rem .5rem); border-radius: 0; }
.quota-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 19rem), 1fr)); gap: 1rem; margin: 1.2rem 0; }
[data-age]:not([data-age="current"]) :is(meter,.quota-timeline-bar) { opacity: .48; }
[data-age="stale"] :is(.note,small) { color: var(--amber); }
.quota-card { padding: 1.1rem; border: 1px solid var(--border); background: var(--bg); }
.quota-heading { display: flex; justify-content: space-between; align-items: center; gap: 1rem; margin-bottom: 1rem; }
.quota-heading h3 { margin: 0; text-transform: lowercase; font-size: 1rem; color: var(--accent); }
.plan { font-size: .72rem; color: var(--muted); }
.plan::before { content: "["; } .plan::after { content: "]"; }
.quota-window { margin: 1rem 0; }
.quota-label { display: flex; justify-content: space-between; gap: .8rem; font-size: .82rem; }
.quota-window meter { display: block; width: 100%; height: .8rem; margin: .45rem 0; }
.quota-window small { color: var(--muted); font-size: .7rem; }
.quota-window.low meter { --meter: var(--amber); }
.quota-timeline { margin-top: 1.5rem; }
.quota-timeline details { margin: .75rem 0; }
.quota-timeline-scroll { overflow-x: auto; }
.quota-timeline-grid { min-width: 48rem; }
.quota-timeline-row { display: grid; grid-template-columns: 15rem 1fr; border-bottom: 1px dashed var(--border); }
.quota-timeline-label { padding: .7rem .8rem .7rem 0; font-size: .78rem; }
.quota-timeline-label small { display: block; color: var(--muted); margin-top: .2rem; }
.quota-timeline-track { position: relative; min-height: 3.8rem; background: repeating-linear-gradient(to right, var(--border) 0 1px, transparent 1px var(--quota-tick)); }
.quota-timeline-axis { position: relative; height: 2rem; font-size: .7rem; color: var(--muted); }
.quota-timeline-axis span { position: absolute; transform: translateX(-50%); }
.quota-timeline-axis span:first-child { transform: none; }
.quota-timeline-axis span:last-child { transform: translateX(-100%); }
.quota-timeline-bar { --bar: var(--accent); position: absolute; top: 1.15rem; height: 1.4rem; border: 1px solid var(--bar); background: var(--bg); overflow: hidden; }
.quota-timeline-bar i { display: block; height: 100%; background: repeating-linear-gradient(135deg, var(--bar) 0 2px, transparent 2px 5px); }
.quota-timeline-bar.codex { --bar: var(--violet); }
.quota-timeline-bar.gemini { --bar: var(--cyan); }
.quota-timeline-marker { position: absolute; top: 0; bottom: 0; border-left: 1px solid var(--amber); box-shadow: 0 0 4px var(--amber); }
.sort-button { padding: 0; border: 0; background: transparent; color: inherit; font: inherit; text-transform: inherit; }
td code { color: var(--muted); }
.reviews-list .review-title { max-width: none; }
.reviews-list td:nth-child(2) { width: 100%; }
@media (min-width: 751px) {
  .reviews-list .review-title-cell { display: flex; width: 0; min-width: 100%; }
}
.reviews-list td:first-child { min-width: max-content; }
.reviews-list th, .reviews-list td { padding-inline: .45rem; }
.outcome-tag { cursor: help; }
.outcome-tag.caution { color: var(--amber); }
.outcome-tag.failed { color: var(--red); }
.sort-button:hover { color: var(--accent); }
.sort-button::after { content: " ~"; opacity: .5; }
[aria-sort="ascending"] .sort-button::after { content: " ^"; opacity: 1; color: var(--accent); }
[aria-sort="descending"] .sort-button::after { content: " v"; opacity: 1; color: var(--accent); }
.skip-link { position: fixed; top: -5rem; left: 1rem; z-index: 30; background: var(--accent); color: var(--bg); padding: .6rem; }
.skip-link:focus { top: .5rem; }
.diagnostics td { white-space: normal; overflow-wrap: anywhere; }
.diagnostics select { max-width: 25ch; }
@media (max-width: 1050px) {
  .diagnostics table, .diagnostics tbody { display: block; }
  .diagnostics thead { display: none; }
  .diagnostics tbody tr { display: block; padding: .65rem 0; border-bottom: 1px solid var(--border); }
  .diagnostics .table-wrap tr td { display: block; padding: .15rem 0; padding-left: 12ch; position: relative; border: 0; box-shadow: none; text-align: left; background: none; }
  .diagnostics td::before { content: attr(data-label); color: var(--muted); font-size: .76rem; position: absolute; left: 0; width: 12ch; }
  .diagnostics select { max-width: 100%; }
}
@media (min-width: 1800px) { main { margin-right: auto; } }
@media (max-width: 1200px) { #requests :is(th, td), #models :is(th, td) { padding-left: .35rem; padding-right: .35rem; } }
@media (min-width: 751px) and (max-width: 1100px) {
  .reviews-list th, .reviews-list td { padding-inline: .25rem; }
}
@media (max-width: 1000px) {
  .cards { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  header { position: static; width: auto; padding: 1rem; border-right: 0; border-bottom: 1px solid var(--rule); }
  .header-top { padding: 0 0 .75rem; }
  .nav-label { display: none; }
  nav { display: flex; overflow-x: auto; gap: .2rem; }
  nav a { padding: .3rem .5rem; flex-shrink: 0; }
  .sidebar-tools { padding: .8rem 0 0; display: flex; align-items: center; justify-content: space-between; }
  main { margin: 0; padding: 1.5rem 1rem; }
  footer { margin-left: 0; }
  header { display: grid; grid-template-columns: 1fr auto; align-items: center; gap: .5rem 1rem; padding: .75rem 1rem; }
  .header-top { padding: 0; }
  header nav, .preview { grid-column: 1 / -1; margin: 0; }
  header:has(.mobile-menu) { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: .5rem; }
  header:has(.mobile-menu) nav { display: none; }
  .mobile-menu { display: block; min-width: 0; width: 100%; font-size: .8rem; }
  .sidebar-tools { justify-self: end; }
  nav[aria-label="Repositories"] { margin: 0; font-size: .78rem; }
  nav[aria-label="Repositories"] a[aria-current] { background: none; color: var(--accent); }
  nav[aria-label="Repositories"] a[aria-current]::before { color: var(--accent); }
  .sidebar-tools { grid-row: 1; grid-column: 2; padding: 0; }
  .sidebar-tools a[download] { display: none; }
}
@media (max-width: 750px) {
  section, .card { padding: 1rem; }
  .cards { gap: .65rem; }
  .kpi-value { font-size: clamp(1.15rem, 6.4vw, 1.8rem); }
  .finding-score meter { display: none; }
  .finding-count { min-width: 0; }
  #tokens form { position: static; }
  #tokens .usage-cards { grid-template-columns: 1fr 1fr; gap: .6rem; }
  #tokens .card { padding: .8rem; min-width: 0; }
  #tokens .kpi-value { font-size: 1.5rem; }
  .token-moved { flex-wrap: wrap; white-space: normal; }
  .token-filters { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .token-tabs span { padding: .5rem .25rem; font-size: .78rem; }
  .token-tabs { gap: .15rem; }
  .list-controls:not(.token-filters) { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .5rem; }
  .list-controls :is(input, select) { min-width: 0; width: 100%; }
  .pagination { justify-content: space-between; gap: .2rem; }
  .pagination button { padding: .4rem; }
  .preview { order: 1; font-size: .75rem; }
  .as-of { font-size: .7rem; }
  .subtitle { font-size: .79rem; }
  .table-wrap th, .table-wrap td { padding: .45rem .6rem; }
  .table-wrap tr > :first-child { position: sticky; left: 0; z-index: 1; background: var(--surface); box-shadow: 1px 0 0 var(--border); }
  .table-wrap tbody tr:hover > :first-child { background: var(--raised); }
  .review-cards table, .review-cards tbody, .outcome-cards table, .outcome-cards tbody { display: block; }
  .review-cards thead, .outcome-cards thead { display: none; }
  .review-cards tbody tr, .outcome-cards tbody tr { display: flex; flex-wrap: wrap; align-items: baseline; gap: .2rem 1ch; padding: .7rem 0; border-bottom: 1px solid var(--border); }
  .review-cards .table-wrap td, .outcome-cards .table-wrap td { display: block; position: static; padding: 0; border: 0; box-shadow: none; background: none; min-width: 0; white-space: normal; text-align: left; }
  .review-cards .review-title { white-space: normal; overflow-wrap: anywhere; }
  .review-cards td.severity.zero { display: none; }
  .review-cards td:nth-child(1) { order: 1; flex: 1 0 max-content; white-space: nowrap; }
  .review-cards td.severity { order: 2; flex: none; }
  .review-cards td.severity::before { content: "["; }
  .review-cards td.severity.critical::after { content: " critical]"; }
  .review-cards td.severity.major::after { content: " major]"; }
  .review-cards td.severity.minor::after { content: " minor]"; }
  .review-cards td.severity.suggestion::after { content: " suggestions]"; }
  .review-cards .table-wrap td.severity.critical { background: var(--red); padding: 0 .5ch; }
  .review-cards td:nth-child(2) { order: 3; flex-basis: 100%; }
  .review-cards td:nth-child(n+7) { order: 4; color: var(--muted); font-size: .8rem; }
  .review-cards .run-count { margin-left: auto; }
  .review-cards .run-count a::after { content: " runs"; }
  .review-cards .run-count a[aria-label^="1 run "]::after { content: " run"; }
  .outcome-cards td:nth-child(1) { order: 1; flex: 1; }
  .outcome-cards td:nth-child(3) { order: 2; color: var(--muted); }
  .outcome-cards td:nth-child(2) { order: 3; flex-basis: 100%; }
  .outcome-cards td:nth-child(4) { order: 4; flex-basis: 100%; }
}
"""


def _script():
    return (
        theme.SCRIPT
        + """
for (const nav of document.querySelectorAll('header nav')) {
  const menu = document.createElement('select');
  menu.className = 'mobile-menu';
  menu.setAttribute('aria-label', nav.getAttribute('aria-label'));
  const scope = nav.getAttribute('aria-label') === 'Repositories';
  const links = [...nav.querySelectorAll('a')];
  for (const link of links) {
    menu.add(new Option(link.textContent, link.href, false, link.hasAttribute('aria-current')));
  }
  function destination(link) {
    const url = new URL(link.href);
    if (scope && location.hash) {
      const filters = new URLSearchParams(location.hash.slice(1));
      filters.delete('page');
      filters.delete('repository');
      url.hash = filters.toString();
    }
    return url.href;
  }
  if (scope) nav.addEventListener('click', event => {
    const link = event.target.closest('a');
    if (link) link.href = destination(link);
  });
  menu.addEventListener('change', () => { location.href = destination(links[menu.selectedIndex]); });
  nav.after(menu);
}
const freshness = document.querySelector('[data-stats-freshness]');
if (freshness) {
  fetch(freshness.dataset.statsFreshness, {cache: 'no-store'})
    .then(response => response.ok ? response.json() : Promise.reject())
    .then(data => {
      if (typeof data.generated_at === 'string') {
        freshness.textContent = 'Updated ' + data.generated_at.slice(0, 16).replace('T', ' ') + ' UTC';
      }
    }).catch(() => {});
}
const leaderboard = document.querySelector('#leaderboard table');
if (leaderboard) {
  const headers = [...leaderboard.querySelectorAll('th')];
  headers.forEach((header, column) => {
    const button = document.createElement('button');
    button.className = 'sort-button';
    button.type = 'button';
    button.textContent = header.textContent;
    header.textContent = '';
    header.append(button);
    button.addEventListener('click', () => {
      const ascending = header.getAttribute('aria-sort') === 'descending';
      headers.forEach(h => h.removeAttribute('aria-sort'));
      header.setAttribute('aria-sort', ascending ? 'ascending' : 'descending');
      const rows = [...leaderboard.tBodies[0].rows];
      rows.sort((a, b) => {
        const x = a.cells[column].textContent.trim();
        const y = b.cells[column].textContent.trim();
        const nx = Number.parseFloat(x.replaceAll(',', ''));
        const ny = Number.parseFloat(y.replaceAll(',', ''));
        if (column && (Number.isNaN(nx) || Number.isNaN(ny))) {
          return Number.isNaN(nx) - Number.isNaN(ny);
        }
        return (ascending ? 1 : -1) * (column ? nx - ny : x.localeCompare(y));
      });
      leaderboard.tBodies[0].append(...rows);
      leaderboard.dispatchEvent(new Event('sorted'));
    });
  });
}
document.querySelectorAll('.data-list').forEach(list => {
  const index = list.querySelector('[data-outcomes]');
  const rows = index ? JSON.parse(index.textContent).map(([filter, text, markup]) =>
    ({dataset: {filter}, text, markup})) : [...list.querySelector('tbody').children];
  if (index) {
    list.addEventListener('toggle', async event => {
      const details = event.target;
      if (!details.open || !details.dataset.file || details.dataset.loaded) return;
      details.dataset.loaded = '1';
      const content = document.createElement('div');
      details.append(content);
      content.textContent = 'Loading evidence…';
      try {
        const response = await fetch(details.dataset.file);
        if (!response.ok) throw new Error();
        const item = (await response.json())[details.dataset.index];
        content.textContent = item.reason;
        for (const text of [item.evidence, [item.assessed_at, item.model].filter(Boolean).join(' · ')]) {
          if (!text) continue;
          const note = document.createElement('p');
          note.textContent = text;
          content.append(note);
        }
        if (item.source_evidence?.length) {
          const raw = document.createElement('details');
          const label = document.createElement('summary');
          label.textContent = 'Source evidence (JSON)';
          const pre = document.createElement('pre');
          pre.textContent = JSON.stringify(item.source_evidence, null, 2);
          raw.append(label, pre);
          content.append(raw);
        }
      } catch {
        content.textContent = 'Evidence unavailable. Refresh the page to retry.';
      }
    }, true);
  }
  const search = list.querySelector('[data-search]');
  const filter = list.querySelector('select[data-filter]');
  const runs = list.querySelector('[data-runs]');
  const warning = list.querySelector('[data-warning-filter]');
  const severity = list.querySelector('[data-severity]');
  const sort = list.querySelector('[data-review-sort]');
  const counts = !severity && !sort ? null : new Map(rows.map(row => [row, JSON.parse(row.dataset.severities || '{}')]));
  const top = list.querySelector('.pagination');
  const bottom = top.cloneNode(true);
  list.querySelector('.list-controls').after(top);
  list.append(bottom);
  top.hidden = bottom.hidden = false;
  top.tabIndex = -1;
  const params = new URLSearchParams(location.hash.slice(1));
  const stage = list.querySelector('[data-stage-filter]');
  const model = list.querySelector('[data-model-filter]');
  const role = list.querySelector('[data-role-filter]');
  const controls = {q: search, status: filter, warning, severity, runs, sort, stage, model, role};
  for (const [name, control] of Object.entries(controls)) {
    if (!control || !params.has(name)) continue;
    control.value = params.get(name);
    if (control.selectedIndex === -1) control.selectedIndex = 0;
  }
  const searchable = new Map(rows.map(row => [row, index ? row.text.toLocaleLowerCase() : row.dataset.pr
    ? row.querySelector('.review-title').textContent.toLocaleLowerCase()
    : (row.textContent + ' ' + [...row.querySelectorAll('[data-search-text]')]
    .map(cell => cell.dataset.searchText).join(' ')).toLocaleLowerCase()]));
  const size = """
        + str(LIST_PAGE_SIZE)
        + """;
  const bySeverity = !sort ? rows : [...rows].sort((a, b) => {
    for (const level of ['critical', 'major', 'minor', 'suggestion', 'unknown']) {
      const difference = (counts.get(b)[level] || 0) - (counts.get(a)[level] || 0);
      if (difference) return difference;
    }
    return 0;
  });
  let order = rows;
  let page = Math.max(0, (parseInt(params.get('page'), 10) || 1) - 1);
  function render() {
    const query = search.value.trim().toLocaleLowerCase();
    const sorted = sort && sort.value === 'severity' ? bySeverity : rows;
    if (sorted !== order) {
      list.querySelector('tbody').append(...sorted);
      order = sorted;
    }
    const reference = reviewReference(query);
    const commit = runs && !reference && /^[a-f0-9]{4,40}$/.test(query);
    const candidates = sorted.filter(row => {
      if (!row.dataset.pr) return searchable.get(row).includes(query);
      if (reference) return row.dataset.pr === reference.number
        && (!reference.repo || row.dataset.repository === reference.repo);
      if (/^[a-f0-9]{4,40}$/.test(query)) return row.querySelector('code').dataset.searchText.startsWith(query);
      return searchable.get(row).includes(query);
    });
    if (commit && candidates.length && !candidates.some(row => row.dataset.latest === '1')) {
      runs.value = 'all';
    }
    const matches = candidates.filter(row => (!runs || runs.value === 'all' || row.dataset.latest === '1')
      && (!filter || !filter.value || (filter.value === 'saved'
        ? row.dataset.status !== 'skipped'
        : (row.dataset.status || row.dataset.filter) === filter.value))
      && (!role || !role.value || row.dataset.role === role.value)
      && (!stage || !stage.value || row.dataset.stage === stage.value)
      && (!model || !model.value || row.dataset.model === model.value)
      && (!warning || !warning.value || row.dataset.warning.split(' ').includes(warning.value))
      && (!severity || !severity.value || counts.get(row)[severity.value] > 0));
    page = Math.min(page, Math.max(0, Math.ceil(matches.length / size) - 1));
    const shown = new Set(matches.slice(page * size, (page + 1) * size));
    if (index) list.querySelector('tbody').innerHTML = [...shown].map(row => row.markup).join('');
    else rows.forEach(row => {
      const hidden = !shown.has(row);
      if (row.hidden !== hidden) row.hidden = hidden;
    });
    const range = matches.length
      ? `${page * size + 1}–${Math.min((page + 1) * size, matches.length)} of ${matches.length}`
      : 'No matching results';
    for (const bar of [top, bottom]) {
      bar.querySelector('[data-page]').textContent = range;
      bar.querySelector('[data-prev]').disabled = page === 0;
      bar.querySelector('[data-next]').disabled = (page + 1) * size >= matches.length;
    }
    const queryState = new URLSearchParams();
    for (const [name, control] of Object.entries(controls)) {
      if (control && control.value && control.selectedIndex !== 0) queryState.set(name, control.value);
    }
    const sortedColumn = list.querySelector('th[aria-sort]');
    if (sortedColumn) {
      queryState.set('column', sortedColumn.cellIndex);
      if (sortedColumn.getAttribute('aria-sort') === 'ascending') queryState.set('ascending', '1');
    }
    if (page) queryState.set('page', page + 1);
    if (queryState.size || location.hash.includes('=')) {
      history.replaceState(null, '', location.pathname + location.search + (queryState.size ? '#' + queryState : ''));
    }
    if (runs) {
      try { sessionStorage.setItem('ralph-reviews', location.pathname + location.hash); } catch {}
    }
  }
  if (list.closest('#leaderboard')) {
    const column = Number.parseInt(params.get('column'), 10);
    const header = leaderboard.tHead.rows[0].cells[column];
    if (header) {
      if (params.get('ascending') === '1') header.setAttribute('aria-sort', 'descending');
      header.querySelector('button').click();
      rows.splice(0, rows.length, ...leaderboard.tBodies[0].rows);
    }
    leaderboard.addEventListener('sorted', () => {
      rows.splice(0, rows.length, ...leaderboard.tBodies[0].rows);
      page = 0;
      render();
    });
  }
  const tbody = list.querySelector('tbody');
  tbody.addEventListener('click', event => {
    const row = event.target.closest('tr[data-href]');
    if (!row || event.target.closest('a, button, input, select, summary')) return;
    if (window.getSelection && window.getSelection().toString()) return;
    const href = row.dataset.href;
    if (event.metaKey || event.ctrlKey) window.open(href, '_blank', 'noopener');
    else window.location.href = href;
  });
  tbody.addEventListener('auxclick', event => {
    if (event.button !== 1) return;
    const row = event.target.closest('tr[data-href]');
    if (!row || event.target.closest('a')) return;
    window.open(row.dataset.href, '_blank', 'noopener');
  });
  if (index) {
    for (const link of document.querySelectorAll('#addressed a')) {
      link.addEventListener('click', event => {
        event.preventDefault();
        filter.value = new URLSearchParams(link.hash.slice(1)).get('status');
        page = 0;
        render();
        top.scrollIntoView();
      });
    }
  }
  for (const control of Object.values(controls)) {
    if (control) control.addEventListener(control === search ? 'input' : 'change', () => { page = 0; render(); });
  }
  for (const bar of [top, bottom]) {
    bar.addEventListener('click', event => {
      if (!event.target.matches('button')) return;
      page += event.target.hasAttribute('data-prev') ? -1 : 1;
      render();
      top.focus();
      top.scrollIntoView({block: 'start'});
    });
  }
  list.querySelector('.list-controls').hidden = false;
  render();
});
"""
    )


def _wrap_tables(html_text):
    return html_text.replace(
        "<table>",
        '<div class="table-wrap" tabindex="0" role="region" aria-label="Scrollable data table"><table>',
    ).replace("</table>", "</table></div>")


def _header(summary, page_prefix="", active="Overview"):
    links = [
        ("reviews/", "Reviews"),
        ("index.html", "Overview"),
        ("agents/", "Agents"),
        ("addressed/", "Outcomes"),
        ("usage/", "Usage"),
        ("tokens/", "Trends"),
        ("limits/", "Limits"),
        ("health/", "Review health"),
    ]
    icons = {
        "Review health": "M3 12h4l3-8 4 16 3-8h4",
        "Overview": "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
        "Agents": "M8 21v-3a4 4 0 0 1 8 0v3 M12 3a4 4 0 1 0 0 8 4 4 0 0 0 0-8 M3 18v-2a4 4 0 0 1 3-4 M21 18v-2a4 4 0 0 0-3-4",
        "Reviews": "M5 3h14v18H5z M8 7h8 M8 11h8 M8 15h5",
        "Outcomes": "M4 12l5 5L20 6",
        "Trends": "M3 17l5-6 4 3 8-9 M3 21h18",
        "Usage": "M3 20h18 M6 16v-5 M12 16V4 M18 16V8",
        "Limits": "M4 7h16 M4 17h16 M8 4v6 M16 14v6",
    }
    nav = "".join(
        f'<a href="{page_prefix}{path}"'
        + (' aria-current="page"' if label == active else "")
        + f'><svg viewBox="0 0 24 24" aria-hidden="true"><path d="{icons[label]}"/></svg>{label}</a>'
        for path, label in links
    )
    scope = summary.get("repository_id")
    current_path = next(path for path, label in links if label == active)
    scope_root = page_prefix + ("../../" if scope else "")
    scopes = summary.get("repository_names") or {
        key: value.get("repository", key)
        for key, value in (summary.get("repositories") or {}).items()
    }
    scope_links = "".join(
        f'<a href="{_escape(scope_root + path)}"'
        + (' aria-current="true"' if key == scope else "")
        + f">{_escape(name)}</a>"
        for key, path, name in [
            (None, current_path, "All repositories"),
            *(
                (key, "repos/" + quote(key, safe="") + "/" + current_path, name)
                for key, name in scopes.items()
            ),
        ]
    )
    preview = _field(summary, "preview_notice", "")
    return (
        '<header><div class="header-top">'
        + f'<a class="brand" href="{page_prefix}reviews/"><span class="brand-mark" aria-hidden="true">~$</span>'
        + '<span>ralph<span class="cursor" aria-hidden="true"></span></span></a></div>'
        + f'<div class="nav-label">Repositories</div><nav aria-label="Repositories">{scope_links}</nav>'
        + (f'<p class="preview">{_escape(preview)}</p>' if preview else "")
        + '<div class="nav-label">Workspace</div><nav aria-label="Statistics">'
        + nav
        + '</nav><div class="sidebar-tools">'
        + '<button type="button" data-theme-toggle hidden>Switch theme</button>'
        + f'<a href="{page_prefix}stats.json" download>Download JSON ↓</a></div></header>'
    )


def _page(title, summary, body, page_prefix="", active="Overview"):
    return _wrap_tables(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_escape(title)} · ralph stats</title><link rel="stylesheet" href="{page_prefix}theme.css"><link rel="stylesheet" href="{page_prefix}stats.css"><script src="{page_prefix}stats.js" defer></script></head>
<body><a class="skip-link" href="#main">Skip to content</a>{_header(summary, page_prefix, active)}<main id="main"><div class="as-of"><span>{_escape(summary.get("repository") or "All repositories")}</span><span data-stats-freshness="{page_prefix}freshness.json">Refresh time unavailable</span></div>{body}</main>
<footer>{_escape(_source_status(summary))}</footer>
</body></html>
""")


def _key_value_table(values):
    return (
        '<dl class="key-values">'
        + "".join(
            f"<dt>{_escape(key)}</dt><dd>{_escape(value)}</dd>"
            for key, value in values.items()
        )
        + "</dl>"
    )


def _html(summary, repository_url, report_base_url):
    overview = _mapping(summary.get("overview"))
    failed = _mapping(overview.get("review_status")).get("failed", 0)
    cyber = overview.get("cyber_refusal_reviews")
    recent = []
    for review in _sorted_reviews(summary)[:5]:
        target = _report_url(review, report_base_url)
        title = review.get("pr_title") or "Untitled"
        recent.append(
            _cells(
                [
                    _pr_link(review, repository_url),
                    _link(target, title) if target else _escape(title),
                    _escape(review.get("reviewed") or "Undated"),
                ]
            )
        )
    body = (
        '<h1>Overview</h1><p class="subtitle">All saved history unless a period is shown.</p>'
        + f'<div class="cards overview-cards">{_top_kpis(summary)}</div>'
        + '<div class="split"><section><h2>Review exceptions</h2>'
        + f'<p><a href="reviews/#status=failed&amp;runs=all">{_fmt_int(failed)} failed reviews</a></p>'
        + f'<p><a href="reviews/#warning=cyber&amp;runs=all">{_fmt_int(cyber)} with cyber refusals</a> · '
        + _fmt_percent(cyber, overview.get("saved_reviews"))
        + " of saved reviews</p>"
        + '<p><a href="reviews/#warning=refused&amp;runs=all">Other refusals</a> · '
        '<a href="reviews/#warning=unverified&amp;runs=all">Verification failures</a></p>'
        '<a href="tokens/#tab=failures">Failure trends →</a></section>'
        "<section><h2>Coverage</h2>"
        + _coverage_table(summary)
        + '<p><a href="agents/">Explore agents →</a></p></section></div>'
        "<section><h2>Recent activity</h2>"
        + (
            _data_table(["PR", "Review", "Date (UTC)"], recent)
            if recent
            else "<p>No reviews yet.</p>"
        )
        + '<p><a href="reviews/">Latest reviews →</a></p></section>'
    )
    return _page("Overview", summary, body)


def _agents_html(summary, repository_url, report_base_url):
    body = (
        '<h1>Agents</h1><p class="subtitle">Findings and reliability by stage and configured model.</p>'
        + "<section><h2>Coverage snapshot</h2>"
        + _section_note(
            "Code review, historical context and verification are separate dimensions. "
            "Complete is a reported coverage status, not a guarantee of exhaustive review."
        )
        + _coverage_table(summary)
        + "</section>"
        + _leaderboard_section(summary)
        + _paired_section(summary)
        + _challenger_section(summary)
    )
    return _page("Agents", summary, body, "../", "Agents")


def _stage_html(summary, stage, repository_url, archive_base_url):
    ledger = _mapping(stage.get("ledger"))
    candidates = _mapping(stage.get("candidate_counts"))
    statuses = _mapping(stage.get("status_counts"))
    tracking = _mapping(stage.get("challenge_tracking"))
    findings = _list(stage.get("findings"))
    candidate_section = ""
    if tracking:
        candidate_section = _challenge_details(
            tracking, repository_url, archive_base_url
        )
    if findings:
        candidate_section += (
            "<section><h2>"
            + ("Earlier discovery findings" if tracking else "Candidate findings")
            + "</h2>"
            + _stage_findings_details(stage, repository_url, archive_base_url)
            + "</section>"
        )
    body = (
        "<p>"
        + _internal_link("index.html", "← All agents")
        + "</p><h1>"
        + _escape(stage.get("stage", "unknown"))
        + '</h1><p class="subtitle">'
        + _escape(stage.get("configured_model", "unknown"))
        + "</p>"
        + '<div class="cards">'
        + (
            _kpi(
                "Challenged candidates",
                _fmt_int(len(_list(tracking.get("candidates")))),
                f"{_fmt_int(tracking.get('runs'))} tracked runs including empty challenge records · older discovery excluded",
            )
            if tracking
            else _kpi(
                "Failed or invalid",
                _fmt_int(statuses.get("failed", 0) + statuses.get("invalid", 0)),
                "Executed runs only",
            )
            if not findings and not stage.get("accepted_findings")
            else _kpi(
                "Accepted findings",
                _fmt_int(stage.get("accepted_findings")),
                f"{_fmt_int(stage.get('sole_source_findings'))} unique; {_fmt_int(stage.get('shared_findings'))} shared",
            )
        )
        + _kpi(
            "Completion",
            _fmt_percent(statuses.get("completed", 0), stage.get("executed_runs")),
            f"{_fmt_int(stage.get('executed_runs'))} executed runs; skipped excluded",
        )
        + _kpi(
            "Request records",
            _fmt_int(ledger.get("request_count")),
            "Includes reruns and retries",
        )
        + _kpi(
            "Input tokens",
            _compact(ledger["tokens"]["input"])
            if _fmt_tokens(ledger, "input") != "N/A"
            else "N/A",
            "Partial · exact count below"
            if _fmt_tokens(ledger, "input").endswith("(partial)")
            else "Exact count below",
        )
        + "</div>"
        + candidate_section
        + '<div class="split"><section><h2>Run status</h2>'
        + _key_value_table({k: _fmt_int(v) for k, v in statuses.items()})
        + _key_value_table(
            {
                "Saved runs": _fmt_int(stage.get("saved_result_runs")),
                "Executed runs": _fmt_int(stage.get("executed_runs")),
            }
        )
        + "</section>"
        + "<section><h2>Reported coverage</h2>"
        + _key_value_table(
            {k: _fmt_int(v) for k, v in _mapping(stage.get("coverage_counts")).items()}
        )
        + "</section>"
        + (
            "<section><h2>"
            + ("Earlier discovery decisions" if tracking else "Candidate decisions")
            + "</h2>"
            + _key_value_table(
                {
                    ("unassessed" if k == "undisposed" else k): _fmt_int(v)
                    for k, v in candidates.items()
                }
            )
            + (
                _key_value_table(
                    {
                        "Selected among assessed": _fmt_percent(
                            candidates.get("publish"),
                            _candidate_denominator(candidates),
                        ),
                        "Accepted / executed run": _fmt_decimal(
                            stage.get("accepted_per_executed_run"), 3
                        ),
                        "Conceptual concerns": _fmt_int(
                            stage.get("conceptual_concerns")
                        ),
                    }
                )
                + '<p class="note">Selection uses publish, drop and unresolved candidates; unassessed candidates are excluded.</p>'
                if not tracking
                else '<p class="note">These counts belong to earlier discovery runs.</p>'
            )
            + "</section>"
            if findings or any(candidates.values())
            else ""
        )
        + "<section><h2>Usage</h2>"
        + _key_value_table(
            {
                "Request records": _fmt_int(ledger.get("request_count")),
                "Input tokens": _fmt_tokens(ledger, "input"),
                "Cached tokens": _fmt_tokens(ledger, "cached"),
                "Output tokens": _fmt_tokens(ledger, "output"),
                "Unknown usage records": _fmt_int(ledger.get("unknown_usage_count")),
            }
        )
        + "</section></div>"
    )
    return _page(str(stage.get("stage", "Agent")), summary, body, "../", "Agents")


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


def _subscription_datetime(value):
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return timestamp.astimezone(UTC) if timestamp.tzinfo is not None else None


def _subscription_time(value):
    timestamp = _subscription_datetime(value)
    return timestamp.strftime("%Y-%m-%d %H:%M UTC") if timestamp else "Unknown"


def _freshness(account, checked):
    observed = _subscription_datetime(account.get("observed_at"))
    if (
        account.get("status") != "ok"
        or not checked
        or not observed
        or observed > checked
    ):
        return "unknown"
    return "stale" if checked - observed > timedelta(minutes=15) else "current"


def _quota_timeline(subscriptions):
    checked = _subscription_datetime(subscriptions.get("checked_at"))
    if checked is None:
        return ""
    groups = {604800: [], 18000: []}
    for account in _list(subscriptions.get("accounts")):
        if not isinstance(account, dict) or account.get("status") != "ok":
            continue
        for window in _list(account.get("windows")):
            if not isinstance(window, dict):
                continue
            duration = _number(window.get("window_seconds"))
            reset = _subscription_datetime(window.get("resets_at"))
            used = _number(window.get("used_percent"))
            if (
                duration not in groups
                or reset is None
                or used is None
                or not 0 <= used <= 100
            ):
                continue
            start = reset - timedelta(seconds=duration)
            if start <= checked < reset:
                groups[duration].append((account, window, start, reset, 100 - used))
    charts = []
    for duration, windows in groups.items():
        if not windows:
            continue
        weekly = duration == 604800
        tick_seconds = 86400 if weekly else 3600
        origin = checked.replace(minute=0, second=0, microsecond=0)
        if weekly:
            origin = origin.replace(hour=0)
        origin -= timedelta(seconds=duration)
        tick_count = 14 if weekly else 10
        if max(window[3] for window in windows) > origin + timedelta(
            seconds=tick_count * tick_seconds
        ):
            tick_count += 1
        span = tick_count * tick_seconds
        marker = (checked - origin).total_seconds() / span * 100
        ticks = []
        for index in range(tick_count + 1):
            tick = origin + timedelta(seconds=tick_seconds * index)
            label = tick.strftime("%m/%d" if weekly else "%H:%M")
            ticks.append(
                f'<span style="left:{index / tick_count * 100:.4f}%">{label}</span>'
            )
        rows = []
        for account, window, start, reset, remaining in windows:
            left = (start - origin).total_seconds() / span * 100
            width = duration / span * 100
            label = f"{account.get('provider', 'Unknown').title()} · {window.get('name', 'Unknown')}"
            reset_text = reset.strftime("%b %d %H:%M UTC")
            tooltip = f"{label}: {remaining:.1f}% remaining. Inferred start {start.isoformat()}; resets {reset.isoformat()}"
            color = {"codex": " codex", "gemini": " gemini"}.get(
                account.get("provider"), ""
            )
            state = _freshness(account, checked)
            rows.append(
                f'<div data-age="{state}" class="quota-timeline-row"><div class="quota-timeline-label">'
                f"{_escape(label)}<small>{state} · resets {_escape(reset_text)}</small></div>"
                '<div class="quota-timeline-track">'
                f'<div class="quota-timeline-bar{color}" style="left:{left:.4f}%;width:{width:.4f}%" title="{_escape(tooltip)}">'
                f'<i style="width:{remaining:.4f}%"></i></div>'
                f'<span class="quota-timeline-marker" style="left:{marker:.4f}%" aria-hidden="true"></span>'
                "</div></div>"
            )
        title = "Weekly" if weekly else "5-hour"
        expanded = " open" if weekly else ""
        charts.append(
            f'<details{expanded}><summary>{title}</summary><div class="quota-timeline-scroll">'
            f'<div class="quota-timeline-grid" style="--quota-tick:{100 / tick_count:.4f}%"><div class="quota-timeline-row"><div></div>'
            '<div class="quota-timeline-axis">'
            + "".join(ticks)
            + "</div></div>"
            + "".join(rows)
            + "</div></div></details>"
        )
    if not charts:
        return ""
    return (
        '<div class="quota-timeline"><h3>Quota windows</h3>'
        + "".join(charts)
        + '<p class="note">Each bar spans one quota window. Its shaded portion shows remaining capacity. '
        "Starts are inferred from the reset time and window duration. The vertical line marks the proxy check "
        f"at {_escape(_subscription_time(subscriptions.get('checked_at')))}. "
        "Unknown or expired windows are omitted. All dates are UTC.</p></div>"
    )


def _subscriptions_section(summary):
    if summary.get("repository_id"):
        return '<p><a href="../../../usage/#subscriptions">View shared subscription capacity →</a></p>'
    counts = {"current": 0, "stale": 0, "unknown": 0}
    subscriptions = _mapping(summary.get("subscriptions"))
    cards = []
    checked = _subscription_datetime(subscriptions.get("checked_at"))
    for account in _list(subscriptions.get("accounts")):
        if not isinstance(account, dict):
            continue
        provider = _escape(account.get("provider", "unknown"))
        plan = _escape(account.get("plan") or "Unknown plan")
        windows = _list(account.get("windows")) if account.get("status") == "ok" else []
        credits = (
            _mapping(account.get("credits")) if account.get("status") == "ok" else {}
        )
        credit_note = ""
        if credits:
            if credits.get("unlimited") is True:
                balance = "Unlimited"
            elif credits.get("has_credits") is False:
                balance = "None"
            else:
                balance = credits.get("balance")
                balance = "Unknown" if balance is None else str(balance)
            credit_note = f'<p class="note">{provider} credits: {_escape(balance)}.</p>'
        observed = _subscription_datetime(account.get("observed_at"))
        state = _freshness(account, checked)
        counts[state] += 1
        stale = " · " + state
        if checked and observed and checked >= observed:
            stale += f" ({int((checked - observed).total_seconds() // 60)} min old)"
        observation = (
            f'<p class="note">Observed {_escape(_subscription_time(account.get("observed_at")))}{stale}. '
            "</p>"
            if windows or credits
            else ""
        )
        quotas = []
        for window in windows:
            if not isinstance(window, dict):
                continue
            used = _number(window.get("used_percent"))
            remaining = (
                f"{100 - used:.1f}%"
                if used is not None and 0 <= used <= 100
                else "Unknown"
            )
            meter = ""
            if remaining != "Unknown":
                meter = f'<meter min="0" max="100" value="{100 - used}" aria-label="Remaining quota"></meter>'
            low = " low" if used is not None and 80 <= used <= 100 else ""
            quotas.append(
                f'<div class="quota-window{low}"><div class="quota-label">'
                f"<span>{_escape(window.get('name', 'Unknown'))}</span><strong>{remaining} remaining</strong></div>"
                + meter
                + f"<small>Resets {_escape(_subscription_time(window.get('resets_at')))}</small></div>"
            )
        cards.append(
            f'<article class="quota-card" data-age="{state}"><div class="quota-heading">'
            f'<h3>{provider}</h3><span class="plan">{plan}</span></div>'
            + observation
            + (
                "".join(quotas)
                if quotas
                else '<p class="note">Quota unavailable. Remaining capacity is unknown.</p>'
            )
            + credit_note
            + "</article>"
        )
    status = (
        " · ".join(f"{count} {label}" for label, count in counts.items())
        if cards
        else "Capacity unavailable"
    )
    freshness = _subscription_time(subscriptions.get("checked_at"))
    body = (
        '<div class="quota-grid">' + "".join(cards) + "</div>"
        if cards
        else "<p>Subscription quota is unknown.</p>"
    )
    return (
        '<section id="subscriptions"><h2>Subscription capacity</h2>'
        + f"<p><strong>{status}</strong> · Checked {_escape(freshness)}</p>"
        + body
        + _quota_timeline(subscriptions)
        + "<details><summary>How capacity is measured</summary>"
        + _section_note(
            "Codex and Claude quota is read from CLIProxy observations of provider responses; checking it does not refresh the provider data. "
            "Gemini quota is queried from the Antigravity CLI on each check. "
            "Observations older than 15 minutes are marked stale. Quota includes all clients using the account. "
            "Unknown capacity is not unused capacity. Token totals below measure Ralph usage, not subscription capacity."
        )
        + "</details></section>"
    )


def _usage_html(summary):
    limitations = _mapping(summary.get("limitations"))
    notes = "".join(
        f"<li>{_escape(note)}</li>" for note in _list(limitations.get("notes"))
    )
    overview = _mapping(summary.get("overview"))
    body = (
        '<h1>Usage</h1><p class="subtitle">Subscription capacity, request usage and operational diagnostics.</p>'
        + _subscriptions_section(summary)
        + _usage_trends_section(summary)
        + '<p><a href="../tokens/#production">Weekly and cumulative production trends →</a></p>'
        + "<noscript><p>Charts need JavaScript.</p></noscript>"
        + _usage_section(summary)
        + _assessment_usage(summary)
        + _model_section(summary)
        + "<details><summary>Routing and review distributions</summary>"
        + _routing_section(summary)
        + _distribution_section(summary)
        + "</details>"
        + "<section><h2>Accounting and limitations</h2>"
        + "<p>"
        + _escape(_analysis(summary))
        + "</p>"
        + _key_value_table(
            {
                "Reviews without findings export": _fmt_int(
                    overview.get("findings_unavailable_reviews")
                ),
                "Reviews without stage diagnostics": _fmt_int(
                    overview.get("diagnostics_unavailable_reviews")
                ),
            }
        )
        + "<ul>"
        + (notes or "<li>No limitations were recorded.</li>")
        + "</ul></section>"
        + '<script type="module" src="usage.js"></script>'
    )
    return _page("Usage", summary, body, "../", "Usage").replace(
        "</head>", '<link rel="modulepreload" href="../tokens/charts.js"></head>', 1
    )


def _token_repositories(summary, repository_url):
    """Describe each repository with token data for links built by the page."""
    names = summary.get("repository_names") or {
        key: value.get("repository", key)
        for key, value in (summary.get("repositories") or {}).items()
    }
    urls = {
        review.get("repository_id"): review.get("repository_url") or repository_url
        for review in _list(summary.get("reviews"))
    }
    result = {}
    for key, name in names.items():
        base = _valid_http_base(urls.get(key))
        result[key] = {
            "name": name,
            "label": "bitcoin" if key == "core" else key,
            "pull": config.pull_request_url(base, "") if base else None,
        }
    return result


def _token_select(name, label, options, default=""):
    return (
        f'<label>{_escape(label)} <select name="{name}">'
        + "".join(
            f'<option value="{_escape(value)}"'
            + (" selected" if value == default else "")
            + f">{_escape(text)}</option>"
            for value, text in options
        )
        + "</select></label>"
    )


def _token_table(name, label):
    return (
        f'<div data-table="{name}"><div class="list-controls">'
        f'<label>Search {label} <input type="search"></label></div>'
        "<table><thead></thead><tbody></tbody></table>"
        '<div class="pagination"><button type="button">Previous</button>'
        '<span role="status" aria-live="polite"></span>'
        '<button type="button">Next</button></div></div>'
    )


def _tokens_html(summary, repository_url, report_base_url):
    months = sorted(_mapping(summary.get("token_months")))
    title = '<h1>Trends</h1><p class="subtitle">How token use, findings, speed and failures change over time.</p>'
    if not months:
        body = title + "<p>No token usage was recorded.</p>"
        return _page("Trends", summary, body, "../", "Trends")
    scope = summary.get("repository_id")
    everything = [("", "All")]
    filters = (
        _token_select(
            "range",
            "Period",
            [
                ("14", "14 days"),
                ("30", "30 days"),
                ("90", "90 days"),
                ("", "All"),
            ],
            "30",
        )
        + _token_select(
            "group", "Points", [("rolling", "7-day line"), ("week", "Weeks")]
        )
        + _token_select(
            "metric",
            "Measure",
            [
                ("input", "Input"),
                ("uncached", "Uncached input"),
                ("output", "Output"),
                ("total", "Input + output"),
            ],
        )
        + '<details class="token-more"><summary data-more>More filters</summary><div class="token-filters">'
        + ("" if scope else _token_select("repository", "Repository", everything))
        + _token_select("stage", "Stage", everything)
        + _token_select("tier", "Tier", everything)
        + _token_select("profile", "Profile", everything)
        + _token_select("model", "Model", everything)
        + "</div></details>"
    )
    tabs = [
        ("use", "Use"),
        ("findings", "Findings"),
        ("efficiency", "Efficiency"),
        ("time", "Time"),
        ("failures", "Failures"),
    ]
    tab_controls = "".join(
        f'<label><input type="radio" name="tab" value="{key}"'
        + (" checked" if key == "use" else "")
        + f"> <span>{label}</span></label>"
        for key, label in tabs
    )
    metric = "<span data-metric-name>Input tokens</span>"
    lower_metric = '<span class="token-lower" data-metric-name>Input tokens</span>'
    subject = "<span data-subject>per review</span>"
    data_root = "../../../tokens/" if scope else ""
    body = (
        title
        + f'<div id="tokens" data-months="{_escape(" ".join(months))}"'
        + f' data-root="{data_root}"'
        + f' data-repository="{_escape(scope or "")}"'
        + f' data-reports="{_escape(_valid_http_base(report_base_url) or "")}"'
        + f' data-changes="{_escape(json.dumps(_list(summary.get("token_changes")), separators=(",", ":")))}"'
        + f' data-repositories="{_escape(json.dumps(_token_repositories(summary, repository_url)))}">'
        + "<noscript><p>This page needs JavaScript. Totals are on the Usage page.</p></noscript>"
        + '<div data-content hidden><form autocomplete="off">'
        + f'<fieldset class="token-tabs" aria-label="View">{tab_controls}</fieldset>'
        + f'<div class="list-controls token-filters">{filters}<button type="reset">Reset filters</button></div></form>'
        + '<p class="note" role="status" data-load-status>Loading trends…</p>'
        + '<p class="note" data-period></p>'
        + '<p data-empty hidden>No matching reviews. <button type="button" data-all>Show all dates</button></p>'
        + '<details class="token-help"><summary>How to read this</summary><p class="note">'
        + f"Recorded requests start on {summary.get('token_start')}. Input includes cached tokens. "
        "Lines cover the seven days up to each day, or fewer at the start of the records, and stop where those days "
        "have fewer than five samples. Faint dots are single days, hollow when above the scale. With weeks, hollow points have fewer than "
        "five samples and * marks a partial week.</p>"
        '<p class="note">Medians use completed reviews; shares and cache rates also include superseded '
        "and failed reviews. Reviews appear once finished, under the UTC day they started. "
        "Cards compare the earlier and later half of the period. Dashed vertical lines mark a new stage or a model "
        "change. Select a marked day or press Enter to jump to its change log.</p></details>"
        + _token_use_panel(metric, lower_metric, subject)
        + _token_findings_panel(metric, lower_metric)
        + _token_efficiency_panel(metric, lower_metric)
        + _token_time_panel()
        + _token_failures_panel()
        + '<section><details class="token-changes"><summary>Model and engine changes</summary>'
        + '<p class="note">Dated by the first review that used them. Updates count new engine code or '
        + "configuration versions, which may not affect every stage.</p><table><thead><tr>"
        + "<th>Day</th><th>Updates</th><th>Model changes</th></tr></thead><tbody data-changes></tbody></table>"
        + "</details></section></div></div>"
        + f'<script type="module" src="{data_root}tokens.js"></script>'
        + '<div id="production">'
        + _charts_section(summary)
        + "</div>"
        + '<script type="module" src="../usage/usage.js"></script>'
    )
    # Filters start with the last 30 days, which the two newest files cover.
    preload = "".join(
        f'<link rel="preload" as="fetch" crossorigin href="{data_root}{month}.json">'
        for month in months[-2:]
    )
    preload += f'<link rel="modulepreload" href="{data_root}charts.js">'
    return _page("Trends", summary, body, "../", "Trends").replace(
        "</head>", preload + "</head>", 1
    )


def _token_panel(tab, cards, charts, rest):
    """Show the cards, one main chart, smaller supporting charts and tables."""

    def section(name, heading, note, height):
        return (
            f'<section><h2>{heading}</h2><p class="note">{note}</p>'
            f'<div data-chart="{name}" data-height="{height}"></div></section>'
        )

    main, *supporting = charts
    return (
        f'<div data-tab="{tab}" hidden><div class="cards usage-cards">'
        + "".join(
            f'<article class="card" data-kpi="{key}"><div class="kpi-label">{label}</div>'
            '<div class="kpi-value">–</div><div class="kpi-detail"></div></article>'
            for key, label in cards
        )
        + "</div>"
        + section(*main, 300)
        + '<div class="token-charts">'
        + "".join(section(*chart, 200) for chart in supporting)
        + f"</div>{rest}</div>"
    )


def _token_stage_table(name, heading, note):
    return (
        f'<section><h2>{heading}</h2><p class="note">{note}</p>'
        + _token_table(name, "stages")
        + "</section>"
    )


def _token_use_panel(metric, lower_metric, subject):
    return _token_panel(
        "use",
        [
            ("reviews", "Completed reviews"),
            ("median", "Median per review"),
            ("cache", "Cache hit rate"),
            ("lost", "Token share · superseded or failed"),
        ],
        [
            (
                "reviews",
                f"{metric} {subject}",
                "Median and 90th percentile of completed reviews.",
            ),
            (
                "cache-mix",
                f"Cached and uncached input {subject}",
                "Mean of completed reviews. Output is far smaller; choose it under Measure.",
            ),
            (
                "share",
                "Share by stage",
                f"{metric} by stage. The four largest stages keep their colours; the rest are combined.",
            ),
            (
                "cache-rate",
                "Cache hit rate",
                "Cached share of input, over requests that reported both.",
            ),
            (
                "lost",
                "Superseded or failed reviews",
                f"Their share of {lower_metric}. Ignores the tier and profile filters, which most of these reviews never recorded.",
            ),
        ],
        _token_stage_table(
            "stages",
            "Stages",
            f"{metric} of each stage, retries included. Runs, median, P90 and trend cover completed reviews. "
            "Open a stage for its chart and models.",
        )
        + "<section><h2>Reviews</h2>"
        + _section_note(
            "Usage covers the selected stage and model. Findings and PR size cover the whole review."
        )
        + _token_table("reviews", "reviews")
        + "</section>",
    )


def _token_findings_panel(metric, lower_metric):
    return _token_panel(
        "findings",
        [
            ("findings", "Findings"),
            ("per-finding", "Tokens per published finding"),
            ("found", "Reviews with findings"),
            ("alone", "One contributing stage"),
        ],
        [
            (
                "per-finding",
                f"{metric} per published finding",
                "All tokens of completed reviews divided by their findings, so reviews that found nothing count too.",
            ),
            (
                "finding-rate",
                "Findings per review",
                "Mean published findings in a completed review.",
            ),
            (
                "finding-sources",
                "Raised by one stage or several",
                "Share of findings. Another stage might have raised a finding had the first not run, so this is not proof of need.",
            ),
        ],
        _token_stage_table(
            "findings",
            "Stages that raise findings",
            f"Trend and per alone divide the {lower_metric} of a stage by the published findings only it raised; "
            "kept is the published share of what it raised. Reconciliation raises earlier concerns again, so its "
            "figures compare poorly with the rest. Stages that only check, plan or assess design are left out, "
            "but their tokens count in the charts above.",
        ),
    )


def _token_efficiency_panel(metric, lower_metric):
    return _token_panel(
        "efficiency",
        [
            ("turns", "Turns per review"),
            ("tools", "Tool calls per turn"),
            ("turn-input", "Input per request"),
            ("size", "PR size"),
        ],
        [
            (
                "size-bands",
                f"{metric} by PR size",
                "Median per completed review. A rise within a band is not explained by larger pull requests.",
            ),
            (
                "size-tokens",
                f"{metric} against PR size",
                "Horizontal axis shows router input size. Vertical axis shows tokens. Both use logarithmic scales.",
            ),
            (
                "size",
                "Pull request size",
                "Median size of the description, commits and patch given to the router. "
                "Reviews that skip the router, such as those with very large patches, have none.",
            ),
            (
                "tools-turn",
                "Tool calls per turn",
                "Higher means more calls are batched into each model turn.",
            ),
            (
                "input-turn",
                "Input per request",
                "Mean input tokens, cached or not, over requests that reported usage.",
            ),
            ("turns", "Turns per review", "Mean model turns in a completed review."),
        ],
        _token_stage_table(
            "efficiency",
            "Stages",
            "Turns and tool calls come from saved stage results of completed reviews. The trend shows tool "
            "calls per turn. Open a stage for its chart and models.",
        ),
    )


def _token_time_panel():
    return _token_panel(
        "time",
        [
            ("wall", "Median elapsed"),
            ("wall-p90", "P90 elapsed"),
            ("model-time", "Model time"),
            ("latency", "Request time"),
        ],
        [
            (
                "wall",
                "Elapsed time <span data-subject>per review</span>",
                "From the first model request to the last completed one. Time in the queue is not included.",
            ),
            (
                "model-time",
                "Model time <span data-subject>per review</span>",
                "Mean time waiting for completed requests, added across stages that ran in parallel.",
            ),
            (
                "request-time",
                "Request time",
                "Mean completed request, including the time to generate its answer.",
            ),
        ],
        '<section><h2>Models</h2><p class="note">Request time depends on effort and the length of the answer. '
        "Open a model for its chart and stages.</p>"
        + _token_table("models", "models")
        + "</section>"
        + _token_stage_table(
            "time",
            "Stages",
            "From a stage's first request to its last in completed reviews. Open a stage for its chart and models.",
        ),
    )


def _token_failures_panel():
    return _token_panel(
        "failures",
        [
            ("affected", "Reviews affected"),
            ("stage-runs", "Stage runs"),
            ("lost-runs", "Lost"),
            ("refused", "Of which refused"),
        ],
        [
            (
                "losses",
                "Stage runs lost",
                "Share of stage runs that failed, returned invalid output or were refused by the provider.",
            ),
            (
                "affected",
                "Reviews that lost a stage",
                "Reviews without saved results are not included.",
            ),
            (
                "loss-provider",
                "Lost by provider",
                "Share of each provider's stage runs that were lost.",
            ),
        ],
        '<section><h2>Affected reviews</h2><p><a href="../health/">Review health →</a></p>'
        + _token_table("affected", "affected reviews")
        + "</section>"
        + _token_stage_table(
            "failures",
            "Stages",
            "Saved results of finished reviews. Lost adds failed, invalid and refused. "
            "Earlier and later are the halves of the period, and need five runs each. Open a stage for its chart and models.",
        ),
    )


def _diagnostic_row(headers, values):
    cells = iter(headers)
    return re.sub(
        r"<td\b",
        lambda _: f'<td data-label="{_escape(next(cells))}"',
        _cells(values),
    )


def _limit_order(group):
    known = group["hit_known_runs"]
    rate = group["hit_runs"] / known if known else -1
    return -rate, -group["hit_runs"], -known


def _limits_html(summary, repository_url, archive_base_url):
    limits = _mapping(summary.get("limits"))
    labels = {
        "output_tokens": "Output tokens per response",
        "tool_calls": "Tool calls / turns",
        "context_calls": "Discussion lookups",
        "history_calls": "History lookups",
        "web_search_calls_per_response": "Web searches per response",
    }
    groups = limits.get("groups", [])
    headers = ["Stage / model", "Work limited", "Limit / cap", "Reached cap", "Details"]
    rows = []
    for group in sorted(groups, key=_limit_order):
        hits, known = group["hit_runs"], group["hit_known_runs"]
        measured = group["usage_known_runs"]
        rate = f"{hits / known:.1%} ({hits}/{known})" if known else "Unknown"
        stage = _escape(group["stage"])
        model = _escape(group["model"])
        label = _escape(labels.get(group["name"], group["name"]))
        examples = " · ".join(
            _report_name_link(
                _safe_report_name(run, "archive_name"),
                archive_base_url,
                f"{run['repository_id']}#{run['number']}",
                anchor="stage-" + group["stage"],
            )
            for run in group.get("examples", [])
        )
        details = (
            "<details><summary>Usage</summary>"
            f"{_fmt_int(group['runs'])} saved runs · Max used {_fmt_int(group['max_used'])}"
            + (f"<p>Recent affected runs<br>{examples}</p>" if examples else "")
            + "</details>"
        )
        row = _diagnostic_row(
            headers,
            [
                f'{stage}<span class="subline">{model}</span>',
                rate,
                f'{label} · {_fmt_int(group["cap"])}<span class="subline">{_escape(group["profile"])}</span>',
                f"{group['at_cap_runs']}/{measured}" if measured else "Unknown",
                details,
            ],
        )
        rows.append(
            row.replace(
                "<tr>",
                (
                    f'<tr data-filter="{_escape(group["name"])}" data-model="{model}" data-stage="{stage}">'
                ),
                1,
            )
        )
    controls = "".join(
        _table_filter(key, (group[key] for group in groups))
        for key in ("model", "stage")
    )
    affected_headers = ["Review", "Profile", "Stage", "Observation", "Report"]
    affected_rows = []
    for run in limits.get("recent_affected", []):
        reasons = []
        for name, value in run["limits"].items():
            label = labels.get(name, name)
            if value["hit"] is True:
                reasons.append(label + ": work limited")
            elif value["used"] is not None and value["used"] >= value["limit"]:
                reasons.append(label + ": reached cap")
        affected_rows.append(
            _diagnostic_row(
                affected_headers,
                [
                    _pr_link(run, repository_url) + f" / job {run['job_id']}",
                    _escape(run["profile"]),
                    _escape(run["stage"]),
                    _escape(", ".join(reasons)),
                    _report_name_link(
                        _safe_report_name(run, "archive_name"),
                        archive_base_url,
                        "Execution",
                        anchor="stage-" + run["stage"],
                    ),
                ],
            )
        )
    body = (
        '<h1>Limits</h1><p class="subtitle">All saved runs with measurements, ordered by the share '
        "of runs where work was limited. Open Usage for recent examples.</p>"
        "<details><summary>How to read limits</summary>"
        + _section_note(
            "Saved stage runs only; live work and overwritten retry attempts are excluded. "
            "Reaching a cap does not prove that review quality suffered. Compare affected reports before changing allowances. "
            "Skipped stages are excluded."
        )
        + f"<p>{_fmt_int(limits.get('uninstrumented_stage_runs'))} historical stage runs "
        + "without limit telemetry excluded.</p>"
    )
    if not rows:
        body += (
            "</details><section><h2>Awaiting first instrumented review</h2>"
            "<p>Measurements will appear after a new review saves its results "
            "and stats refresh.</p></section>"
        )
        return _page("Limits", summary, body, "../", "Limits")
    body += (
        _section_note(
            "Work limited counts observed output truncations, forced final answers or refused tool calls. "
            "The tool allowance also bounds model turns, so a forced final answer can occur below the tool call cap. "
            "Reached cap counts measured usage at or above the cap. Fractions use runs with known observations only. "
            "Output tokens and web searches show the maximum in one response, not the stage total. "
            "Web searches also consume the total tool allowance; reaching that smaller remaining allowance is counted under tool calls. "
            "Providers do not report whether the web search cap stopped additional searches, so work limited is unknown."
        )
        + '</details><section class="diagnostics"><h2>Token and tool limits</h2>'
        + _interactive_table(
            headers,
            rows,
            "limits",
            filters=[
                (key, labels.get(key, key))
                for key in sorted({g["name"] for g in groups})
            ],
            controls=controls,
        )
        + '</section><section class="diagnostics"><h2>Recent affected stage runs</h2>'
        + _section_note(
            "Newest job IDs first. Reports show the recorded limits for each stage."
        )
        + _data_table(affected_headers, affected_rows)
        + "</section>"
    )
    return _page("Limits", summary, body, "../", "Limits")


def _health_html(summary, archive_base_url):
    health = _mapping(summary.get("health"))
    groups = health.get("groups", [])
    alerts = sum(group["alert"] for group in groups)
    thin = sum(len(group["runs"]) < 5 for group in groups)
    headers = [
        "Stage / model",
        "Rule",
        "Affected",
        "Recent clean",
        "Reasons",
        "Examples",
    ]
    rows = []
    for group in groups:
        runs = group["runs"]
        examples = " ".join(
            _report_name_link(
                run.get("archive_name"),
                archive_base_url,
                f"#{run['number']}",
                anchor="stage-" + group["stage"],
            )
            for run in runs
            if run["reasons"]
        )
        clean = next((i for i, run in enumerate(runs) if run["reasons"]), len(runs))
        status = (
            "<strong>Alert</strong>"
            if group["alert"]
            else "Insufficient samples"
            if len(runs) < 5
            else "Below threshold"
        )
        rows.append(
            _diagnostic_row(
                headers,
                [
                    (
                        f"{_escape(group['repository_id'])} · {_escape(group['stage'])}"
                        f'<span class="subline">{_escape(group["model"])}</span>'
                    ),
                    status,
                    f"{group['affected']}/{len(runs)}",
                    f"{min(clean, 3)}/3",
                    _escape(
                        ", ".join(
                            f"{reason} ({count})"
                            for reason, count in group["reasons"].items()
                        )
                        or "None"
                    ),
                    examples or "—",
                ],
            )
        )
    latest = health.get("latest")
    updated = (
        datetime.fromtimestamp(latest, UTC).strftime("%Y-%m-%d %H:%M UTC")
        if latest is not None
        else "Unknown"
    )
    body = (
        '<h1>Review health</h1><p class="subtitle">Last 24 hours · Last eligible sample '
        + updated
        + "</p>"
    )
    if rows:
        body += (
            '<div class="cards">'
            + _kpi("At alert threshold", str(alerts), "At least 3 affected out of 5")
            + _kpi("Below threshold", str(len(groups) - alerts - thin), "Five samples")
            + _kpi("Insufficient samples", str(thin), "Fewer than five samples")
            + '</div><section class="diagnostics"><h2>Stage health</h2>'
            + _section_note(
                "Each group shows up to five runs. Recent clean counts consecutive unaffected runs, newest first, up to three."
            )
            + _data_table(headers, rows)
            + "</section>"
        )
    else:
        body += (
            "<section><h2>No eligible samples in the last 24 hours</h2>"
            "<p>Health is unknown. A saved stage needs a dated usage request to qualify.</p></section>"
        )
    body += (
        "<details><summary>How alerts and recovery work</summary>"
        + _section_note(
            "Telegram alerts when three or more of the last five eligible runs are affected "
            "within 24 hours for a repository, stage and model. Failures, output truncation and "
            "unrepaired coverage evidence count. Ordinary partial coverage, repaired evidence and tool-cap saturation do not. "
            "An incident recovers after three fresh consecutive successful runs. This snapshot shows the rule, "
            "which can differ from an open incident."
        )
        + _section_note(
            "Only saved results are included. Live work and overwritten retry attempts are excluded. "
            "Dates use the last completed usage request for each stage. "
            f"{health.get('undated_runs', 0)} saved stage runs lack a usable date."
        )
        + "</details>"
    )
    return _page(
        "Review health", summary, body, page_prefix="../", active="Review health"
    )


def _export(summary):
    """Keep the totals; the pages list individual reviews and findings."""
    export = {
        key: value
        for key, value in summary.items()
        if key
        not in {
            "repositories",
            "reviews",
            "recent_reviews",
            "formal_runs",
            "token_months",
            "token_changes",
        }
    }
    if "stages" in summary:
        export["stages"] = [
            {
                key: value
                for key, value in stage.items()
                if key not in {"findings", "challenge_tracking"}
            }
            for stage in summary["stages"]
        ]
    if "addressed_findings" in summary:
        export["addressed_findings"] = {
            key: value
            for key, value in summary["addressed_findings"].items()
            if key != "findings"
        }
    return export


def save_stats(
    output_dir: Path,
    summary: dict,
    repository_url: str,
    report_base_url: str,
    *,
    archive_base_url: str,
):
    """Write the public statistics views, agent details and matching JSON."""
    output_dir = Path(output_dir)
    output_dir.mkdir(mode=0o755, parents=True, exist_ok=True)

    def write(name, content):
        target = output_dir / name
        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        report._write_public_file(target, content, skip_unchanged=True)

    write(
        "stats.json",
        json.dumps(
            _export(summary), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        + "\n",
    )
    write("theme.css", theme.STYLE)
    write("stats.css", _stats_style())
    write("stats.js", _script())
    for name in ("tokens/charts.js", "tokens/tokens.js", "usage/usage.js"):
        source = Path(__file__).parent / Path(name).name
        write(name, source.read_text(encoding="utf-8"))
    for month, data in (summary.get("token_months") or {}).items():
        if data is None:
            continue  # Repository pages read the files for all repositories.
        write(
            f"tokens/{month}.json",
            json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n",
        )
    for name, render in (
        ("index.html", _html),
        ("agents/index.html", _agents_html),
        ("reviews/index.html", _reviews_html),
    ):
        write(name, render(summary, repository_url, report_base_url))
    urls = _assessment_chunks(_addressed_findings(summary), write)
    write(
        "addressed/index.html",
        _addressed_html(summary, repository_url, report_base_url, urls),
    )
    current = {name for name, _ in urls.values()}
    for path in (output_dir / "addressed").glob("evidence-*.json"):
        if (
            re.fullmatch(r"evidence-[0-9a-f]{24}[.]json", path.name)
            and path.name not in current
        ):
            path.unlink()
    reviews_by_pr = {}
    for review in _list(summary.get("reviews")):
        number = _pr_number(review)
        if number is not None:
            reviews_by_pr.setdefault(number, []).append(review)
    for number, reviews in reviews_by_pr.items():
        write(
            f"reviews/pr-{number:d}.html",
            _reviews_html(
                {**summary, "reviews": reviews},
                repository_url,
                report_base_url,
                number=number,
            ),
        )
    for path in (output_dir / "reviews").glob("pr-*.html"):
        match = re.fullmatch(r"pr-([1-9][0-9]*)\.html", path.name)
        if match and int(match[1]) not in reviews_by_pr:
            path.unlink(missing_ok=True)
    write("limits/index.html", _limits_html(summary, repository_url, archive_base_url))
    write("usage/index.html", _usage_html(summary))
    write("tokens/index.html", _tokens_html(summary, repository_url, report_base_url))
    write("health/index.html", _health_html(summary, archive_base_url))
    stage_names = set()
    for stage in _list(summary.get("stages")):
        if isinstance(stage, dict):
            name = _stage_filename(stage)
            stage_names.add(name)
            write(
                "agents/" + name,
                _stage_html(summary, stage, repository_url, archive_base_url),
            )
    # Only remove files matching the generated stage-page naming convention.
    for path in (output_dir / "agents").glob("agent-*.html"):
        if (
            re.fullmatch(r"agent-[0-9a-f]{20}\.html", path.name)
            and path.name not in stage_names
        ):
            path.unlink()
    if summary.get("repository_id") is None:
        names = {
            key: value.get("repository", key)
            for key, value in (summary.get("repositories") or {}).items()
        }
        for key, value in (summary.get("repositories") or {}).items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]*", key):
                raise ValueError("invalid repository key in statistics")
            save_stats(
                output_dir / "repos" / key,
                {
                    **value,
                    "repository_names": names,
                    "token_months": dict.fromkeys(summary.get("token_months") or {}),
                    "token_start": summary.get("token_start"),
                    "token_changes": summary.get("token_changes"),
                },
                repository_url,
                report_base_url,
                archive_base_url=archive_base_url,
            )
    # A timestamp-only refresh must not rewrite every historical HTML page.
    # Publish freshness last, after all pages have been successfully saved.
    write("freshness.json", json.dumps({"generated_at": _generated_at(summary)}) + "\n")
