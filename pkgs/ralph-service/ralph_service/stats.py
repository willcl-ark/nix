"""Public aggregate statistics for durable review jobs."""

import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import health, stats_cache, tokens
from .report import _source_repository_url
from .stats_diagnostics import (
    ADVERSARIAL_PROVIDERS,
    COVERAGE_STATUSES,
    SNAPSHOT_MODEL,
    _add_adversarial_comparison,
    _add_stage_ledger,
    _add_stage_results,
    _adversarial_provider,
    _collect_limit_runs,
    _configured_stage_models,
    _coverage_status,
    _coverage_summary,
    _limit_summary,
    _new_adversarial_comparison,
    _new_coverage_counts,
    _new_stage,
    _refusals,
    _routing_summary,
    _stage_findings,
    _stage_key,
    _stage_leaderboard,
    _stage_ledger_model,
    _stage_records,
    _stage_runs,
    _strings,
    _verifier_completed,
)
from .stats_followup import (
    ADDRESSED_STATUSES,
    _addressed_records,
    _addressed_summary,
    _assessment_order,
    _assessment_record,
    _followup_rows,
)
from .stats_review import (
    _add_archaeology_counts,
    _add_finding_counts,
    _archaeology_research_completed,
    _concept_summary,
    _configured_models,
    _engine_versions,
    _formal_runs,
    _has_attribution,
    _job_summaries,
    _legacy_review_id,
    _published_finding_ids,
    _published_findings,
    _refresh_report_links,
    _report_name,
    _review_id,
    _review_result,
    _review_summary,
    _saved_review_metrics,
    _skipped_result,
)
from .stats_trends import (
    SHA,
    _activity_periods,
    _activity_totals,
    _addressed_day_counts,
    _commit_days,
    _committer_timestamp,
    _day_range,
    _distribution,
    _median,
    _review_day,
    _time_series_summary,
    _usage_trends,
)
from .stats_usage import (
    REVIEW_ID_PREFIX,
    TOKEN_FIELDS,
    _add_request,
    _connect_readonly,
    _final_request_totals,
    _is_nonnegative_int,
    _ledger_record,
    _ledger_rows,
    _ledger_usage,
    _new_provider_totals,
    _new_request_totals,
    _nonnegative_int,
    _normalize_model,
    _observed_review_totals,
    _optional_string,
    _parse_json,
    _parse_review_id,
    _positive_int,
    _provider_ledger_rows,
    _request_totals,
    _review_repository,
    _usage_metrics,
    _usage_summary,
    _utc_day,
)


PUBLIC_LIMITATION_NOTES = [
    "This month uses request month.",
    "Model seconds are summed model turn elapsed_seconds, not wall time.",
    "Bot verification is not human validation.",
    "Shared attribution is noncausal.",
    "Token totals include reported usage only; missing token fields are marked partial.",
    "Subscription quota includes other clients sharing the same account.",
]


def collect_stats(
    state_dir: Path, report_dir: Path, *, cache=None, repositories=None
) -> dict:
    """Return public JSON-compatible aggregate review statistics."""
    if cache is None:
        with (
            tempfile.TemporaryDirectory() as directory,
            stats_cache.Cache(directory) as cache,
        ):
            return collect_stats(
                state_dir, report_dir, cache=cache, repositories=repositories
            )
    state_dir = Path(state_dir)
    report_dir = Path(report_dir)
    repositories = repositories or {}
    sources = _read_sources(state_dir, report_dir, cache)
    summary = _summarize(state_dir, report_dir, sources, repositories)
    summary["token_months"] = tokens.months(sources["jobs"], sources["requests"])
    summary["token_changes"] = tokens.changes(sources["jobs"], sources["requests"])
    summary["token_start"] = min(
        (row["day"] for row in sources["requests"] if row["day"]), default=None
    )
    ids = sorted(set(repositories) | set(sources["job_repositories"].values()))
    summary["repositories"] = {
        repo: _summarize(
            state_dir,
            report_dir,
            _repository_sources(sources, repo),
            repositories,
            repository_id=repo,
        )
        for repo in ids
    }
    return summary


