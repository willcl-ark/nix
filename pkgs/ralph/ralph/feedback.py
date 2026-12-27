"""PR-local author feedback, with durable findings and code-checked decisions."""

import copy
import json
from collections import Counter

from .protocol import (
    COVERAGE,
    REVIEW_EVIDENCE,
    STRING,
    STRINGS,
    InvalidReview,
    _coverage,
    _object,
    _source_evidence,
    _strings,
    object_schema,
)

POSITIONS = ("none", "rejected", "address_elsewhere", "wontfix")
MAPPING = object_schema(
    {
        "prior_key": STRING,
        "candidate_ids": STRINGS,
        "comment_ids": STRINGS,
        "author_position_quote": STRING,
        "author_position": {"type": "string", "enum": list(POSITIONS)},
        "reason": STRING,
    }
)
FEEDBACK_SCHEMA = object_schema({"mappings": {"type": "array", "items": MAPPING}})
ASSESSMENT = object_schema(
    {
        "prior_key": STRING,
        "status": {
            "type": "string",
            "enum": ["still_present", "fixed", "invalid", "unclear"],
        },
        "duplicate_of": {"type": ["string", "null"]},
        "candidate_ids": STRINGS,
        "unchanged": {"type": "boolean"},
        "unchanged_since_report": {"type": "boolean"},
        "reason": STRING,
        "source_evidence": {"type": "array", "items": REVIEW_EVIDENCE},
    }
)
CLOSED_STATUSES = {"fixed", "invalid"}
RECONCILIATION_SCHEMA = {"type": "array", "items": ASSESSMENT}
RECONCILIATION_RESPONSE_SCHEMA = object_schema(
    {"coverage": COVERAGE, "review_reconciliation": RECONCILIATION_SCHEMA}
)

MAX_PAST_ASSESSMENTS = 5


def reconciliation_response(text):
    result = json.loads(text)
    _object(result, RECONCILIATION_RESPONSE_SCHEMA["properties"])
    _coverage(result["coverage"])
    if not isinstance(result["review_reconciliation"], list):
        raise InvalidReview("Invalid review reconciliation")
    return result


def validate_packet(packet, source, snapshot):
    """Reject feedback belonging to another PR or revision before model calls."""
    if packet is None:
        return
    if not isinstance(packet, dict) or not isinstance(source, dict):
        raise InvalidReview("Invalid PR feedback packet")
    if (
        not isinstance(packet.get("repository"), str)
        or not packet["repository"]
        or packet["repository"] != source.get("repository")
        or type(packet.get("number")) is not int
        or packet["number"] < 1
        or packet["number"] != source.get("number")
    ):
        raise InvalidReview("Feedback must belong to the current PR")
    revisions = packet.get("revisions")
    if (
        not isinstance(revisions, dict)
        or revisions.get("new_head") != snapshot.commit_head_sha
        or (snapshot.pr_head_sha and revisions.get("new_merge") != snapshot.head_sha)
    ):
        raise InvalidReview("Feedback must target the current revision")
    if packet.get("new_head", snapshot.commit_head_sha) != snapshot.commit_head_sha:
        raise InvalidReview("Feedback head disagrees with the current revision")
    for field in ("findings", "comments"):
        if not isinstance(packet.get(field), list):
            raise InvalidReview("Invalid feedback records")
    keys = []
    for entry in packet["findings"]:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("key"), str)
            or not entry["key"]
        ):
            raise InvalidReview("Invalid prior finding identity")
        keys.append(entry["key"])
    if len(keys) != len(set(keys)):
        raise InvalidReview("Duplicate prior finding identity")
    ids = []
    for comment in packet["comments"]:
        if not isinstance(comment, dict) or not isinstance(
            comment.get("id"), (str, int)
        ):
            raise InvalidReview("Invalid author comment identity")
        ids.append(str(comment["id"]))
    if len(ids) != len(set(ids)):
        raise InvalidReview("Duplicate author comment identity")


