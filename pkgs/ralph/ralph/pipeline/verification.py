"""Backport assessment, challenger, verification, history reconciliation, and write verification."""

import json

from .. import coverage, experiments, feedback, protocol
from ..errors import StaleReview
from .state import _record_validation_failure, VerifiedReview


def _assess_backport(run_stage, input_text, evidence, debug):
    """Assess fidelity separately so re-review schemas stay bounded."""
    try:
        answer = run_stage(
            "backport_assessment",
            input_text,
            "Assess the supplied backport's fidelity and target-branch suitability. "
            "Inspect the source evidence and account for every original commit. "
            "Return only the supplied backport assessment schema; candidate findings "
            "are unverified leads, not established defects.",
            protocol.BACKPORT_ASSESSMENT,
        )
        assessment = protocol.backport_assessment(json.loads(answer), evidence)
        debug["backport_assessment"] = assessment
        debug["stages"]["backport_assessment"]["coverage"] = {
            "status": "partial" if assessment["limitations"] else "complete",
            "limitations": assessment["limitations"],
        }
    except StaleReview:
        raise
    except Exception as exc:
        _record_validation_failure(debug["stages"]["backport_assessment"], exc)
        debug["backport_assessment"]["limitations"].append(str(exc))


def _verify_candidates(
    run_stage,
    input_text,
    prompt_config,
    candidates,
    snapshot,
    concept_candidate,
    debug,
    feedback_packet=None,
    feedback_mappings=None,
    blind_alternatives=None,
):
    stages = debug["stages"]
    if feedback_packet is not None and feedback.open_findings(feedback_packet):
        _reconcile_history(
            run_stage,
            input_text,
            prompt_config,
            feedback_packet,
            feedback_mappings,
            candidates,
            snapshot,
            debug,
        )
    else:
        stages["reconciliation"] = {
            "status": "skipped",
            "reason": "No open previous findings",
        }
    history_candidates = feedback.publication_candidates(
        debug.get("review_memory", []), snapshot
    )
    candidates.extend(history_candidates)
    debug.setdefault("candidate_sources", {}).update(
        (candidate["id"], "reconciliation") for candidate in history_candidates
    )
    accepted = []
    finding_candidates = {}
    if not candidates:
        stages["verifier"] = {
            "status": "skipped",
            "reason": "No candidate findings",
            "required": False,
            "decisions": [],
        }
        debug["decisions"] = []
    else:
        finding_input = {
            "candidate_findings": candidates,
            "challenges": debug.get("challenges", []),
            "inspection_gaps": [
                issue
                for issue in coverage.summarize(debug)["issues"]
                if issue["category"] == "inspection"
            ],
        }
        try:
            answer = run_stage(
                "verifier",
                input_text + "\n\nVerification input:\n" + json.dumps(finding_input),
                prompt_config.audit_prompts["verifier"],
                protocol.VERIFIER_SCHEMA,
                check_answer=lambda text: protocol.verification_problems(
                    text, candidates, snapshot
                ),
            )
            result, accepted = protocol.verification(answer, candidates, snapshot)
            stages["verifier"]["coverage"] = result["coverage"]
            stages["verifier"]["decisions"] = result["decisions"]
            debug["verifier_decisions"] = result["decisions"]
            debug["decisions"] = result["decisions"]
            published = [
                decision
                for decision in result["decisions"]
                if decision["disposition"] == "supported"
            ]
            finding_candidates = {
                finding["id"]: decision["candidate_ids"]
                for finding, decision in zip(accepted, published)
            }
            if result["validation_errors"]:
                stages["verifier"]["validation_errors"] = result["validation_errors"]
        except StaleReview:
            raise
        except Exception as exc:
            _record_validation_failure(stages["verifier"], exc)
    verified_concept, verified_alternatives = _verify_concept(
        run_stage,
        input_text,
        prompt_config,
        concept_candidate,
        blind_alternatives,
        debug,
    )
    return VerifiedReview(
        accepted, finding_candidates, verified_concept, verified_alternatives
    )


