"""Presentation of findings from the saved formal verification section."""

import html
import json
import re
from urllib.parse import quote

_HEADER = re.compile(
    r"^(\*\*.+\*\*) \((`[^`]+`), `(MODEL-FOUND|CODE-READING|UNKNOWN)`(, `[^`]*`)?\)$"
)
_LOCATION = re.compile(r"^(Location|PR head|Merge): \[?`([^`]+):([1-9][0-9]{0,8})`")


def verdict_label(verdict):
    return {"CLEAN": "No surviving findings", "BUGS FOUND": "Bugs found"}.get(
        verdict, "Verdict unavailable"
    )


def check_label(directory, relpath):
    """The queue verdict describes findings, not model check completeness."""
    if directory and relpath and re.fullmatch(r"[A-Za-z0-9_-]+/report[.]html", relpath):
        try:
            trace = json.loads(
                (directory / relpath).with_name("trace.json").read_text()
            )
            complete = trace["verification"]["complete"]
            if type(complete) is bool:
                return (
                    "Required checks passed" if complete else "Verification incomplete"
                )
        except (OSError, ValueError, TypeError, KeyError):
            pass
    return "Check coverage unavailable"


def origin_label(provenance):
    return {
        "MODEL-FOUND": "Model checking",
        "CODE-READING": "Source inspection",
    }.get(provenance, "Origin unavailable")


def _published(record):
    coverage = record.get("coverage") or {}
    return (
        record.get("findings_export_status") == "supported"
        and not record.get("merge_conflict")
        and record.get("status") != "failed"
        and (coverage.get("verification") or {}).get("status") != "failed"
    )


def _nearest(record, path, line, *, mapped_head):
    """Match the closest published issue on the same revision, without inferring cause."""
    if not path or type(line) is not int or line < 1:
        return None
    closest = None
    nearest_distance = None
    for finding in record.get("findings") or []:
        if (
            not finding.get("id")
            or finding.get("severity") not in {"critical", "major", "minor"}
            or finding.get("side", "head") != "head"
            or finding.get("path") != path
        ):
            continue
        other = finding.get("line")
        if mapped_head:
            other = (finding.get("merge_location") or {}).get("head_line")
        if type(other) is not int or other < 1:
            continue
        distance = abs(line - other)
        if distance <= 10 and (nearest_distance is None or distance < nearest_distance):
            closest = finding
            nearest_distance = distance
    return closest


def nearby_links(record, findings, report_url):
    """Link review findings to the formal cards using the displayed coordinates."""
    from .report import _safe_http_url

    if not _published(record) or not _safe_http_url(report_url):
        return {}
    links = {}
    for item in findings:
        candidate = item.get("candidate_id")
        if not candidate:
            continue
        path = (item.get("path") or "").removeprefix("./")
        mapped_head = bool(record.get("merge_sha") and item.get("head_line"))
        line = item.get("head_line") if mapped_head else item.get("line")
        closest = _nearest(record, path, line, mapped_head=mapped_head)
        if closest:
            url = f"{report_url}#finding-{quote(candidate, safe='')}"
            origin = origin_label(item.get("provenance"))
            links.setdefault(closest["id"], []).append(
                f'<p><a href="{html.escape(url)}">Nearby formal finding</a>'
                f" · {origin} · <code>{html.escape(path)}:{line}</code></p>"
            )
    return {key: "".join(items) for key, items in links.items()}


def _nearby_link(location, record):
    """Link the closest published issue within ten lines, without inferring cause."""
    match = _LOCATION.match(location)
    if not match:
        return ""
    revision, path, line = match.groups()
    # Older reports use PR head coordinates for both sets of findings.
    revisions = {"PR head", "Merge"} if record.get("merge_sha") else {"Location"}
    if revision not in revisions:
        return ""
    closest = _nearest(record, path, int(line), mapped_head=revision == "PR head")
    if closest is None:
        return ""
    anchor = quote(closest["id"], safe="")
    return f" · [Nearby {closest['severity']} finding](#finding-{anchor})"


def annotate(section, record):
    """Expand machine labels only in generated finding headers."""
    published = _published(record)
    lines = section.split("\n")
    for index, line in enumerate(lines):
        if match := _HEADER.fullmatch(line):
            title, disposition, origin, candidate = match.groups()
            lines[index] = (
                f"{title} · **{origin_label(origin)}** ({disposition}{candidate or ''})"
            )
            if published and index + 2 < len(lines) and not lines[index + 1]:
                lines[index + 2] += _nearby_link(lines[index + 2], record)
    return "\n".join(lines)
