"""Discover candidates, challenge their claims, verify evidence, then judge."""

import json
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace

from final_comment import render_report as render

from . import (
    coverage,
    experiments,
    feedback,
    model,
    progress,
    protocol,
    refusals,
    routing,
    stages as stage_registry,
)
from .repository import audit_developer_notes, focused_review_input

# Discovery stages never read each other's output and share a bounded pool.
# This sequence orders pooled candidates before the challenger examines them.
DISCOVERY_ORDER = (
    "script",
    "crypto",
    "independent",
    *stage_registry.ADVERSARIAL_STAGES,
    "concurrency",
    "gui",
    "state",
    "public_contract",
    "build",
    "tests",
    "tests_followup",
    "symbol_usage",
    "commit_flow",
    *stage_registry.DESIGN_STAGES,
)
DISCOVERY_WORKERS = 6
ADVERSARIAL_STAGES = stage_registry.ADVERSARIAL_STAGES
ALTERNATIVES_STAGES = stage_registry.ALTERNATIVES_STAGES
POOLED_STAGES = frozenset({*DISCOVERY_ORDER, "archaeologist", *ALTERNATIVES_STAGES})
FULL_CONTEXT_STAGES = {
    "commit_flow",
    "script",
    "crypto",
    "symbol_usage",
    "independent",
    "challenger",
    *ADVERSARIAL_STAGES,
    "verifier",
    "concept_verifier",
    "reconciliation",
    "backport_assessment",
    "write_verifier",
    "judge",
}


def _backport_input(input_text, evidence):
    if evidence is None:
        return input_text
    return "Backport evidence packet:\n" + json.dumps(evidence) + "\n\n" + input_text


def _stage_tools(name, runtime, settings):
    historical = name == "historical_context"
    research_evidence = runtime.case.research_evidence if historical else None
    discussion_lookup = (
        runtime.discussion_lookup if historical and research_evidence is None else None
    )
    tools = model.TOOL_SETS[settings.tool_set]
    if historical:
        tools = [
            tool for tool in tools if tool.get("name") != "read_current_pr_discussion"
        ]
    if name in ALTERNATIVES_STAGES:
        # Blind alternatives can only inspect the comparison base.
        tools = [tool for tool in tools if tool in model.BASE_TOOLS]
    if (
        tools
        and runtime.case.backport_evidence is not None
        and name not in ALTERNATIVES_STAGES
    ):
        tools = [*tools, *model.BACKPORT_TOOLS]
    return model.available_tools(
        tools,
        discussion_lookup,
        research_evidence,
        False,  # Remote evidence must have captured passages, unlike hosted web.
    )


