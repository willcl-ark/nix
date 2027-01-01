"""Static public production statistics dashboard."""

import json
import re
from pathlib import Path

from ralph import stages as ralph_stages

from . import config, formal_findings, report, theme
from .stats_agents import (
    _agents_html,
    _challenge_details,
    _challenger_section,
    _health_html,
    _leaderboard_section,
    _limit_order,
    _limits_html,
    _paired_section,
    _stage_filename,
    _stage_findings_details,
    _stage_html,
    _stage_label,
)
from .stats_html import (
    LIST_PAGE_SIZE,
    MISSING,
    NUMBER,
    NUMERIC_CELL,
    PLACEHOLDER_CELLS,
    _cache_rate,
    _candidate_denominator,
    _cells,
    _compact,
    _compare_link,
    _coverage_table,
    _data_table,
    _diagnostic_row,
    _escape,
    _field,
    _fmt_decimal,
    _fmt_int,
    _fmt_percent,
    _fmt_tokens,
    _generated_at,
    _header,
    _interactive_table,
    _internal_link,
    _key_value_table,
    _kpi,
    _link,
    _list,
    _mapping,
    _number,
    _page,
    _pr_link,
    _pr_number,
    _record_rows,
    _report_link,
    _report_name_link,
    _report_url,
    _review_sort_key,
    _safe_report_name,
    _section_note,
    _sorted_reviews,
    _source_status,
    _table_filter,
    _top_kpis,
    _valid_http_base,
    _valid_sha,
    _wrap_tables,
)
from .stats_outcomes import (
    _OUTCOME_SVGS,
    _addressed_findings,
    _addressed_html,
    _addressed_section,
    _addressed_table,
    _assessment_chunks,
    _assessment_usage,
    _charts_section,
    _concept_section,
    _cumulative_series,
    _formal_base_url,
    _formal_runs_section,
    _outcome_tag,
    _reviews_html,
    _reviews_table,
    _started,
    _time_series,
    _time_series_notes,
    _valid_period,
    _weekly_series,
)
from .stats_usage_page import (
    _analysis,
    _distribution_section,
    _failed_requests,
    _freshness,
    _model_section,
    _provider_table,
    _quota_timeline,
    _routing_section,
    _subscription_datetime,
    _subscription_time,
    _subscriptions_section,
    _token_cell,
    _token_efficiency_panel,
    _token_failures_panel,
    _token_findings_panel,
    _token_panel,
    _token_repositories,
    _token_select,
    _token_stage_table,
    _token_table,
    _token_time_panel,
    _token_use_panel,
    _tokens_html,
    _usage_html,
    _usage_section,
    _usage_table,
    _usage_trends_section,
)


_STATS_CSS = (Path(__file__).parent / "stats.css").read_text(encoding="utf-8")
_STATS_JS = (Path(__file__).parent / "stats.js").read_text(encoding="utf-8")


def _stats_style():
    return _STATS_CSS


def _script():
    return (
        theme.SCRIPT
        + "\n"
        + _STATS_JS.replace("__LIST_PAGE_SIZE__", str(LIST_PAGE_SIZE))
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