def mapping_input(packet, candidates):
    """Expose claim text and mapping targets without unrelated identities."""

    def claim(finding):
        return {
            field: finding.get(f"presented_{field}") or finding[field]
            for field in (
                "title",
                "summary",
                "body",
                "path",
                "line",
                "side",
                "commit",
                "parent",
            )
            if field in finding or finding.get(f"presented_{field}")
        }

    return {
        "review_feedback": {
            "findings": [
                {
                    "key": finding["key"],
                    **claim(finding),
                    "last_presented_findings": [
                        claim(presented)
                        for presented in finding.get("last_presented_findings", [])
                    ],
                }
                for finding in packet["findings"]
            ],
            "comments": [
                {"id": str(comment["id"]), "body": comment["body"]}
                for comment in packet["comments"]
            ],
        },
        "candidate_findings": [
            {
                field: candidate[field]
                for field in (
                    "id",
                    "kind",
                    "title",
                    "claim",
                    "consequence",
                    "evidence",
                    "correction",
                    "uncertainty",
                    "path",
                    "line",
                    "side",
                    "commit",
                    "parent",
                )
                if field in candidate
            }
            for candidate in candidates
        ],
    }


def open_findings(packet):
    """Source-checked fixes and disproofs are not reverified on later revisions."""
    return [
        finding
        for finding in packet.get("findings", [])
        if finding.get("status") not in CLOSED_STATUSES
    ]


def reconciliation_input(packet):
    """Bound past assessments, which otherwise grow with every review of a PR."""
    findings = []
    for finding in open_findings(packet):
        if "assessment_history" in finding:
            # A null checked head records a failed reverification; old records lack it.
            checked = [
                {key: value for key, value in past.items() if key != "source_evidence"}
                for past in finding["assessment_history"]
                if past.get("checked_head", "unrecorded")
            ]
            finding = {
                **finding,
                "assessment_history": checked[-MAX_PAST_ASSESSMENTS:],
            }
        findings.append(finding)
    return {**packet, "findings": findings}


def mapping_schema(packet, candidates):
    """Constrain mapping references to the identities supplied in this request."""
    schema = copy.deepcopy(FEEDBACK_SCHEMA)
    mappings = schema["properties"]["mappings"]
    properties = mappings["items"]["properties"]
    prior = [finding["key"] for finding in packet["findings"]]
    if prior:
        properties["prior_key"] = {"type": "string", "enum": prior}
    else:
        mappings["maxItems"] = 0
    for field, values in (
        ("candidate_ids", [candidate["id"] for candidate in candidates]),
        ("comment_ids", [str(comment["id"]) for comment in packet["comments"]]),
    ):
        # Replace the shared STRINGS schema independently for each field.
        properties[field] = {"type": "array", "items": {"type": "string"}}
        if values:
            properties[field]["items"]["enum"] = values
        else:
            properties[field]["maxItems"] = 0
    return schema


def _references(value, allowed, field="feedback"):
    _strings(value)
    for reference, count in Counter(value).items():
        if reference not in allowed:
            raise InvalidReview(f"Unknown {field} reference: {reference}")
        if count > 1:
            raise InvalidReview(f"Duplicate {field} reference: {reference}")


def _author_words(body):
    """Drop quoted lines, which repeat what somebody else wrote."""
    return " ".join(
        line for line in body.splitlines() if not line.lstrip().startswith(">")
    )


def _is_quoted(quote, comments):
    words = " ".join(quote.split())
    return bool(words) and any(
        words in " ".join(_author_words(comment.get("body") or "").split())
        for comment in comments
    )


def parse_feedback(text, packet, candidates):
    """Validate mapping references without granting comments decision authority."""
    try:
        result = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise InvalidReview("Invalid feedback JSON") from exc
    _object(result, FEEDBACK_SCHEMA["properties"])
    if not isinstance(result["mappings"], list):
        raise InvalidReview("Invalid feedback mappings")
    prior = {entry["key"] for entry in packet.get("findings", [])}
    comments = {str(entry["id"]): entry for entry in packet.get("comments", [])}
    current = {entry["id"] for entry in candidates}
    seen = set()
    for mapping in result["mappings"]:
        _object(mapping, MAPPING["properties"])
        key = mapping["prior_key"]
        if not isinstance(key, str) or key not in prior or key in seen:
            raise InvalidReview("Unknown or duplicate prior finding")
        seen.add(key)
        _references(mapping["candidate_ids"], current, "candidate_ids")
        _references(mapping["comment_ids"], comments, "comment_ids")
        if mapping["author_position"] not in POSITIONS:
            raise InvalidReview("Invalid author position")
        if mapping["author_position"] != "none" and not mapping["comment_ids"]:
            raise InvalidReview("Author position requires an explicit comment")
        if not isinstance(mapping["author_position_quote"], str):
            raise InvalidReview("Invalid author position quote")
        if not isinstance(mapping["reason"], str) or not mapping["reason"].strip():
            raise InvalidReview("Feedback mapping requires a reason")
        # One unsupported position must not erase the other mappings.
        if mapping["author_position"] == "none" or not _is_quoted(
            mapping["author_position_quote"],
            [comments[comment_id] for comment_id in mapping["comment_ids"]],
        ):
            mapping.update(author_position="none", author_position_quote="")
    return result


