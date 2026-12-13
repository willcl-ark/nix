"""Discover candidates, challenge their claims, verify evidence, then judge."""

from .. import experiments as experiments, routing as routing
from ..errors import StaleReview
from . import discovery as discovery
from .discovery import (
    run_challenge_and_feedback,
    run_discovery_phase,
    run_historical_context,
)
from .judgment import (
    _judge_findings as _judge_findings,
    _published_findings as _published_findings,
    finalize_review,
)
from .state import (
    ADVERSARIAL_STAGES as ADVERSARIAL_STAGES,
    ALTERNATIVES_STAGES as ALTERNATIVES_STAGES,
    DISCOVERY_ORDER as DISCOVERY_ORDER,
    DISCOVERY_WORKERS as DISCOVERY_WORKERS,
    FULL_CONTEXT_STAGES as FULL_CONTEXT_STAGES,
    POOLED_STAGES as POOLED_STAGES,
    PipelineRun as PipelineRun,
    ReviewResult as ReviewResult,
    VerifiedReview as VerifiedReview,
    _backport_input as _backport_input,
    _historical_input as _historical_input,
    _record_validation_failure as _record_validation_failure,
    _run_stage as _run_stage,
    _stage_tools as _stage_tools,
)
from .verification import (
    EXPERIMENT_EVIDENCE_CHARS as EXPERIMENT_EVIDENCE_CHARS,
    _assess_backport as _assess_backport,
    _challenge_candidates as _challenge_candidates,
    _experiment_evidence as _experiment_evidence,
    _reconcile_history as _reconcile_history,
    _verify_candidates as _verify_candidates,
    _verify_concept as _verify_concept,
    _write_majors as _write_majors,
)


def review_with_independent_passes(
    case,
    runtime,
    prompt_config,
    routing_mode="enabled",
    blind_alternatives=True,
    archaeology=False,
    *,
    comment_format=None,
):
    run = PipelineRun(
        case,
        runtime,
        prompt_config,
        routing_mode=routing_mode,
        blind_alternatives=blind_alternatives,
        archaeology=archaeology,
        comment_format=comment_format,
    )
    run.plan_routing()
    run_historical_context(run)
    concept_candidate, alternatives_candidate = run_discovery_phase(run)
    run_challenge_and_feedback(run)

    if run.is_current is not None and not run.is_current():
        raise StaleReview()
    if run.backport_evidence is not None:
        _assess_backport(run.run_stage, run.review, run.backport_evidence, run.debug)

    if run.concept_only:
        run.stages["reconciliation"] = {
            "status": "skipped",
            "reason": routing.DRAFT_REASON,
        }
        run.stages["verifier"] = {
            "status": "skipped",
            "reason": routing.DRAFT_REASON,
            "required": False,
            "decisions": [],
        }
        run.debug["decisions"] = []
        verified = VerifiedReview(
            [],
            {},
            *_verify_concept(
                run.run_stage,
                run.review,
                run.prompt_config,
                concept_candidate,
                alternatives_candidate,
                run.debug,
                draft=True,
            ),
        )
    else:
        verified = _verify_candidates(
            run.run_stage,
            run.review,
            run.prompt_config,
            run.candidates,
            run.snapshot,
            concept_candidate,
            run.debug,
            run.feedback_packet,
            run.feedback_mappings,
            alternatives_candidate,
        )

    _write_majors(
        run.run_stage,
        run.runtime,
        run.prompt_config,
        run.review,
        run.snapshot,
        verified.findings,
    )
    findings, concept_summary = _judge_findings(
        run.run_stage,
        run.prompt_config,
        run.review,
        run.snapshot,
        verified,
        run.debug,
        run.concept_only,
    )
    return finalize_review(run, verified, findings, concept_summary)
