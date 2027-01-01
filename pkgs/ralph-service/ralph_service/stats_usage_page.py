"""Usage, quota, subscription and token trends page rendering."""

import json
from datetime import UTC, datetime, timedelta

from . import config
from .stats_html import (
    _cache_rate,
    _compact,
    _data_table,
    _escape,
    _field,
    _fmt_decimal,
    _fmt_int,
    _fmt_tokens,
    _key_value_table,
    _kpi,
    _list,
    _mapping,
    _number,
    _page,
    _record_rows,
    _section_note,
    _valid_http_base,
)
from .stats_outcomes import _assessment_usage, _charts_section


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


def _failed_requests(record):
    statuses = _mapping(record.get("status_counts"))
    return sum(statuses.get(status, 0) for status in ("failed", "uncertain"))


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