def _verify_concept(
    run_stage,
    input_text,
    prompt_config,
    concept_candidate,
    blind_alternatives,
    debug,
    draft=False,
):
    stages = debug["stages"]
    if concept_candidate is None and not blind_alternatives:
        stages["concept_verifier"] = {
            "status": "skipped",
            "reason": "No concept or alternative candidates",
        }
        return None, []
    verified_concept = None
    verified_alternatives = []
    try:
        answer = run_stage(
            "concept_verifier",
            input_text
            + "\n\nConcept verification input:\n"
            + json.dumps(
                {
                    "concept_candidate": concept_candidate,
                    "blind_alternatives": blind_alternatives or [],
                }
            ),
            prompt_config.audit_prompts["concept_verifier"],
            protocol.CONCEPT_VERIFIER_SCHEMA,
        )
        result = protocol.concept_verification(
            answer, concept_candidate, blind_alternatives, draft=draft
        )
        stages["concept_verifier"]["coverage"] = result["coverage"]
        previous_concept = debug.get("concept_assessment", {})
        concept_status = (
            "verified"
            if result["concept"]["disposition"] == "publish"
            else result["concept"]["disposition"]
        )
        if concept_candidate is None and previous_concept.get("status") in {
            "skipped",
            "failed",
        }:
            concept_status = previous_concept["status"]
        alternative_sources = {
            "concept_candidate": (concept_candidate or {}).get("alternatives", []),
            "blind_alternatives": blind_alternatives or [],
        }
        selected_alternatives = [
            (
                decision["source"],
                alternative_sources[decision["source"]][decision["index"]],
            )
            for decision in result["alternatives"]
            if decision["disposition"] == "publish"
        ]
        # A draft's assessment is its whole review, so the verdict shapes the
        # judge's wording instead of deciding whether the assessment appears.
        if result["concept"]["disposition"] == "publish" or (
            draft and concept_candidate is not None
        ):
            verified_concept = {
                **concept_candidate,
                "proposed_review": result["concept"]["proposed_review"],
                "review_reason": result["concept"]["review_reason"],
                "alternatives": [
                    option
                    for source, option in selected_alternatives
                    if source == "concept_candidate"
                ],
            }
            if draft:
                verified_concept["verifier_verdict"] = {
                    key: result["concept"][key] for key in ("disposition", "reason")
                }
        verified_alternatives = [
            option
            for source, option in selected_alternatives
            if verified_concept is None or source != "concept_candidate"
        ]
        debug["concept_assessment"] = {
            **previous_concept,
            "status": concept_status,
            "verification": {**result["concept"], "assessment": verified_concept},
        }
        stages["concept_verifier"]["alternative_decisions"] = result["alternatives"]
        if result["concept_validation_error"]:
            stages["concept_verifier"]["concept_validation_error"] = result[
                "concept_validation_error"
            ]
        if result["alternatives_validation_error"]:
            stages["concept_verifier"]["alternatives_validation_error"] = result[
                "alternatives_validation_error"
            ]
    except StaleReview:
        raise
    except Exception as exc:
        _record_validation_failure(stages["concept_verifier"], exc)
        if draft and concept_candidate is not None:
            verified_concept = {
                **concept_candidate,
                "alternatives": [],
                "verifier_verdict": {
                    "disposition": "unresolved",
                    "reason": "Concept verification did not complete.",
                },
            }
    return verified_concept, verified_alternatives


def _reconcile_history(
    run_stage,
    input_text,
    prompt_config,
    feedback_packet,
    feedback_mappings,
    candidates,
    snapshot,
    debug,
):
    stages = debug["stages"]
    try:
        answer = run_stage(
            "reconciliation",
            input_text
            + "\n\nReconciliation input:\n"
            + json.dumps(
                {
                    "review_feedback": feedback.reconciliation_input(feedback_packet),
                    "feedback_mappings": feedback_mappings,
                    "candidate_findings": candidates,
                }
            ),
            prompt_config.audit_prompts["reconciliation"],
            feedback.RECONCILIATION_RESPONSE_SCHEMA,
        )
        result = feedback.reconciliation_response(answer)
        errors = []
        debug["review_memory"] = feedback.reconcile(
            feedback_packet,
            result["review_reconciliation"],
            candidates,
            snapshot,
            mappings=feedback_mappings,
            validation_errors=errors,
        )
        stages["reconciliation"]["coverage"] = result["coverage"]
        stages["reconciliation"]["reconciliation_validation_errors"] = errors
    except StaleReview:
        raise
    except Exception as exc:
        _record_validation_failure(stages["reconciliation"], exc)