def _run_stage(
    runtime,
    prompt_config,
    plan,
    name,
    input_text,
    prompt,
    schema,
    *,
    tools=True,
    experiment_session=None,
    check_answer=None,
    refused_attempt=None,
):
    debug = runtime.debug
    stages = debug["stages"]
    outputs = debug["stage_outputs"]
    if name not in POOLED_STAGES:
        debug["pipeline_stage"] = name
    settings = prompt_config.profile.stages[
        {
            "tests_followup": "tests",
            "backport_assessment": "verifier",
            "concept_verifier": "verifier",
        }.get(name, name)
    ]
    if refused_attempt is not None:
        settings = replace(
            settings,
            model=settings.refusal_model,
            max_output_tokens=settings.refusal_max_output_tokens,
        )
    stage_model = settings.model
    record = {"model": stage_model, "status": "running", "turns": [], "tools": []}
    if refused_attempt is not None:
        record["refused_attempt"] = refused_attempt
    stages[name] = record
    if name == "historical_context":
        record["historical_research"] = plan["historical_research"]
        if plan["historical_research"]["mode"] == "focused":
            settings = replace(
                settings,
                max_tool_calls={
                    tier: min(limit, 12)
                    for tier, limit in settings.max_tool_calls.items()
                },
                max_context_calls=min(settings.max_context_calls, 6),
                max_history_calls=min(settings.max_history_calls, 2),
                max_output_tokens=min(settings.max_output_tokens, 4000),
            )
    if name in ADVERSARIAL_STAGES:
        record["profiles"] = list(plan["profiles"])
    try:
        effort, output_tokens = settings.reasoning_effort, settings.max_output_tokens
        if tools:
            calls = settings.max_tool_calls[plan["tier"]]
            available_tools = _stage_tools(name, runtime, settings)
            if experiment_session is not None:
                available_tools = [*available_tools, *experiments.TOOLS]
            answer = runtime.review(
                name,
                input_text,
                prompt=prompt,
                model_name=stage_model,
                record=record,
                tools=available_tools,
                max_tool_calls=calls,
                max_context_calls=settings.max_context_calls,
                max_history_calls=settings.max_history_calls,
                max_web_search_calls_per_response=settings.max_web_search_calls_per_response,
                max_output_tokens=output_tokens,
                reasoning_effort=effort,
                first_tool_required=bool(available_tools)
                and (
                    name in FULL_CONTEXT_STAGES
                    or name
                    in {"historical_context", "archaeologist", *ALTERNATIVES_STAGES}
                ),
                response_schema=schema,
                timeout=settings.timeout,
                final_timeout=settings.final_timeout,
                **({"check_answer": check_answer} if check_answer is not None else {}),
                **(
                    {"experiment_session": experiment_session}
                    if experiment_session is not None
                    else {}
                ),
                **(
                    {
                        "backend": settings.backend,
                        "base_only": settings.tool_set == "base",
                    }
                    if settings.backend != "http"
                    else {}
                ),
            )
        else:
            answer, response = runtime.audit(
                name,
                prompt,
                input_text,
                model_name=stage_model,
                max_output_tokens=output_tokens,
                response_schema=schema,
                reasoning_effort=effort,
                debug_record=record,
                timeout=settings.timeout,
            )
            if response["status"] != "completed":
                raise protocol.InvalidReview("Stage response was incomplete")
        outputs[name] = answer
        record["raw_output"] = answer
        record["status"] = "completed"
        return answer
    except model.StaleReview:
        record["status"] = "stale"
        raise
    except Exception as exc:
        record["status"] = "failed"
        record["error_type"] = type(exc).__name__
        if (
            refused_attempt is None
            and settings.refusal_model is not None
            and refusals.failure_kind(record)
        ):
            return _run_stage(
                runtime,
                prompt_config,
                plan,
                name,
                input_text,
                prompt,
                schema,
                tools=tools,
                experiment_session=experiment_session,
                check_answer=check_answer,
                refused_attempt=record,
            )
        if record.get("raw_output"):
            outputs[name] = record["raw_output"]
        raise


@dataclass
class ReviewResult:
    content: str
    findings: list
    concept_concern: bool


@dataclass
class VerifiedReview:
    findings: list
    candidate_ids: dict
    concept: dict | None
    alternatives: list


def _record_validation_failure(record, error):
    if record["status"] == "completed":
        record.update(status="invalid", error_type=type(error).__name__)
    if isinstance(error, protocol.InvalidReview):
        record["validation_error"] = str(error)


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
    except model.StaleReview:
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
        except model.StaleReview:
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
    except model.StaleReview:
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
    except model.StaleReview:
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
    except model.StaleReview:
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


def _historical_input(context):
    """Send each passage once: captured_sources already lists cited ones first."""
    return {
        **context,
        **{
            field: [
                {key: value for key, value in item.items() if key != "source_records"}
                for item in context[field]
            ]
            for field in (
                "documented_rationale",
                "inferred_rationale",
                "unresolved_disagreements",
            )
        },
    }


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
        except model.StaleReview:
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
    debug["decisions"] = final_decisions
    return findings, concept_summary


EXPERIMENT_EVIDENCE_CHARS = 48000


