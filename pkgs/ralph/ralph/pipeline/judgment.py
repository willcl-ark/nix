"""Judge findings, reconcile published review memory, and render the final review."""

import json

from ..final_comment import render_report as render

from .. import coverage, protocol
from ..errors import StaleReview
from .state import ReviewResult, _record_validation_failure
from .verification import _experiment_evidence


def _judge_findings(
    run_stage, prompt_config, review, snapshot, verified, debug, draft=False
):
    stages = debug["stages"]
    findings = []
    concept_summary = None
    decisions = []
    concept = None
    if verified.findings or verified.concept is not None:
        try:
            answer = run_stage(
                "judge",
                review
                + "\n\nJudgment input:\n"
                + json.dumps(
                    {
                        "findings": verified.findings,
                        "finding_candidates": verified.candidate_ids,
                        "concept_assessment": verified.concept,
                        "challenges": debug.get("challenges", []),
                        "verification": stages["verifier"]["decisions"],
                        "experiment_evidence": _experiment_evidence(
                            stages["write_verifier"]
                        ),
                        "inspection_gaps": [
                            issue
                            for issue in coverage.summarize(debug)["issues"]
                            if issue["category"] == "inspection"
                        ],
                    }
                ),
                prompt_config.audit_prompts["judge"],
                protocol.JUDGE_SCHEMA,
            )
            result, findings, concept_summary = protocol.judgment(
                answer, verified.findings, verified.concept, snapshot, draft=draft
            )
            stages["judge"].update(result)
            decisions = result["decisions"]
            concept = result["concept"]
        except StaleReview:
            raise
        except Exception as exc:
            _record_validation_failure(stages["judge"], exc)
            decisions = [
                {
                    "finding_id": finding["id"],
                    "disposition": "unresolved",
                    "reason": "Publication withheld because judging did not complete.",
                }
                for finding in verified.findings
            ]
            if verified.concept is not None:
                concept = {
                    "disposition": "unresolved",
                    "reason": "Concept publication withheld because judging did not complete.",
                }
    else:
        stages["judge"] = {
            "model": prompt_config.models["judge"],
            "status": "skipped",
            "required": False,
            "reason": "No supported findings or concept to judge.",
            "turns": [],
            "tools": [],
        }
    if concept is not None:
        debug["concept_assessment"].update(
            status="verified"
            if concept["disposition"] == "publish"
            else concept["disposition"],
            judgment=concept,
            summary=concept_summary,
            edited_by="judge",
        )
    if draft and concept_summary is None and verified.concept is not None:
        # Without approved wording, a draft still gets the assessment itself.
        concept_summary = protocol.concept_summary(
            verified.concept, verified.concept["review_reason"]
        )
        debug["concept_assessment"].update(
            status="verified", summary=concept_summary, edited_by="fallback"
        )
    by_candidates = {
        tuple(verified.candidate_ids[decision["finding_id"]]): decision
        for decision in decisions
    }
    presented = {finding["id"]: finding for finding in findings}
    final_decisions = []
    for decision in stages.get("verifier", {}).get("decisions", []):
        verdict = by_candidates.get(tuple(decision["candidate_ids"]))
        if verdict is not None:
            decision = {
                **decision,
                "disposition": verdict["disposition"],
                "reason": verdict["reason"],
                "finding": presented.get(verdict["finding_id"]),
                "source_evidence": verdict.get("source_evidence", []),
            }
        elif decision["disposition"] == "refuted":
            decision = {**decision, "disposition": "drop"}
        final_decisions.append(decision)
    debug["judge_decisions"] = final_decisions
    debug["decisions"] = final_decisions
    return findings, concept_summary


def _published_findings(verified, findings, candidate_sources, stages):
    originals = {finding["id"]: finding for finding in verified.findings}
    published = []
    for finding in findings:
        identifier = finding["id"]
        sources = sorted(
            {
                candidate_sources[candidate_id]
                for candidate_id in verified.candidate_ids[identifier]
            }
        )
        published.append(
            {
                **originals[identifier],
                "presented_title": finding["title"],
                "presented_summary": finding["summary"],
                "presented_body": finding["body"],
                "raised_by": sources,
                "raised_by_models": sorted(
                    {stages[stage]["model"] for stage in sources}
                ),
                "verified_by": "verifier",
                "verified_by_model": stages["verifier"]["model"],
                "judged_by": "judge",
                "judged_by_model": stages["judge"]["model"],
                "edited_by": "judge",
                "edited_by_model": stages["judge"]["model"],
            }
        )
    return published


