"""Follow-up assessment loading and addressed-finding outcome metrics."""

from collections import Counter

from .stats_usage import _optional_string, _parse_json, _positive_int, _request_totals


ADDRESSED_STATUSES = ("addressed", "partially_addressed", "still_present", "unclear")


def _followup_rows(path, cache):
    if not path.exists():
        return [], True, 0
    records = cache.rows(path, "assessments", "job_id", _assessment_record)
    return (
        [row for row in records if isinstance(row, dict)],
        False,
        sum(row is False for row in records),
    )


def _assessment_record(row):
    if row["result"] is None:
        return None
    job_id = _positive_int(row["job_id"])
    result = _parse_json(row["result"])
    if job_id is None or result is None:
        return False
    return {"job_id": job_id, "result": result}


def _addressed_records(followup, completed_reviews_by_job):
    assessment = completed_reviews_by_job.get(followup["job_id"])
    if assessment is None:
        return []
    addressed = followup["result"]
    if not isinstance(addressed, dict):
        return []
    assessed_at = addressed.get("assessed_at")
    if not isinstance(assessed_at, str) or not assessed_at:
        assessed_at = None
    model = addressed.get("model")
    if not isinstance(model, str) or not model:
        model = None
    findings = addressed.get("findings")
    if not isinstance(findings, list):
        return []
    records = []
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        source_job_id = _positive_int(finding.get("source_job_id"))
        source_generation = _positive_int(finding.get("source_generation"))
        finding_id = finding.get("finding_id")
        if source_job_id is None or source_generation is None:
            continue
        if not isinstance(finding_id, str) or not finding_id:
            continue
        status = finding.get("status")
        if status not in ADDRESSED_STATUSES:
            status = "unclear"
        records.append(
            {
                "repository_id": assessment.get("repository_id", "core"),
                "number": assessment["number"],
                "assessment_job_id": assessment["job_id"],
                "assessment_generation": assessment["generation"],
                "source_job_id": source_job_id,
                "source_generation": source_generation,
                "finding_id": finding_id,
                "title": _optional_string(finding.get("title")),
                "path": _optional_string(finding.get("path")),
                "old_head": _optional_string(finding.get("old_head")),
                "new_head": _optional_string(finding.get("new_head"))
                or assessment["head"],
                "assessment_head": assessment["head"],
                "status": status,
                "reason": _optional_string(finding.get("reason")),
                "evidence": _optional_string(finding.get("evidence")),
                "source_evidence": finding.get("source_evidence", []),
                "assessed_at": assessed_at,
                "model": model,
            }
        )
    return records


def _addressed_summary(
    records, completed_reviews, followup_requests, followups, completed_reviews_by_job
):
    latest = {}
    for record in records:
        source_key = (
            record["number"],
            record["source_job_id"],
            record["source_generation"],
        )
        source = completed_reviews.get(source_key)
        if source is None:
            continue
        if source["generation"] >= record["assessment_generation"]:
            continue
        if record["old_head"] != source["head"]:
            continue
        if record["new_head"] != record["assessment_head"]:
            continue
        if record["finding_id"] not in source["finding_ids"]:
            continue
        enriched = {
            key: value for key, value in record.items() if key != "assessment_head"
        }
        enriched["source_report_name"] = source.get("report_name")
        key = (*source_key, record["finding_id"])
        previous = latest.get(key)
        if previous is None or _assessment_order(enriched) > _assessment_order(
            previous
        ):
            latest[key] = enriched
    findings = sorted(
        latest.values(),
        key=lambda item: (
            item["source_job_id"],
            item["source_generation"],
            item["finding_id"],
            item["assessment_job_id"],
            item["assessment_generation"],
        ),
        reverse=True,
    )
    status_counts = Counter(item["status"] for item in findings)
    source_keys = {
        (item["number"], item["source_job_id"], item["source_generation"])
        for item in findings
    }
    source_finding_count = sum(
        completed_reviews[key]["published_findings"] for key in source_keys
    )
    unsupported_exports = sum(
        1
        for followup in followups
        if (
            followup["result"].get("reason") == "findings_export_unsupported"
            and followup["job_id"] in completed_reviews_by_job
        )
    )
    return {
        "note": (
            "Best-effort automated assessment of whether later PR updates addressed "
            "findings from previous reviews. This is not a causal claim or human validation."
        ),
        "evaluated_findings": len(findings),
        "source_published_findings": source_finding_count,
        "assessed_source_reviews": len(source_keys),
        "assessment_jobs": len(
            {
                (
                    item["number"],
                    item["assessment_job_id"],
                    item["assessment_generation"],
                )
                for item in findings
            }
        ),
        "unsupported_exports": unsupported_exports,
        "usage": _request_totals(followup_requests),
        "status_counts": {
            status: status_counts.get(status, 0) for status in ADDRESSED_STATUSES
        },
        "findings": findings,
    }


def _assessment_order(record):
    return record["assessment_generation"], record["assessment_job_id"]
