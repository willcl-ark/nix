"""Shared HTML layout, chrome, formatting, escaping and table/card helpers."""

import html
import re
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

from . import config, report


MISSING = object()
NUMBER = r"\$?\d[\d,]*(?:\.\d+)?%?"
NUMERIC_CELL = re.compile(rf"{NUMBER}(?: ?/ ?{NUMBER})?(?: \(partial\))?")
PLACEHOLDER_CELLS = {"N/A", "Unknown"}
LIST_PAGE_SIZE = 50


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


def _compact(value):
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        # Round first, so 999,999 becomes 1M and not 1000K.
        if float(f"{value:.3g}") >= size:
            return f"{value / size:.3g}{suffix}"
    return f"{value:,}"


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


def _table_filter(key, values):
    options = "".join(
        f"<option>{_escape(value)}</option>" for value in sorted(set(values))
    )
    return (
        f'<label>{key.title()} <select data-{key}-filter><option value="">All</option>'
        + options
        + "</select></label>"
    )


def _diagnostic_row(headers, values):
    cells = iter(headers)
    return re.sub(
        r"<td\b",
        lambda _: f'<td data-label="{_escape(next(cells))}"',
        _cells(values),
    )


def _review_sort_key(review):
    number = _number(_field(review, "job_id"))
    return number if number is not None else -1


def _sorted_reviews(summary):
    reviews = [
        review for review in _list(summary.get("reviews")) if isinstance(review, dict)
    ]
    return sorted(reviews, key=_review_sort_key, reverse=True)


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
