"""Shared pipeline state, stage runner, and thread-safe run coordination."""

import json
import threading
from dataclasses import dataclass, replace

from .. import (
    agy,
    dispatch,
    experiments,
    feedback,
    model,
    progress,
    protocol,
    refusals,
    research,
    routing,
    stages as stage_registry,
)
from ..errors import StaleReview

# Discovery roles never read each other's output and share a bounded pool.
# This sequence orders pooled candidates before the challenger examines them.
DISCOVERY_ORDER = (
    "script",
    "crypto",
    "independent",
    "adversarial",
    "concurrency",
    "gui",
    "state",
    "public_contract",
    "build",
    "tests",
    "tests_followup",
    "symbol_usage",
    "commit_flow",
    "design",
)
DISCOVERY_WORKERS = 6
POOLED_STAGES = frozenset({*DISCOVERY_ORDER, "archaeologist", "alternatives"})
FULL_CONTEXT_STAGES = {
    "commit_flow",
    "script",
    "crypto",
    "symbol_usage",
    "independent",
    "challenger",
    "adversarial",
    "verifier",
    "concept_verifier",
    "reconciliation",
    "backport_assessment",
    "write_verifier",
    "judge",
}


def discovery_order(profile):
    """Expand logical discovery role order into concrete stage/pass names for a profile."""
    ordered = []
    for role in DISCOVERY_ORDER:
        if role == "tests_followup":
            ordered.append("tests_followup")
        else:
            ordered.extend(profile.stage_passes(role))
    return tuple(ordered)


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
    role = stage_registry.stage_role(name)
    if role == "alternatives":
        # Blind alternatives can only inspect the comparison base.
        tools = [tool for tool in tools if tool in model.BASE_TOOLS]
    if (
        tools
        and runtime.case.backport_evidence is not None
        and role != "alternatives"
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
    original_prompt=None,
    settings_override=None,
    fallback_index=0,
    rephrased=False,
    retry_count=0,
    lock=None,
):
    debug = runtime.debug
    stages = debug["stages"]
    outputs = debug["stage_outputs"]
    role = stage_registry.stage_role(name)
    if role not in POOLED_STAGES:
        debug["pipeline_stage"] = name
    base_settings = prompt_config.profile.stages[
        {
            "tests_followup": "tests",
            "backport_assessment": "verifier",
            "concept_verifier": "verifier",
        }.get(name, name)
    ]
    settings = settings_override if settings_override is not None else base_settings
    stage_model = settings.model
    record = {"model": stage_model, "status": "running", "turns": [], "tools": []}
    if refused_attempt is not None:
        record["refused_attempt"] = refused_attempt
        record["refusal_retries"] = retry_count or 1
        if rephrased:
            record["prompt_rephrased"] = True
            record["rephrase_model"] = agy.REPHRASE_MODEL
            record["prompt"] = prompt
        if settings_override is not None:
            record["refusal_fallback"] = True
            record["refusal_fallback_backend"] = settings.backend
    if lock is not None:
        with lock:
            stages[name] = record
    else:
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
    if role == "adversarial":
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
                    role in FULL_CONTEXT_STAGES
                    or role in {"historical_context", "archaeologist", "alternatives"}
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
                **({"backend": settings.backend} if settings.backend != "http" else {}),
            )
            if response["status"] != "completed":
                raise protocol.InvalidReview("Stage response was incomplete")
        if lock is not None:
            with lock:
                outputs[name] = answer
                record["raw_output"] = answer
                record["status"] = "completed"
        else:
            outputs[name] = answer
            record["raw_output"] = answer
            record["status"] = "completed"
        if refused_attempt is not None:
            progress.emit(
                "refusal_retry_result",
                context=getattr(runtime, "log_context", None),
                stage=name,
                model=stage_model,
                outcome="completed",
                refusal_retries=retry_count or 1,
            )
        return answer
    except dispatch.BackendUnavailable as exc:
        record.update(
            backend=settings.backend,
            status="skipped",
            reason=str(exc),
        )
        raise
    except StaleReview:
        record["status"] = "stale"
        raise
    except Exception as exc:
        record["status"] = "failed"
        record["error_type"] = type(exc).__name__
        kind = refusals.failure_kind(record)
        if kind:
            record["prompt"] = prompt
        if refused_attempt is not None:
            progress.emit(
                "refusal_retry_result",
                context=getattr(runtime, "log_context", None),
                stage=name,
                model=stage_model,
                outcome="failed",
                refusal_retries=retry_count or 1,
                failure_kind=kind,
            )
        agy_executable = getattr(runtime, "agy_executable", None)
        rephrase_failed = False
        if (
            refused_attempt is None
            and settings.backend != "agy"
            and kind
            and agy_executable
        ):
            progress.emit(
                "refusal_rephrase",
                context=getattr(runtime, "log_context", None),
                stage=name,
                model=agy.REPHRASE_MODEL,
                failure_kind=kind,
                refusal_retries=retry_count + 1,
            )
            rephrased_prompt = None
            try:
                rephrased_prompt = agy.rephrase_refused_prompt(
                    agy_executable,
                    prompt,
                    stage_name=name,
                    failure_kind=kind,
                    error_message=record.get("error_message"),
                    usage=getattr(runtime, "usage", None),
                    is_current=getattr(runtime, "is_current", None),
                    is_cancelled=getattr(runtime, "is_cancelled", None),
                )
            except StaleReview:
                record["status"] = "stale"
                raise
            except Exception as rephrase_exc:
                record["rephrase_error"] = str(rephrase_exc)
                rephrase_failed = True
            if rephrased_prompt:
                if lock is not None:
                    with lock:
                        debug["refusal_retries"] = debug.get("refusal_retries", 0) + 1
                else:
                    debug["refusal_retries"] = debug.get("refusal_retries", 0) + 1
                return _run_stage(
                    runtime,
                    prompt_config,
                    plan,
                    name,
                    input_text,
                    rephrased_prompt,
                    schema,
                    tools=tools,
                    experiment_session=experiment_session,
                    check_answer=check_answer,
                    refused_attempt=record,
                    original_prompt=original_prompt or prompt,
                    settings_override=settings_override,
                    fallback_index=fallback_index,
                    rephrased=True,
                    retry_count=retry_count + 1,
                    lock=lock,
                )
        if kind and base_settings.refusal_fallbacks:
            next_fallback = None
            next_index = fallback_index
            for idx in range(fallback_index, len(base_settings.refusal_fallbacks)):
                candidate_fb = base_settings.refusal_fallbacks[idx]
                if candidate_fb["backend"] == "agy" and (
                    not agy_executable or rephrase_failed
                ):
                    continue
                if (candidate_fb["model"], candidate_fb["backend"]) == (
                    stage_model,
                    settings.backend,
                ):
                    continue
                next_fallback = candidate_fb
                next_index = idx + 1
                break
            if next_fallback is not None:
                progress.emit(
                    "refusal_fallback",
                    context=getattr(runtime, "log_context", None),
                    stage=name,
                    model=next_fallback["model"],
                    backend=next_fallback["backend"],
                    failure_kind=kind,
                    refusal_retries=retry_count + 1,
                )
                if lock is not None:
                    with lock:
                        debug["refusal_retries"] = debug.get("refusal_retries", 0) + 1
                else:
                    debug["refusal_retries"] = debug.get("refusal_retries", 0) + 1
                fallback_settings = replace(
                    base_settings,
                    model=next_fallback["model"],
                    backend=next_fallback["backend"],
                    reasoning_effort=next_fallback["reasoning_effort"],
                    max_output_tokens=next_fallback["max_output_tokens"],
                )
                return _run_stage(
                    runtime,
                    prompt_config,
                    plan,
                    name,
                    input_text,
                    original_prompt or prompt,
                    schema,
                    tools=tools,
                    experiment_session=experiment_session,
                    check_answer=check_answer,
                    refused_attempt=record,
                    original_prompt=original_prompt or prompt,
                    settings_override=fallback_settings,
                    fallback_index=next_index,
                    rephrased=False,
                    retry_count=retry_count + 1,
                    lock=lock,
                )
        if record.get("raw_output"):
            if lock is not None:
                with lock:
                    outputs[name] = record["raw_output"]
            else:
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