def reconcile_published_memory(debug, verified, published):
    """Link published findings back to historical review memory entries."""
    severity_order = {"suggestion": 0, "minor": 1, "major": 2, "critical": 3}
    for entry in debug.get("review_memory", []):
        candidate_ids = set(entry.get("current_candidate_ids", []))
        entry["current_finding_ids"] = [
            finding["id"]
            for finding in published
            if candidate_ids
            and candidate_ids.intersection(verified.candidate_ids[finding["id"]])
        ]
        if entry["current_finding_ids"] and entry["status"] in {"fixed", "invalid"}:
            entry.update(
                status="unclear",
                reason="The reconciliation conflicts with a verified current finding.",
                collapsed=False,
                unchanged_since_report=False,
            )
        current_severity = max(
            (
                severity_order.get(finding["severity"], 3)
                for finding in published
                if finding["id"] in entry["current_finding_ids"]
            ),
            default=-1,
        )
        original_severity = severity_order.get(entry.get("severity"), 0)
        if current_severity > original_severity:
            entry["collapsed"] = False
        previous_severity = max(
            (
                severity_order.get(finding.get("severity"), 3)
                for finding in entry.get("last_presented_findings", [])
            ),
            default=original_severity,
        )
        if current_severity > previous_severity:
            entry["unchanged_since_report"] = False
    for finding in published:
        linked_groups = {
            entry.get("duplicate_of") or entry["key"]
            for entry in debug.get("review_memory", [])
            if finding["id"] in entry["current_finding_ids"]
        }
        linked = [
            entry
            for entry in debug.get("review_memory", [])
            if (entry.get("duplicate_of") or entry["key"]) in linked_groups
            and entry["status"] not in {"fixed", "invalid"}
        ]
        # Replies belong to individual reports. One answered report cannot hide
        # a current finding also linked to an unanswered historical report.
        if any(not entry["collapsed"] for entry in linked):
            for entry in linked:
                entry["collapsed"] = False


def build_finding_attribution(findings, verified, published):
    published_by_id = {finding["id"]: finding for finding in published}
    finding_candidates = verified.candidate_ids
    return [
        {
            "finding_id": finding["id"],
            **{
                key: finding[key]
                for key in ("title", "path", "line", "side", "commit", "parent")
                if key in finding
            },
            "presented_body": finding["body"],
            "presented_summary": finding["summary"],
            "candidate_ids": finding_candidates[finding["id"]],
            **{
                key: published_by_id[finding["id"]][key]
                for key in (
                    "raised_by",
                    "raised_by_models",
                    "verified_by",
                    "verified_by_model",
                    "judged_by",
                    "judged_by_model",
                    "edited_by",
                    "edited_by_model",
                )
            },
        }
        for finding in findings
    ]


def finalize_review(run, verified, findings, concept_summary):
    """Compute final coverage, reconcile memory/attribution, and render output."""
    debug = run.debug
    debug["coverage"] = coverage.summarize(debug)
    backport = debug.get("backport_assessment")
    if backport is not None and backport["verdict"] == "Faithful":
        blockers = list(debug["coverage"]["limitations"])
        if any(finding["kind"] == "defect" for finding in findings):
            blockers.append(
                "Verified defects conflict with the claimed faithful backport verdict."
            )
        if blockers or debug["coverage"]["status"] != "complete":
            backport["verdict"] = "Needs clarification"
            backport["summary"] = (
                "The review did not establish a faithful and correct backport."
            )
            backport["limitations"] = list(
                dict.fromkeys(
                    [
                        *backport["limitations"],
                        *(blockers or ["Review coverage is incomplete."]),
                    ]
                )
            )
            debug["coverage"] = coverage.summarize(debug)
    debug["alternatives"] = verified.alternatives
    published = _published_findings(
        verified, findings, run.candidate_sources, run.stages
    )
    reconcile_published_memory(debug, verified, published)
    debug["finding_attribution"] = build_finding_attribution(
        findings, verified, published
    )
    if run.usage is not None:
        debug["usage"] = run.usage.summary()
    debug.pop("pipeline_stage", None)
    content = render(
        findings,
        debug["coverage"]["limitations"],
        concept_summary,
        backport=debug.get("backport_assessment"),
        historical_context=run.historical_context,
        review_memory=debug.get("review_memory"),
        head_sha=run.snapshot.head_sha,
        review_tier=run.plan["tier"],
        verification_failed=debug["coverage"]["verification"]["status"] == "failed",
        comment_format=run.comment_format,
        draft=run.concept_only,
    )
    concept_concern = (
        verified.concept is not None
        and bool(concept_summary)
        and verified.concept["assessment"] != "worth_pursuing"
    )
    return ReviewResult(content, published, concept_concern)
