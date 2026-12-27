"""Presentation of findings from the saved formal verification section."""

import re
from urllib.parse import quote

_HEADER = re.compile(
    r"^(\*\*.+\*\*) \((`[^`]+`), `(MODEL-FOUND|CODE-READING|UNKNOWN)`(, `[^`]*`)?\)$"
)
_LOCATION = re.compile(r"^(Location|PR head|Merge): \[?`([^`]+):([1-9][0-9]{0,8})`")


def origin_label(provenance):
    return {
        "MODEL-FOUND": "TLA+ model checking",
        "CODE-READING": "Source inspection",
    }.get(provenance, "Origin unavailable")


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
        if revision == "PR head":
            other = (finding.get("merge_location") or {}).get("head_line")
        if not isinstance(other, int) or other < 1:
            continue
        distance = abs(int(line) - other)
        if distance <= 10 and (nearest_distance is None or distance < nearest_distance):
            closest = finding
            nearest_distance = distance
    if closest is None:
        return ""
    anchor = quote(closest["id"], safe="")
    return f" · [Nearby {closest['severity']} finding](#finding-{anchor})"


def annotate(section, record):
    """Expand machine labels only in generated finding headers."""
    coverage = record.get("coverage") or {}
    published = (
        record.get("findings_export_status") == "supported"
        and not record.get("merge_conflict")
        and record.get("status") != "failed"
        and (coverage.get("verification") or {}).get("status") != "failed"
    )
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
