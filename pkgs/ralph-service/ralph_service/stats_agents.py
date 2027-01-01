"""Agent, stage, challenge, limits and health diagnostics page rendering."""

import hashlib
import json
from datetime import UTC, datetime

from ralph import stages as ralph_stages

from . import report
from .stats_html import (
    _candidate_denominator,
    _cells,
    _compact,
    _coverage_table,
    _data_table,
    _diagnostic_row,
    _escape,
    _field,
    _fmt_decimal,
    _fmt_int,
    _fmt_percent,
    _fmt_tokens,
    _interactive_table,
    _internal_link,
    _key_value_table,
    _kpi,
    _link,
    _list,
    _mapping,
    _page,
    _pr_link,
    _report_name_link,
    _review_sort_key,
    _safe_report_name,
    _section_note,
    _table_filter,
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