class PipelineRun:
    """Mutable per-review state shared across pipeline phases under a lock."""

    def __init__(
        self,
        case,
        runtime,
        prompt_config,
        routing_mode="enabled",
        blind_alternatives=True,
        archaeology=False,
        *,
        comment_format=None,
    ):
        self.case = case
        self.runtime = runtime
        self.prompt_config = prompt_config
        self.routing_mode = routing_mode
        self.blind_alternatives = blind_alternatives
        self.archaeology = archaeology
        self.comment_format = comment_format

        self.review = case.review
        self.snapshot = case.snapshot
        self.debug = runtime.debug
        self.usage = runtime.usage
        self.is_current = runtime.is_current
        self.research_evidence = case.research_evidence
        self.backport_evidence = case.backport_evidence
        self.concept_only = archaeology and (case.source or {}).get("draft") is True
        self.feedback_packet = (
            case.review_feedback
            if case.review_feedback
            and case.review_feedback.get("findings")
            and not self.concept_only
            else None
        )
        self.feedback_mappings = None
        if case.review_feedback is not None:
            self.debug["review_memory"] = feedback.reconcile(
                case.review_feedback, [], [], self.snapshot
            )
        if self.backport_evidence is not None:
            self.debug["backport_evidence"] = self.backport_evidence
            self.debug["backport_assessment"] = {
                "verdict": "Needs clarification",
                "summary": "Backport verification did not complete.",
                "evidence": [],
                "required_fixes": [],
                "limitations": ["No validated backport assessment is available."],
            }
        self.stages = self.debug.setdefault("stages", {})
        self.debug.setdefault("stage_outputs", {})
        self.candidates = []
        self.candidate_sources = self.debug.setdefault("candidate_sources", {})
        self.research_inventory = (
            research.inventory(self.research_evidence)
            if self.research_evidence is not None
            else None
        )
        self.plan = {"tier": "sensitive"}
        self.strategy = prompt_config.strategy
        self.historical_context = None
        self.notes = None
        self.selected = set()
        self.test_paths = sorted(
            path
            for path in self.snapshot.changed_paths
            if "tests" in routing.domain_audits([path], self.strategy)
        )
        self._lock = threading.Lock()

    def with_research_inventory(self, input_text):
        if self.research_inventory is None:
            return input_text
        return input_text + "\n\nFrozen research inventory:\n" + self.research_inventory

    def plan_routing(self):
        self.debug["pipeline_stage"] = "routing"
        if self.concept_only:
            self.plan = routing.draft_plan(self.prompt_config, self.debug)
            # Drafts skip code review, so the concept assessment gets the
            # research model's settings instead.
            research_stage = self.prompt_config.profile.stages["historical_context"]
            self.prompt_config = replace(
                self.prompt_config,
                profile=self.prompt_config.profile.with_stages(
                    {
                        "archaeologist": {
                            "backend": research_stage.backend,
                            "model": research_stage.model,
                            "reasoning_effort": research_stage.reasoning_effort,
                            "max_output_tokens": research_stage.max_output_tokens,
                        }
                    }
                ),
            )
        else:
            self.plan = routing.plan_review(
                self.runtime,
                self.review,
                self.snapshot,
                self.prompt_config,
                self.debug,
                self.routing_mode,
            )
        self.debug["profile_selection"] = {
            "requested": self.prompt_config.profile.name,
            "effective": self.prompt_config.profile.name,
            "reason": "Requested settings.",
        }
        self.select_profile()
        self.log_plan(
            "routing",
            mode="draft" if self.concept_only else self.routing_mode,
            strategy=self.strategy.name,
        )
        self.selected = set()
        if not self.concept_only:
            for role in ("independent", *self.plan["audits"]):
                self.selected.update(self.prompt_config.profile.stage_passes(role))
            if self.plan["tier"] == "sensitive":
                self.selected.update(
                    self.prompt_config.profile.stage_passes("adversarial")
                )

    def select_profile(self):
        if (
            "consensus" in self.plan["profiles"]
            and self.prompt_config.profile.name != "high"
        ):
            if self.prompt_config.high_profile is None:
                raise ValueError(
                    "Consensus review requires frozen high-profile settings"
                )
            self.prompt_config = replace(
                self.prompt_config, profile=self.prompt_config.high_profile
            )
            self.debug["profile_selection"].update(
                effective="high", reason="Consensus review requires high settings."
            )

    def log_plan(self, event, **fields):
        agents = set()
        if not self.concept_only:
            for role in ("independent", *self.plan["audits"]):
                agents.update(self.prompt_config.profile.stage_passes(role))
            if self.plan["tier"] == "sensitive":
                agents.update(self.prompt_config.profile.stage_passes("adversarial"))
        progress.emit(
            event,
            context=self.runtime.log_context,
            tier=self.plan["tier"],
            profile=self.prompt_config.profile.name,
            agents=sorted(agents),
            adversarial_profiles=self.plan["profiles"],
            **fields,
        )

    def snapshot_config(self):
        with self._lock:
            return self.prompt_config, self.plan

    def set_stage(self, name, record):
        with self._lock:
            self.stages[name] = record

    def run_stage(
        self,
        name,
        input_text,
        prompt,
        schema,
        *,
        tools=True,
        experiment_session=None,
        check_answer=None,
    ):
        prompt_config, plan = self.snapshot_config()
        if self.historical_context is not None and stage_registry.stage_role(name) not in {
            "historical_context",
            "alternatives",
        }:
            input_text = (
                "Historical design context and captured sources:\n"
                + json.dumps(_historical_input(self.historical_context))
                + "\n\n"
                + input_text
            )
        if self.backport_evidence is not None:
            input_text = _backport_input(input_text, self.backport_evidence)
            prompt += "\n\n" + prompt_config.audit_prompts["backport"]
        if self.concept_only and name in {"concept_verifier", "judge"}:
            prompt += "\n\n" + prompt_config.audit_prompts["draft"]
        return _run_stage(
            self.runtime,
            prompt_config,
            plan,
            name,
            input_text,
            prompt,
            schema,
            tools=tools,
            experiment_session=experiment_session,
            check_answer=check_answer,
            lock=self._lock,
        )
