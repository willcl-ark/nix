"""Plain-text review notifications for the Telegram Bot API."""

import json
import urllib.error
import urllib.request
from collections import Counter
from http.client import HTTPException
from urllib.parse import quote

from ralph.final_comment import report_findings
from ralph import coverage, trace

from .config import pull_request_url
from .report import _provisional_findings, refusal_notice

MESSAGE_LIMIT = 4096


def message_length(text):
    return len(text.encode("utf-16-le")) // 2


def truncate_message(text, limit=MESSAGE_LIMIT):
    if message_length(text) <= limit:
        return text
    return (
        text.encode("utf-16-le")[: max(0, limit - 1) * 2].decode(
            "utf-16-le", errors="ignore"
        )
        + "…"
    )


def _agy_failure_notice(debug):
    stages = debug.get("stages") or {}
    lines = []
    for name, stage in stages.items():
        if (
            isinstance(stage, dict)
            and stage.get("status") == "failed"
            and (stage.get("backend") == "agy" or stage.get("error_type") == "AgyError")
        ):
            detail = stage.get("error_detail") or stage.get("error_type") or "failed"
            lines.append(f"{name}: {detail}")
    return "\n".join(lines)


def review_message(repository_url, number, result, *, repository_id):
    run = result["run"]
    findings_export = trace.findings_export(result)
    findings = findings_export or []
    memory = trace.unresolved_memory(result)
    collapsed = {
        finding_id
        for item in memory
        if item.get("collapsed")
        for finding_id in item.get("current_finding_ids", [])
    }
    outcome = (
        "failed"
        if run.get("status") == "failed"
        else "skipped"
        if run.get("skipped")
        else None
    )
    if outcome:
        marker = f"⚠️ Review {outcome}\n"
    elif any(
        finding.get("severity") == "major" and finding.get("id") not in collapsed
        for finding in findings
    ):
        marker = "🚨 Major finding\n"
    elif any(item.get("severity") == "major" for item in memory):
        marker = "Previously reported major concern\n"
    else:
        marker = ""
    title = " ".join(run.get("pr_title", f"Pull request #{number}").split())
    heading = f"{marker}{repository_id}#{number}: {title}"
    links = f"\n{pull_request_url(repository_url, number)}"
    if run.get("report_url"):
        links += f"\nReview report: {run['report_url']}"
    counts = Counter(
        finding.get("severity")
        for finding in report_findings(
            findings,
            trace.review_memory_export(result),
            head_sha=result.get("head_sha"),
        )
    )
    labels = [("major", "Major"), ("minor", "Minor"), ("suggestion", "Suggestions")]
    if counts["critical"]:
        labels.insert(0, ("critical", "Critical"))
    summary = " · ".join(f"{label}: {counts[severity]}" for severity, label in labels)
    if findings_export is None or outcome:
        summary = "unavailable"
    debug = trace.current_diagnostics(result)
    parts = []
    if lost := coverage.lost_stages(debug.get("coverage") or {}):
        parts.append(f"Stages lost: {', '.join(lost)}")
    if agy_notice := _agy_failure_notice(debug):
        parts.append(agy_notice)
    if ref_notice := refusal_notice(debug):
        parts.append(ref_notice)
    notice = "\n" + truncate_message("\n".join(parts), 1200) if parts else ""
    provisional = _provisional_findings(debug)
    provisional_note = (
        f"\nProvisional findings on report: {len(provisional)}. Final assessment unavailable."
        if outcome == "failed" and provisional
        else ""
    )
    footer = f"{notice}\nCurrent findings: {summary}{provisional_note}{links}"
    # Keep the counts and both links even if a PR has an unusually long title.
    return truncate_message(heading, MESSAGE_LIMIT - message_length(footer)) + footer


class TelegramError(Exception):
    def __init__(self, retry_after=60):
        super().__init__("Telegram message delivery failed")
        self.retry_after = retry_after


def api_request(token, method, data, *, timeout=30):
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{quote(token, safe=':')}/{method}",
        data=json.dumps(data).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read(65536))
        except (ValueError, OSError, HTTPException):
            payload = {}
        finally:
            exc.close()
        parameters = payload.get("parameters") if isinstance(payload, dict) else None
        raise TelegramError(
            parameters.get("retry_after", 60) if isinstance(parameters, dict) else 60
        ) from None
    except (OSError, ValueError, HTTPException):
        # urllib errors can include the token-bearing request URL.
        raise TelegramError() from None
    if (
        not isinstance(payload, dict)
        or payload.get("ok") is not True
        or "result" not in payload
    ):
        parameters = payload.get("parameters") if isinstance(payload, dict) else None
        retry_after = (
            parameters.get("retry_after", 60) if isinstance(parameters, dict) else 60
        )
        raise TelegramError(retry_after) from None
    return payload["result"]


def send_message(token, chat_id, text):
    return api_request(
        token,
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        },
    )