def _experiment_evidence(record):
    # Keep the runner's complete artifacts in the trace. The judge gets
    # a bounded excerpt and must not infer anything from omitted evidence.
    evidence = json.dumps(
        {
            key: record[key]
            for key in ("status", "results", "execution", "reason", "error_type")
            if key in record
        }
    )
    if len(evidence) > EXPERIMENT_EVIDENCE_CHARS:
        evidence = (
            evidence[:EXPERIMENT_EVIDENCE_CHARS] + "\n[Experiment evidence truncated]"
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
    except model.StaleReview:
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
    review = case.review
    snapshot = case.snapshot
    debug = runtime.debug
    usage = runtime.usage
    is_current = runtime.is_current
    research_evidence = case.research_evidence
    backport_evidence = case.backport_evidence
    concept_only = archaeology and (case.source or {}).get("draft") is True
    feedback_packet = (
        case.review_feedback
        if case.review_feedback
        and case.review_feedback.get("findings")
        and not concept_only
        else None
    )
    feedback_mappings = None
    if case.review_feedback is not None:
        debug["review_memory"] = feedback.reconcile(
            case.review_feedback, [], [], snapshot
        )
    if backport_evidence is not None:
        debug["backport_evidence"] = backport_evidence
        debug["backport_assessment"] = {
            "verdict": "Needs clarification",
            "summary": "Backport verification did not complete.",
            "evidence": [],
            "required_fixes": [],
            "limitations": ["No validated backport assessment is available."],
        }
    stages = debug.setdefault("stages", {})
    debug.setdefault("stage_outputs", {})
    candidates = []
    candidate_sources = debug.setdefault("candidate_sources", {})
    concept_candidate = None
    alternatives_candidate = None
    research_inventory = (
        model.research.inventory(research_evidence)
        if research_evidence is not None
        else None
    )
    plan = {"tier": "sensitive"}

    def with_research_inventory(input_text):
        if research_inventory is None:
            return input_text
        return input_text + "\n\nFrozen research inventory:\n" + research_inventory

    debug["pipeline_stage"] = "routing"
    strategy = prompt_config.strategy
    if concept_only:
        plan = routing.draft_plan(prompt_config, debug)
        # Drafts skip code review, so the concept assessment gets the
        # research model's settings instead.
        research = prompt_config.profile.stages["historical_context"]
        prompt_config = replace(
            prompt_config,
            profile=prompt_config.profile.with_stages(
                {
                    "archaeologist": {
                        "model": research.model,
                        "reasoning_effort": research.reasoning_effort,
                        "max_output_tokens": research.max_output_tokens,
                    }
                }
            ),
        )
    else:
        plan = routing.plan_review(
            runtime, review, snapshot, prompt_config, debug, routing_mode
        )
    debug["profile_selection"] = {
        "requested": prompt_config.profile.name,
        "effective": prompt_config.profile.name,
        "reason": "Requested settings.",
    }

    def select_profile():
        nonlocal prompt_config
        if "consensus" in plan["profiles"] and prompt_config.profile.name != "high":
            if prompt_config.high_profile is None:
                raise ValueError(
                    "Consensus review requires frozen high-profile settings"
                )
            prompt_config = replace(prompt_config, profile=prompt_config.high_profile)
            debug["profile_selection"].update(
                effective="high", reason="Consensus review requires high settings."
            )

    def log_plan(event, **fields):
        agents = set() if concept_only else {"independent", *plan["audits"]}
        if plan["tier"] == "sensitive":
            agents.update(ADVERSARIAL_STAGES)
        progress.emit(
            event,
            context=runtime.log_context,
            tier=plan["tier"],
            profile=prompt_config.profile.name,
            agents=sorted(agents),
            adversarial_profiles=plan["profiles"],
            **fields,
        )

    select_profile()
    log_plan(
        "routing",
        mode="draft" if concept_only else routing_mode,
        strategy=strategy.name,
    )
    historical_context = None
    notes = None
    test_paths = sorted(
        path
        for path in snapshot.changed_paths
        if "tests" in routing.domain_audits([path], strategy)
    )

    def run_stage(
        name,
        input_text,
        prompt,
        schema,
        *,
        tools=True,
        experiment_session=None,
        check_answer=None,
    ):
        if historical_context is not None and name not in {
            "historical_context",
            *ALTERNATIVES_STAGES,
        }:
            input_text = (
                "Historical design context and captured sources:\n"
                + json.dumps(_historical_input(historical_context))
                + "\n\n"
                + input_text
            )
        if backport_evidence is not None:
            input_text = _backport_input(input_text, backport_evidence)
            prompt += "\n\n" + prompt_config.audit_prompts["backport"]
        if concept_only and name in {"concept_verifier", "judge"}:
            prompt += "\n\n" + prompt_config.audit_prompts["draft"]
        # Read the current plan after any discovery-driven escalation.
        return _run_stage(
            runtime,
            prompt_config,
            plan,
            name,
            input_text,
            prompt,
            schema,
            tools=tools,
            experiment_session=experiment_session,
            check_answer=check_answer,
        )

    def discover(name, required_test_paths=None):
        nonlocal notes
        stage_settings = prompt_config.profile.stages[
            "tests" if name == "tests_followup" else name
        ]
        if stage_settings.backend == "agy" and not getattr(
            runtime, "agy_executable", None
        ):
            stages[name] = {
                "model": stage_settings.model,
                "backend": "agy",
                "status": "skipped",
                "reason": "Antigravity CLI is not configured.",
                "turns": [],
                "tools": [],
            }
            return None
        prompt_name = "tests" if name == "tests_followup" else name
        required_test_paths = (
            test_paths if required_test_paths is None else required_test_paths
        )
        prompt = (
            prompt_config.instructions
            if name == "independent"
            else prompt_config.audit_prompts[prompt_name]
        )
        if name in ADVERSARIAL_STAGES and plan["profiles"]:
            prompt += "\n\n" + "\n\n".join(
                prompt_config.audit_prompts[profile] for profile in plan["profiles"]
            )
        prompt += "\n\n" + prompt_config.audit_prompts["common"]
        spec = stage_registry.STAGE_SPECS.get(name)
        focus_name = spec.role if spec is not None else prompt_name
        input_text = (
            review
            if name in FULL_CONTEXT_STAGES
            else focused_review_input(review, snapshot, focus_name)
        )
        if name in stage_registry.DESIGN_STAGES:
            if notes is None:
                notes = audit_developer_notes(snapshot)
            input_text += "\n\nComparison-base doc/developer-notes.md index:\n" + notes
        if prompt_name == "tests":
            input_text += "\n\nRequired test-review paths:\n" + json.dumps(
                required_test_paths
            )
        if name == "tests_followup":
            input_text += "\n\nTest coverage follow-up:\n" + json.dumps(
                {
                    "paths": required_test_paths,
                    "previous_test_coverage": stages.get("tests", {}).get(
                        "test_coverage", []
                    ),
                    "rejected_test_coverage": stages.get("tests", {}).get(
                        "rejected_test_coverage", []
                    ),
                    "candidates": candidates,
                }
            )
        try:
            schema = (
                protocol.TESTS_DISCOVERY_SCHEMA
                if prompt_name == "tests"
                else protocol.COMMIT_DISCOVERY_SCHEMA
                if name == "commit_flow"
                else protocol.DISCOVERY_SCHEMA
            )

            def parse(text):
                if prompt_name == "tests":
                    return protocol.tests_discovery(
                        text, snapshot, required_test_paths, stage=name
                    )
                return protocol.discovery(text, name, snapshot)

            answer = run_stage(
                name,
                input_text,
                prompt,
                schema,
                check_answer=protocol.discovery_checker(parse),
            )
            result = parse(answer)
            if prompt_name == "tests":
                stages[name]["test_coverage"] = result["test_coverage"]
                stages[name]["rejected_test_coverage"] = result[
                    "rejected_test_coverage"
                ]
            stages[name]["coverage"] = result["coverage"]
            if result["rejected_findings"]:
                stages[name]["rejected_findings"] = result["rejected_findings"]
            return result
        except model.StaleReview:
            raise
        except Exception as exc:
            record = stages[name]
            _record_validation_failure(record, exc)
            return None

    def collect(name, result):
        if result is None:
            return False
        candidates.extend(result["findings"])
        candidate_sources.update(
            {finding["id"]: name for finding in result["findings"]}
        )
        return result["requires_sensitive_review"]

    def run_archaeologist():
        prompt = prompt_config.audit_prompts["archaeologist"]
        input_text = (
            f"Current PR: {case.source['url']}\n"
            f"Changed paths: {json.dumps(sorted(snapshot.changed_paths))}\n\n"
            f"{review}"
        )
        try:
            answer = run_stage(
                "archaeologist",
                input_text,
                prompt,
                protocol.ARCHAEOLOGY_SCHEMA,
                check_answer=lambda text: protocol.parse_problems(
                    protocol.archaeology, text
                ),
            )
            result = protocol.archaeology(answer)
            stages["archaeologist"]["coverage"] = result["coverage"]
            debug["concept_assessment"] = {
                "status": "candidate",
                "stage": "archaeologist",
                "candidate": result["assessment"],
                "coverage": result["coverage"],
            }
            return result["assessment"]
        except model.StaleReview:
            raise
        except Exception as exc:
            record = stages["archaeologist"]
            _record_validation_failure(record, exc)
            debug["concept_assessment"] = {
                "status": "failed",
                "error_type": type(exc).__name__,
            }
            return None

    def run_research():
        concept = None
        if archaeology:
            concept = run_archaeologist()
        else:
            reason = "Archaeology was not requested."
            debug["concept_assessment"] = {"status": "skipped", "reason": reason}
            for name in ("archaeologist", *ALTERNATIVES_STAGES):
                stages[name] = {
                    "model": prompt_config.models[name],
                    "status": "skipped",
                    "reason": reason,
                    "turns": [],
                    "tools": [],
                }
        if backport_evidence is not None:
            for name in ALTERNATIVES_STAGES:
                stages[name] = {
                    "model": prompt_config.models[name],
                    "status": "skipped",
                    "reason": "Backport review focuses on fidelity and release suitability.",
                    "turns": [],
                    "tools": [],
                }
        elif blind_alternatives and concept is not None:
            # Only the goal and baseline cross this boundary, never the PR solution
            # or discussion. The tools expose only the pinned comparison-base tree.
            alternative_input = json.dumps(
                {key: concept[key] for key in ("problem", "goal", "baseline")}
            )

            def run_alternative_stage(name):
                stage_settings = prompt_config.profile.stages[name]
                if stage_settings.backend == "agy" and not getattr(
                    runtime, "agy_executable", None
                ):
                    stages[name] = {
                        "model": stage_settings.model,
                        "backend": "agy",
                        "status": "skipped",
                        "reason": "Antigravity CLI is not configured.",
                        "turns": [],
                        "tools": [],
                    }
                    return None
                try:
                    answer = run_stage(
                        name,
                        alternative_input,
                        prompt_config.audit_prompts[name],
                        protocol.ALTERNATIVES_SCHEMA,
                    )
                    result = protocol.blind_alternatives(answer)
                    stages[name]["coverage"] = result["coverage"]
                    return result["alternatives"]
                except model.StaleReview:
                    raise
                except Exception as exc:
                    record = stages[name]
                    if record["status"] == "completed":
                        record.update(status="invalid", error_type=type(exc).__name__)
                    return None

            with ThreadPoolExecutor(max_workers=len(ALTERNATIVES_STAGES)) as alt_pool:
                futures = {
                    name: alt_pool.submit(run_alternative_stage, name)
                    for name in ALTERNATIVES_STAGES
                }
                merged = []
                succeeded = False
                for name in ALTERNATIVES_STAGES:
                    options = futures[name].result()
                    if options is not None:
                        succeeded = True
                        merged.extend(options)
            return concept, (merged if succeeded else None)
        elif blind_alternatives and archaeology:
            for name in ALTERNATIVES_STAGES:
                stages[name] = {
                    "model": prompt_config.models[name],
                    "status": "skipped",
                    "reason": "No valid problem and baseline from concept review.",
                    "turns": [],
                    "tools": [],
                }
        return concept, None

    selected = set() if concept_only else {"independent", *plan["audits"]}
    if "design" in selected:
        selected.add("design_agy")
    if plan["tier"] == "sensitive":
        selected.update(ADVERSARIAL_STAGES)

    def escalate_review(name, requested):
        nonlocal plan
        if not requested or plan["tier"] == "sensitive":
            return
        if name in {"script", "crypto", "independent"}:
            selected.update(
                audit for audit in strategy.audits if audit not in {"script", "crypto"}
            )
            profiles = list(strategy.adversarial_profiles)
            evidence = "Overview requested sensitive review"
        else:
            selected.update(("state", "concurrency"))
            profiles = plan["profiles"] or list(strategy.adversarial_profiles)
            evidence = f"{name} requested sensitive review"
            debug["routing"]["escalated_by"] = name
        selected.update(ADVERSARIAL_STAGES)
        if "design" in selected:
            selected.add("design_agy")
        plan = {
            **plan,
            "tier": "sensitive",
            "audits": [audit for audit in strategy.audits if audit in selected],
            "profiles": profiles,
            "evidence": plan["evidence"] + [evidence],
        }
        debug["routing"]["selected"] = plan
        select_profile()
        log_plan("escalation", source=name)

    def unchecked_test_paths():
        assessments = stages["tests"].get("test_coverage", [])
        checked = {
            path
            for assessment in assessments
            if assessment["status"] != "deferred"
            for path in assessment["paths"]
        }
        deferred = {
            path
            for assessment in assessments
            if assessment["status"] == "deferred"
            for path in assessment["paths"]
        }
        return sorted((set(test_paths) - checked) | deferred)

    def merge_followup(followup):
        # Keep the initial output and model's stated limitations.
        # Recompute only the assignment coverage repaired by this pass.
        record = stages["tests"]
        assessments = record.get("test_coverage", [])
        record["coverage_before_followup"] = record["coverage"]
        record["initial_test_coverage"] = assessments
        resolved = {
            path
            for assessment in followup["test_coverage"]
            if assessment["status"] != "deferred"
            for path in assessment["paths"]
        } - {
            path
            for assessment in followup["test_coverage"]
            if assessment["status"] == "deferred"
            for path in assessment["paths"]
        }
        combined = [
            assessment
            for assessment in assessments
            if assessment["status"] != "deferred"
            or not set(assessment["paths"]) <= resolved
        ] + followup["test_coverage"]
        result = protocol.tests_discovery(
            json.dumps(
                {
                    "coverage": json.loads(record["raw_output"])["coverage"],
                    "findings": [],
                    "requires_sensitive_review": False,
                    "test_coverage": [
                        {
                            **assessment,
                            "evidence": [
                                {"citation_id": source["citation_id"]}
                                for source in assessment["evidence"]
                            ],
                        }
                        for assessment in combined
                    ],
                }
            ),
            snapshot,
            test_paths,
        )
        record["coverage"] = result["coverage"]
        record["test_coverage"] = result["test_coverage"]

    historical_research = plan["historical_research"]
    if archaeology and historical_research["mode"] != "none":
        try:
            answer = run_stage(
                "historical_context",
                with_research_inventory(
                    f"Current PR excluded from historical research: {case.source['url']}\n\n"
                    + "Historical research assignment:\n"
                    + json.dumps(historical_research)
                    + "\n\n"
                    + review
                ),
                prompt_config.audit_prompts["historical_context"],
                protocol.HISTORICAL_CONTEXT_SCHEMA,
            )
            historical_context = protocol.historical_context(
                answer,
                stages["historical_context"].get("historical_sources", {}),
                snapshot.citations,
            )
            stages["historical_context"]["coverage"] = historical_context["coverage"]
        except model.StaleReview:
            raise
        except Exception as exc:
            _record_validation_failure(stages["historical_context"], exc)
            historical_context = {
                "coverage": {
                    "status": "partial",
                    "limitations": [
                        "Historical design research did not complete; rationale is unavailable."
                    ],
                },
                "documented_rationale": [],
                "inferred_rationale": [],
                "unresolved_disagreements": [],
            }
        # Preserve exact captured passages for checking claims. Keep the model
        # input bounded; the full evidence remains in the stage trace.
        captured = []
        size = 0
        sources = stages["historical_context"].get("historical_sources", {})
        cited = {
            identifier
            for field in (
                "documented_rationale",
                "inferred_rationale",
                "unresolved_disagreements",
            )
            for item in historical_context[field]
            for identifier in item["source_ids"]
        }
        entries = list(sources.values())
        for entry in sorted(entries, key=lambda entry: entry["source_id"] not in cited):
            encoded_size = len(json.dumps(entry).encode())
            if size + encoded_size <= 64000:
                captured.append(entry)
                size += encoded_size
        historical_context["captured_sources"] = captured
        historical_context["omitted_sources"] = len(entries) - len(captured)
        if historical_context["omitted_sources"]:
            historical_context["coverage"]["status"] = "partial"
            historical_context["coverage"]["limitations"].append(
                "Some captured sources exceeded the downstream context budget; "
                "claims depending on omitted passages remain unverified."
            )
        debug["historical_context"] = historical_context
    else:
        stages["historical_context"] = {
            "model": prompt_config.models["historical_context"],
            "status": "skipped",
            "reason": (
                historical_research["reason"]
                if archaeology
                else "Archaeology was not requested."
            ),
            "historical_research": historical_research,
            "turns": [],
            "tools": [],
        }

    running = {}
    completed = set()

    def launch(executor):
        for name in DISCOVERY_ORDER:
            if name in selected and name not in running and name not in completed:
                running[name] = executor.submit(discover, name)

    # Discovery stages never see each other's output, so they share a pool.
    # Escalation only adds stages; newly selected ones start as soon as the
    # completed stage requests them. Concept opinions feed only verification.
    debug["pipeline_stage"] = "discovery"
    with ThreadPoolExecutor(max_workers=DISCOVERY_WORKERS) as executor:
        research = executor.submit(run_research)
        try:
            launch(executor)
            while running:
                wait(running.values(), return_when=FIRST_COMPLETED)
                for name in [
                    name
                    for name in DISCOVERY_ORDER
                    if name in running and running[name].done()
                ]:
                    result = running.pop(name).result()
                    completed.add(name)
                    escalate_review(name, collect(name, result))
                    if name == "tests" and (remaining := unchecked_test_paths()):
                        running["tests_followup"] = executor.submit(
                            discover, "tests_followup", remaining
                        )
                    elif (
                        name == "tests_followup"
                        and result is not None
                        and stages["tests"]["status"] == "completed"
                    ):
                        merge_followup(result)
                launch(executor)
            concept_candidate, alternatives_candidate = research.result()
        finally:
            for future in (research, *running.values()):
                future.cancel()
    for name in DISCOVERY_ORDER:
        if name != "tests_followup" and name not in completed:
            stages[name] = {
                "model": prompt_config.models[name],
                "status": "skipped",
                "turns": [],
                "tools": [],
            }
    order = {name: index for index, name in enumerate(DISCOVERY_ORDER)}
    candidates.sort(key=lambda finding: order[candidate_sources[finding["id"]]])

    def map_feedback():
        settings = prompt_config.profile.stages["feedback"]
        record = {
            "model": settings.model,
            "status": "running",
            "turns": [],
            "tools": [],
            "max_output_tokens": settings.max_output_tokens,
        }
        stages["feedback"] = record
        try:
            answer, response = runtime.audit(
                "feedback",
                prompt_config.audit_prompts["feedback"],
                json.dumps(feedback.mapping_input(feedback_packet, candidates)),
                model_name=settings.model,
                max_output_tokens=record["max_output_tokens"],
                response_schema=feedback.mapping_schema(feedback_packet, candidates),
                reasoning_effort=settings.reasoning_effort,
                debug_record=record,
                timeout=settings.timeout,
            )
            if response["status"] != "completed":
                raise protocol.InvalidReview("Feedback response was incomplete")
            record["status"] = "completed"
            record["raw_output"] = answer
            record["coverage"] = {"status": "complete", "limitations": []}
            debug["stage_outputs"]["feedback"] = answer
            return feedback.parse_feedback(answer, feedback_packet, candidates)
        except model.StaleReview:
            raise
        except Exception as exc:
            record.update(
                status="failed",
                error_type=type(exc).__name__,
            )
            if isinstance(exc, protocol.InvalidReview):
                record["validation_error"] = str(exc)
            return None

    # The challenger and the feedback mapping both read only the candidates.
    with ThreadPoolExecutor(max_workers=2) as executor:
        challenge = executor.submit(
            _challenge_candidates,
            run_stage,
            prompt_config,
            review,
            candidates,
            snapshot,
            debug,
        )
        mapping = executor.submit(map_feedback) if feedback_packet is not None else None
        challenge.result()
        if mapping is not None:
            feedback_mappings = mapping.result()

    if is_current is not None and not is_current():
        raise model.StaleReview()
    if backport_evidence is not None:
        _assess_backport(run_stage, review, backport_evidence, debug)
    if concept_only:
        stages["reconciliation"] = {"status": "skipped", "reason": routing.DRAFT_REASON}
        stages["verifier"] = {
            "status": "skipped",
            "reason": routing.DRAFT_REASON,
            "required": False,
            "decisions": [],
        }
        debug["decisions"] = []
        verified = VerifiedReview(
            [],
            {},
            *_verify_concept(
                run_stage,
                review,
                prompt_config,
                concept_candidate,
                alternatives_candidate,
                debug,
                draft=True,
            ),
        )
    else:
        verified = _verify_candidates(
            run_stage,
            review,
            prompt_config,
            candidates,
            snapshot,
            concept_candidate,
            debug,
            feedback_packet,
            feedback_mappings,
            alternatives_candidate,
        )
    _write_majors(
        run_stage, runtime, prompt_config, review, snapshot, verified.findings
    )
    findings, concept_summary = _judge_findings(
        run_stage, prompt_config, review, snapshot, verified, debug, concept_only
    )
    finding_candidates = verified.candidate_ids
    verified_alternatives = verified.alternatives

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
    debug["alternatives"] = verified_alternatives
    published = _published_findings(verified, findings, candidate_sources, stages)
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
        severity_order = {"suggestion": 0, "minor": 1, "major": 2, "critical": 3}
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
    published_by_id = {finding["id"]: finding for finding in published}
    debug["finding_attribution"] = [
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
    if usage is not None:
        debug["usage"] = usage.summary()
    debug.pop("pipeline_stage", None)
    content = render(
        findings,
        debug["coverage"]["limitations"],
        concept_summary,
        backport=debug.get("backport_assessment"),
        historical_context=historical_context,
        review_memory=debug.get("review_memory"),
        head_sha=snapshot.head_sha,
        review_tier=plan["tier"],
        verification_failed=debug["coverage"]["verification"]["status"] == "failed",
        comment_format=comment_format,
        draft=concept_only,
    )
    concept_concern = (
        verified.concept is not None
        and bool(concept_summary)
        and verified.concept["assessment"] != "worth_pursuing"
    )
    return ReviewResult(content, published, concept_concern)