def _challenge_candidates(
    run_stage, prompt_config, review, candidates, snapshot, debug
):
    if not candidates:
        debug["stages"]["challenger"] = {
            "model": prompt_config.models["challenger"],
            "status": "skipped",
            "reason": "No candidates to challenge.",
            "turns": [],
            "tools": [],
        }
        debug["challenges"] = []
        return
    try:
        answer = run_stage(
            "challenger",
            review + "\n\nChallenge input:\n" + json.dumps({"candidates": candidates}),
            prompt_config.audit_prompts["challenger"],
            protocol.CHALLENGER_SCHEMA,
        )
        result = protocol.challenge(answer, candidates, snapshot)
        debug["stages"]["challenger"].update(result)
        debug["challenges"] = result["challenges"]
    except StaleReview:
        raise
    except Exception as exc:
        _record_validation_failure(debug["stages"]["challenger"], exc)
        debug["challenges"] = [
            {
                "candidate_id": candidate["id"],
                "outcome": "unresolved",
                "reason": "Challenge did not complete; verify the candidate independently.",
                "source_evidence": [],
            }
            for candidate in candidates
        ]


EXPERIMENT_EVIDENCE_CHARS = 48000


def _experiment_evidence(record, *, finding_ids=None, max_chars=EXPERIMENT_EVIDENCE_CHARS):
    # Keep the runner's complete artifacts in the trace. The judge gets
    # a bounded excerpt and must not infer anything from omitted evidence.
    payload = {
        key: record[key]
        for key in ("status", "results", "execution", "reason", "error_type")
        if key in record
    }
    if finding_ids is not None and isinstance(payload.get("results"), list):
        wanted = set(finding_ids)
        payload["results"] = [
            item
            for item in payload["results"]
            if isinstance(item, dict) and item.get("finding_id") in wanted
        ]
        if not payload["results"]:
            payload.pop("execution", None)
    if payload.get("status") != "completed":
        payload.pop("execution", None)
    evidence = json.dumps(payload)
    if len(evidence) > max_chars:
        evidence = (
            evidence[:max_chars] + "\n[Experiment evidence truncated]"
        )
    return evidence


def _write_majors(run_stage, runtime, prompt_config, review, snapshot, findings):
    majors = [finding for finding in findings if finding["severity"] == "major"]
    stages = runtime.debug["stages"]
    stages["write_verifier"] = {
        "model": prompt_config.models["write_verifier"],
        "status": "skipped",
        "turns": [],
        "tools": [],
        "reason": "No major findings to investigate",
    }
    if not majors:
        return
    session = None
    try:
        session = experiments.ExperimentSession(
            snapshot,
            [finding["id"] for finding in majors],
            check_cancelled=runtime.check_cancelled,
            check_current=runtime.check_current,
        )
        with session:
            answer = run_stage(
                "write_verifier",
                review
                + "\n\nExperiment input:\n"
                + json.dumps(
                    {
                        "findings": majors,
                        "head_sha": snapshot.head_sha,
                        "diff_base_sha": snapshot.diff_base_sha,
                    }
                ),
                prompt_config.audit_prompts["write_verifier"],
                protocol.WRITE_VERIFIER_SCHEMA,
                experiment_session=session,
            )
            result = protocol.write_verification(answer, majors, session.record)
            stages["write_verifier"]["results"] = result["results"]
    except StaleReview:
        stages["write_verifier"]["status"] = "stale"
        raise
    except Exception as exc:
        record = stages["write_verifier"]
        if record["status"] == "skipped":
            record.update(status="failed", error_type=type(exc).__name__)
        _record_validation_failure(record, exc)
        record["reason"] = (
            "Optional experiment did not complete; static verification continues."
        )
    finally:
        record = stages["write_verifier"]
        if session is not None:
            record["execution"] = session.record
