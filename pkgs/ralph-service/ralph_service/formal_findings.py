"""Presentation of findings from the saved formal verification section."""

import re


_HEADER = re.compile(
    r"^(\*\*.+\*\*) \((`[^`]+`), `(MODEL-FOUND|CODE-READING|UNKNOWN)`(, `[^`]*`)?\)$"
)


def origin_label(provenance):
    return {
        "MODEL-FOUND": "TLA+ model checking",
        "CODE-READING": "Source inspection",
    }.get(provenance, "Origin unavailable")


def annotate(section, record):
    """Expand machine labels only in generated finding headers."""
    lines = section.split("\n")
    for index, line in enumerate(lines):
        if match := _HEADER.fullmatch(line):
            title, disposition, origin, candidate = match.groups()
            lines[index] = (
                f"{title} · **{origin_label(origin)}** ({disposition}{candidate or ''})"
            )
    return "\n".join(lines)