def _read_sources(state_dir, report_dir, cache):
    jobs, jobs_missing = _job_summaries(state_dir / "jobs.sqlite3", cache)
    formal_runs = _formal_runs(
        state_dir / "formal" / "queue.sqlite3", report_dir / "formal"
    )
    followup_dir = state_dir / "followup"
    followups, followups_missing, malformed_followups = _followup_rows(
        followup_dir / "assessments.sqlite3", cache
    )
    requests, ledger_missing = _ledger_usage(
        "openai", state_dir / "usage.sqlite3", cache
    )
    formal_requests, _ = _ledger_usage(
        "openai", state_dir / "formal" / "usage.sqlite3", cache
    )
    post_mortem_requests, _ = _ledger_usage(
        "post-mortem", state_dir / "post-mortem" / "usage.sqlite3", cache
    )
    requests = [*requests, *formal_requests, *post_mortem_requests]
    followup_requests, followup_ledger_missing = _ledger_usage(
        "followup", followup_dir / "usage.sqlite3", cache
    )
    job_repositories = {item["row"]["id"]: item["row"]["repo_id"] for item in jobs}
    for request in requests + followup_requests:
        request["repository_id"] = job_repositories.get(
            request["job_id"], request["repository_id"]
        )
    for contribution in jobs:
        _refresh_report_links(contribution, report_dir)
    return {
        "jobs": jobs,
        "formal_runs": formal_runs,
        "followups": followups,
        "requests": requests,
        "followup_requests": followup_requests,
        "job_repositories": job_repositories,
        "malformed_followups": malformed_followups,
        "missing": {
            "jobs_db": jobs_missing,
            "followup_assessments": followups_missing,
            "followup_ledger": followup_ledger_missing,
            "review_ledger": ledger_missing,
            "report_dir": not report_dir.exists(),
        },
    }


def _repository_sources(sources, repository_id):
    job_repositories = sources["job_repositories"]
    return {
        **sources,
        "jobs": [
            item for item in sources["jobs"] if item["row"]["repo_id"] == repository_id
        ],
        "formal_runs": [
            item
            for item in sources.get("formal_runs", [])
            if item["repository_id"] == repository_id
        ],
        "followups": [
            item
            for item in sources["followups"]
            if job_repositories.get(item.get("job_id")) == repository_id
        ],
        **{
            name: [
                item for item in sources[name] if item["repository_id"] == repository_id
            ]
            for name in ("requests", "followup_requests")
        },
    }