def reconcile(
    packet, assessments, candidates, snapshot, mappings=None, *, validation_errors=None
):
    """Retain every historical finding; incomplete or invalid checks fail open."""
    entries = copy.deepcopy(packet.get("findings", []))
    prior = {entry["key"]: entry for entry in open_findings({"findings": entries})}
    current = {entry["id"] for entry in candidates}
    decisions = {}
    errors = validation_errors if validation_errors is not None else []
    if not isinstance(assessments, list):
        errors.extend(
            {"prior_key": key, "error": "Missing reconciliation"} for key in prior
        )
        assessments = []
    counts = Counter(
        item["prior_key"]
        for item in assessments
        if isinstance(item, dict) and isinstance(item.get("prior_key"), str)
    )
    for assessment in assessments:
        key = assessment.get("prior_key") if isinstance(assessment, dict) else None
        try:
            # Reject every row for an ambiguous key, including when one of the
            # repeated rows is malformed. Independent assessments still count.
            if isinstance(key, str) and counts[key] > 1:
                raise InvalidReview("Duplicate prior assessment")
            _object(assessment, ASSESSMENT["properties"])
            if not isinstance(key, str) or key not in prior:
                raise InvalidReview("Unknown prior assessment")
            _references(assessment["candidate_ids"], current)
            duplicate = assessment["duplicate_of"]
            if duplicate is not None and (
                not isinstance(duplicate, str)
                or duplicate not in prior
                or duplicate == key
            ):
                raise InvalidReview("Invalid duplicate finding reference")
            if assessment["status"] not in ASSESSMENT["properties"]["status"]["enum"]:
                raise InvalidReview("Invalid reconciliation status")
            if (
                type(assessment["unchanged"]) is not bool
                or type(assessment["unchanged_since_report"]) is not bool
            ):
                raise InvalidReview("Invalid unchanged assessment")
            if (
                not isinstance(assessment["reason"], str)
                or not assessment["reason"].strip()
            ):
                raise InvalidReview("Reconciliation requires a reason")
            evidence = assessment["source_evidence"]
            if not isinstance(evidence, list):
                raise InvalidReview("Invalid reconciliation evidence")
            commit_finding = prior[key].get("severity") == "suggestion" and (
                prior[key].get("side") == "commit"
                or any(
                    source.get("side") == "commit"
                    for source in prior[key].get("source_evidence", [])
                )
            )
            if evidence or assessment["status"] != "unclear":
                evidence = _source_evidence(
                    evidence, snapshot, allow_commit=commit_finding
                )
                assessment = {**assessment, "source_evidence": evidence}
            if assessment["status"] != "unclear" and not any(
                item["side"] == "head" or (commit_finding and item["side"] == "commit")
                for item in evidence
            ):
                raise InvalidReview("Reconciliation requires current source evidence")
            decisions[key] = assessment
        except (InvalidReview, KeyError, TypeError) as exc:
            error = {
                "prior_key": key if isinstance(key, str) else None,
                "error": str(exc),
            }
            if error not in errors:
                errors.append(error)
    # Only source-checked, direct links may merge historical reports for display.
    # Validate against the original decisions so a rejected chain cannot become
    # acceptable merely because an earlier link was cleared.
    duplicates = {}
    for key, decision in decisions.items():
        target = decisions.get(decision["duplicate_of"])
        duplicates[key] = (
            decision["duplicate_of"]
            if target is not None
            and target["duplicate_of"] is None
            and decision["status"] != "unclear"
            and decision["status"] == target["status"]
            else None
        )
    try:
        mapping_rows = parse_feedback(
            json.dumps(mappings or {"mappings": []}), packet, candidates
        )["mappings"]
    except (InvalidReview, TypeError):
        mapping_rows = []
    mapping_by_key = {item["prior_key"]: item for item in mapping_rows}
    comments_by_id = {
        str(comment["id"]): comment for comment in packet.get("comments", [])
    }
    for entry in entries:
        if entry["key"] not in prior:
            # Candidate IDs are per review; stale ones would link unrelated findings.
            entry.update(current_candidate_ids=[], current_finding_ids=[])
            continue
        entry.setdefault(
            "original_source_evidence", copy.deepcopy(entry.get("source_evidence", []))
        )
        decision = decisions.get(entry["key"])
        mapping = mapping_by_key.get(entry["key"], {})
        # Positions recorded before quotes were required are not repeated.
        position = next(
            (item for item in (mapping, entry) if "author_position_quote" in item),
            {"author_position": "none", "author_position_quote": ""},
        )
        # Preserve the original finding and previous assessments as audit history.
        history = entry.setdefault("assessment_history", [])
        if entry.get("status"):
            history.append(
                {
                    key: copy.deepcopy(entry[key])
                    for key in (
                        "status",
                        "reason",
                        "source_evidence",
                        "author_position",
                        "author_position_quote",
                        "comment_ids",
                        "collapsed",
                        "unchanged_since_report",
                        "checked_head",
                        "current_candidate_ids",
                        "duplicate_of",
                    )
                    if key in entry
                }
            )
        entry.update(
            status=decision["status"] if decision else "unclear",
            reason=decision["reason"]
            if decision
            else "Previously reported; not reverified against this revision because "
            "no valid verification assessment is available.",
            source_evidence=decision["source_evidence"] if decision else [],
            current_candidate_ids=decision["candidate_ids"] if decision else [],
            current_finding_ids=[],
            checked_head=snapshot.head_sha if decision else None,
            unchanged_since_report=bool(
                decision
                and decision["status"] == "still_present"
                and decision["unchanged_since_report"]
            ),
            duplicate_of=duplicates[entry["key"]]
            if decision
            else entry.get("duplicate_of"),
            author_position=position["author_position"],
            author_position_quote=position["author_position_quote"],
            comment_ids=mapping.get("comment_ids", entry.get("comment_ids", [])),
            collapsed=False,
        )
        if mapping:
            entry["author_comments"] = [
                copy.deepcopy(comments_by_id[comment_id])
                for comment_id in mapping["comment_ids"]
            ]
        else:
            entry.setdefault("author_comments", [])
        entry["feedback_cutoff"] = packet.get("cutoff")
        if decision and mapping:
            entry["collapsed"] = (
                decision["status"] == "still_present"
                and decision["unchanged"]
                and mapping["author_position"] != "none"
                and set(decision["candidate_ids"]) == set(mapping["candidate_ids"])
                and {item["side"] for item in decision["source_evidence"]}
                == {"base", "head"}
            )
    # Partial reassessment may change a former canonical record into a duplicate.
    # Do not keep older links through it, or follow unverified chains.
    roots = {entry["key"]: entry.get("duplicate_of") for entry in entries}
    for entry in entries:
        target = entry["duplicate_of"]
        if target is not None and (
            target not in roots or target == entry["key"] or roots[target] is not None
        ):
            entry["duplicate_of"] = None
    return entries


def publication_candidates(memory, snapshot):
    """Submit reconciled claims to normal verification without inherited severity."""
    groups = {}
    for entry in memory:
        if (
            entry.get("status") != "still_present"
            or entry.get("checked_head") != snapshot.head_sha
        ):
            continue
        groups.setdefault(entry.get("duplicate_of") or entry["key"], []).append(entry)
    candidates = []
    for key, entries in groups.items():
        linked = sorted(
            {
                candidate_id
                for entry in entries
                for candidate_id in entry.get("current_candidate_ids", [])
            }
        )
        if linked:
            for entry in entries:
                entry["current_candidate_ids"] = linked
            continue
        canonical = next((entry for entry in entries if entry["key"] == key), None)
        if canonical is None:
            continue
        evidence = canonical["source_evidence"]
        location = next(item for item in evidence if item["side"] in {"head", "commit"})
        candidate_id = f"reconciliation:{len(candidates) + 1}"
        candidates.append(
            {
                "id": candidate_id,
                "kind": canonical.get("kind", "defect"),
                **{field: location[field] for field in ("path", "line", "side")},
                "commit": location.get("commit"),
                "parent": location.get("parent"),
                "title": "Reassessed historical concern",
                "claim": canonical["reason"],
                "consequence": "Reassess the consequence of the current claim.",
                "evidence": json.dumps(evidence),
                "correction": "Determine whether the current claim warrants a correction.",
                "uncertainty": "Historical publication does not establish current severity or usefulness.",
            }
        )
        for entry in entries:
            entry["current_candidate_ids"] = [candidate_id]
    return candidates