def _summarize(state_dir, report_dir, sources, repositories, *, repository_id=None):
    now = datetime.now(timezone.utc)
    current_month = now.strftime("%Y-%m")
    jobs = sources["jobs"]
    followups = sources["followups"]
    requests = sources["requests"]
    followup_requests = sources["followup_requests"]
    job_repositories = sources["job_repositories"]
    usage = _usage_summary(requests, current_month)

    inventory = {
        "jobs_total": len(jobs),
        "jobs_by_status": dict(
            sorted(Counter(item["row"]["status"] for item in jobs).items())
        ),
        "saved_results": 0,
        "analyzed_reviews": 0,
        "unique_prs": len(
            {(item["row"]["repo_id"], item["row"]["number"]) for item in jobs}
        ),
        "skipped_results": 0,
        "malformed_results": 0,
        "malformed_followups": sources["malformed_followups"],
        "recorded_failed_attempts": sum(
            max(0, int(item["row"]["attempts"] or 0)) for item in jobs
        ),
        "missing_sources": sources["missing"],
    }
    overview = {
        "saved_reviews": 0,
        "cyber_refusal_reviews": 0,
        "published_reviews": 0,
        "review_status": {},
        "saved_findings": 0,
        "published_findings": 0,
        "findings_unavailable_reviews": 0,
        "current_diagnostics_reviews": 0,
        "diagnostics_unavailable_reviews": 0,
        "coverage": _new_coverage_counts(),
        "context_coverage": _new_coverage_counts(),
        "verification_status": _new_coverage_counts(),
        "attribution_coverage": {"complete": 0, "missing": 0},
        "archaeology": {
            "research_completed": 0,
            "saved_concerns": 0,
            "published_concerns": 0,
            "assessment_status_counts": {},
        },
        "finding_kinds": {},
        "finding_severities": {},
    }
    stages = defaultdict(_new_stage)
    limit_runs = []
    health_runs = []
    routing_tiers = Counter()
    review_records = []
    review_time_records = []
    completed_reviews = {}
    completed_reviews_by_job = {}
    tool_values = []
    second_values = []
    concept_citation_values = []
    concept_alternative_values = []
    paired = _new_adversarial_comparison()
    requests_by_review = defaultdict(list)
    configured_stage_models = {}
    for request in requests:
        if request.get("review_id"):
            requests_by_review[request["review_id"]].append(request)

    for contribution in jobs:
        row = contribution["row"]
        _merge_totals(inventory, contribution["inventory"])
        _merge_totals(overview, contribution["overview"])
        for stage in contribution["stages"]:
            _merge_totals(
                stages[_stage_key(stage["stage"], stage["configured_model"])], stage
            )
        limit_runs.extend(contribution["limits"])
        health_runs.extend(contribution["health"])
        routing_tiers.update(contribution["routing"])
        for record in contribution["reviews"]:
            ledger = _observed_review_totals(
                _request_totals(
                    requests_by_review.get(_review_id(row), [])
                    + requests_by_review.get(_legacy_review_id(row), [])
                ),
                bool(
                    requests_by_review.get(_review_id(row))
                    or requests_by_review.get(_legacy_review_id(row))
                ),
            )
            record["ledger"] = ledger
            record["tokens"] = ledger["tokens"]
            if record.get("report_name") is None:
                record.pop("report_name", None)
            review_records.append(record)
        review_time_records.extend(contribution["review_times"])
        for record in contribution["completed"]:
            completed_reviews[
                (record["number"], record["job_id"], record["generation"])
            ] = record
            completed_reviews_by_job[record["job_id"]] = record
        tool_values.extend(contribution["tools"])
        second_values.extend(contribution["seconds"])
        concept_citation_values.extend(contribution["citations"])
        concept_alternative_values.extend(contribution["alternatives"])
        _merge_totals(paired, contribution["paired"])
        configured_stage_models.update(
            {(review, stage): model for review, stage, model in contribution["models"]}
        )

    addressed_records = []
    for followup in followups:
        addressed_records.extend(_addressed_records(followup, completed_reviews_by_job))

    for request in requests:
        _add_stage_ledger(stages, request, configured_stage_models)

    addressed_summary = _addressed_summary(
        addressed_records,
        completed_reviews,
        followup_requests,
        followups,
        completed_reviews_by_job,
    )
    time_series, time_series_undated = _time_series_summary(
        state_dir, review_time_records, addressed_summary["findings"]
    )

    summary = {
        "repository_id": repository_id,
        "repository": (repositories.get(repository_id) or {}).get(
            "repository", repository_id
        ),
        "generated_at": _iso_z(now),
        "limitations": {
            "missing_timestamps": True,
            "notes": list(PUBLIC_LIMITATION_NOTES),
        },
        "inventory": inventory,
        "overview": overview,
        "usage": usage,
        "usage_trends": _usage_trends(requests + followup_requests, now),
        "stage_model_leaderboard": _stage_leaderboard(stages),
        "stages": _stage_records(stages),
        "limits": _limit_summary(limit_runs),
        "health": health.summarize(health_runs, requests, now.timestamp()),
        "routing_tiers": dict(sorted(routing_tiers.items())),
        "distributions": {
            "saved_review_tools": _distribution(tool_values),
            "saved_review_model_seconds": _distribution(second_values),
            "saved_review_conceptual_concern_citations": _distribution(
                concept_citation_values
            ),
            "saved_review_conceptual_concern_alternatives": _distribution(
                concept_alternative_values
            ),
        },
        "adversarial_comparison": paired,
        "time_series": time_series,
        "time_series_undated": time_series_undated,
        "time_series_notes": [
            "Review days use the UTC review completion time, falling back to the job completion time when unavailable.",
            "Addressed days use the UTC new_head commit committer timestamp in the follow-up checkout; assessed_at is not used for trend bucketing.",
        ],
        "addressed_findings": addressed_summary,
        "recent_reviews": sorted(
            review_records, key=lambda item: item["job_id"], reverse=True
        )[:50],
        "reviews": sorted(
            review_records, key=lambda item: item["job_id"], reverse=True
        ),
        "formal_runs": sources.get("formal_runs", []),
    }

    def identify(value):
        if isinstance(value, dict):
            job_id = value.get("job_id", value.get("source_job_id"))
            if job_id is not None:
                repo = job_repositories.get(job_id)
                if repo is not None:
                    metadata = repositories.get(repo) or {}
                    value.update(
                        repository_id=repo,
                        repository=metadata.get("repository", repo),
                        repository_url=_source_repository_url(metadata),
                    )
            for child in value.values():
                identify(child)
        elif isinstance(value, list):
            for child in value:
                identify(child)

    identify(summary)
    return summary


def _merge_totals(target, source):
    """Reduce per-review counters and ordered public record lists."""
    for key, value in source.items():
        if isinstance(value, dict):
            if target.get(key) is None:
                target[key] = {}
            _merge_totals(target[key], value)
        elif isinstance(value, list):
            target.setdefault(key, []).extend(value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            target[key] = target.get(key, 0) + value
        elif value is not None:
            target[key] = value


def _iso_z(value):
    return value.replace(microsecond=0).isoformat().replace("+00:00", "Z")
