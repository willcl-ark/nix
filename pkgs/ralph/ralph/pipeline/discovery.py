"""Historical context, parallel discovery pool, concept research, and challenger/feedback."""

import json
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from .. import feedback, protocol, stages as stage_registry
from ..errors import StaleReview
from ..repository import audit_developer_notes, focused_review_input
from .state import (
    ADVERSARIAL_STAGES,
    ALTERNATIVES_STAGES,
    DISCOVERY_ORDER,
    DISCOVERY_WORKERS,
    FULL_CONTEXT_STAGES,
    _record_validation_failure,
)
from .verification import _challenge_candidates


def run_historical_context(run):
    """Run historical design research before discovery when enabled."""
    historical_research = run.plan["historical_research"]
    if not (run.archaeology and historical_research["mode"] != "none"):
        run.set_stage(
            "historical_context",
            {
                "model": run.prompt_config.models["historical_context"],
                "status": "skipped",
                "reason": (
                    historical_research["reason"]
                    if run.archaeology
                    else "Archaeology was not requested."
                ),
                "historical_research": historical_research,
                "turns": [],
                "tools": [],
            },
        )
        return

    try:
        answer = run.run_stage(
            "historical_context",
            run.with_research_inventory(
                f"Current PR excluded from historical research: {run.case.source['url']}\n\n"
                + "Historical research assignment:\n"
                + json.dumps(historical_research)
                + "\n\n"
                + run.review
            ),
            run.prompt_config.audit_prompts["historical_context"],
            protocol.HISTORICAL_CONTEXT_SCHEMA,
        )
        historical_context = protocol.historical_context(
            answer,
            run.stages["historical_context"].get("historical_sources", {}),
            run.snapshot.citations,
        )
        run.stages["historical_context"]["coverage"] = historical_context["coverage"]
    except StaleReview:
        raise
    except Exception as exc:
        _record_validation_failure(run.stages["historical_context"], exc)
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
    sources = run.stages["historical_context"].get("historical_sources", {})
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
    for entry in sorted(entries, key=lambda item: item["source_id"] not in cited):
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
    run.historical_context = historical_context
    run.debug["historical_context"] = historical_context


def _developer_notes(run):
    with run._lock:
        if run.notes is None:
            run.notes = audit_developer_notes(run.snapshot)
        return run.notes


def _discover(run, name, required_test_paths=None):
    prompt_config, plan = run.snapshot_config()
    stage_settings = prompt_config.profile.stages[
        "tests" if name == "tests_followup" else name
    ]
    if stage_settings.backend == "agy" and not getattr(
        run.runtime, "agy_executable", None
    ):
        run.set_stage(
            name,
            {
                "model": stage_settings.model,
                "backend": "agy",
                "status": "skipped",
                "reason": "Antigravity CLI is not configured.",
                "turns": [],
                "tools": [],
            },
        )
        return None
    prompt_name = "tests" if name == "tests_followup" else name
    required_test_paths = (
        run.test_paths if required_test_paths is None else required_test_paths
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
        run.review
        if name in FULL_CONTEXT_STAGES
        else focused_review_input(run.review, run.snapshot, focus_name)
    )
    if name in stage_registry.DESIGN_STAGES:
        input_text += "\n\nComparison-base doc/developer-notes.md index:\n" + (
            _developer_notes(run)
        )
    if prompt_name == "tests":
        input_text += "\n\nRequired test-review paths:\n" + json.dumps(
            required_test_paths
        )
    if name == "tests_followup":
        with run._lock:
            tests_stage = run.stages.get("tests", {})
            followup_payload = {
                "paths": required_test_paths,
                "previous_test_coverage": tests_stage.get("test_coverage", []),
                "rejected_test_coverage": tests_stage.get("rejected_test_coverage", []),
                "candidates": list(run.candidates),
            }
        input_text += "\n\nTest coverage follow-up:\n" + json.dumps(followup_payload)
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
                    text, run.snapshot, required_test_paths, stage=name
                )
            return protocol.discovery(text, name, run.snapshot)

        answer = run.run_stage(
            name,
            input_text,
            prompt,
            schema,
            check_answer=protocol.discovery_checker(parse),
        )
        result = parse(answer)
        with run._lock:
            if prompt_name == "tests":
                run.stages[name]["test_coverage"] = result["test_coverage"]
                run.stages[name]["rejected_test_coverage"] = result[
                    "rejected_test_coverage"
                ]
            run.stages[name]["coverage"] = result["coverage"]
            if result["rejected_findings"]:
                run.stages[name]["rejected_findings"] = result["rejected_findings"]
        return result
    except StaleReview:
        raise
    except Exception as exc:
        with run._lock:
            _record_validation_failure(run.stages[name], exc)
        return None


def _run_archaeologist(run):
    prompt_config, _ = run.snapshot_config()
    stage_settings = prompt_config.profile.stages["archaeologist"]
    if stage_settings.backend == "agy" and not getattr(
        run.runtime, "agy_executable", None
    ):
        reason = "Antigravity CLI is not configured."
        with run._lock:
            run.stages["archaeologist"] = {
                "model": stage_settings.model,
                "backend": "agy",
                "status": "skipped",
                "reason": reason,
                "turns": [],
                "tools": [],
            }
            run.debug["concept_assessment"] = {"status": "skipped", "reason": reason}
        return None
    prompt = prompt_config.audit_prompts["archaeologist"]
    input_text = (
        f"Current PR: {run.case.source['url']}\n"
        f"Changed paths: {json.dumps(sorted(run.snapshot.changed_paths))}\n\n"
        f"{run.review}"
    )
    try:
        answer = run.run_stage(
            "archaeologist",
            input_text,
            prompt,
            protocol.ARCHAEOLOGY_SCHEMA,
            check_answer=lambda text: protocol.parse_problems(
                protocol.archaeology, text
            ),
        )
        result = protocol.archaeology(answer)
        with run._lock:
            run.stages["archaeologist"]["coverage"] = result["coverage"]
            run.debug["concept_assessment"] = {
                "status": "candidate",
                "stage": "archaeologist",
                "candidate": result["assessment"],
                "coverage": result["coverage"],
            }
        return result["assessment"]
    except StaleReview:
        raise
    except Exception as exc:
        with run._lock:
            _record_validation_failure(run.stages["archaeologist"], exc)
            run.debug["concept_assessment"] = {
                "status": "failed",
                "error_type": type(exc).__name__,
            }
        return None


def _run_research(run):
    prompt_config, _ = run.snapshot_config()
    concept = None
    if run.archaeology:
        concept = _run_archaeologist(run)
    else:
        reason = "Archaeology was not requested."
        with run._lock:
            run.debug["concept_assessment"] = {"status": "skipped", "reason": reason}
            for name in ("archaeologist", *ALTERNATIVES_STAGES):
                run.stages[name] = {
                    "model": prompt_config.models[name],
                    "status": "skipped",
                    "reason": reason,
                    "turns": [],
                    "tools": [],
                }
    if run.backport_evidence is not None:
        with run._lock:
            for name in ALTERNATIVES_STAGES:
                run.stages[name] = {
                    "model": prompt_config.models[name],
                    "status": "skipped",
                    "reason": "Backport review focuses on fidelity and release suitability.",
                    "turns": [],
                    "tools": [],
                }
    elif run.blind_alternatives and concept is not None:
        # Only the goal and baseline cross this boundary, never the PR solution
        # or discussion. The tools expose only the pinned comparison-base tree.
        alternative_input = json.dumps(
            {key: concept[key] for key in ("problem", "goal", "baseline")}
        )

        def run_alternative_stage(name):
            current_config, _ = run.snapshot_config()
            stage_settings = current_config.profile.stages[name]
            if stage_settings.backend == "agy" and not getattr(
                run.runtime, "agy_executable", None
            ):
                run.set_stage(
                    name,
                    {
                        "model": stage_settings.model,
                        "backend": "agy",
                        "status": "skipped",
                        "reason": "Antigravity CLI is not configured.",
                        "turns": [],
                        "tools": [],
                    },
                )
                return None
            try:
                answer = run.run_stage(
                    name,
                    alternative_input,
                    current_config.audit_prompts[name],
                    protocol.ALTERNATIVES_SCHEMA,
                )
                result = protocol.blind_alternatives(answer)
                with run._lock:
                    run.stages[name]["coverage"] = result["coverage"]
                return result["alternatives"]
            except StaleReview:
                raise
            except Exception as exc:
                with run._lock:
                    record = run.stages[name]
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
    elif run.blind_alternatives and run.archaeology:
        with run._lock:
            for name in ALTERNATIVES_STAGES:
                run.stages[name] = {
                    "model": prompt_config.models[name],
                    "status": "skipped",
                    "reason": "No valid problem and baseline from concept review.",
                    "turns": [],
                    "tools": [],
                }
    return concept, None


def _collect(run, name, result):
    if result is None:
        return False
    run.candidates.extend(result["findings"])
    run.candidate_sources.update(
        {finding["id"]: name for finding in result["findings"]}
    )
    return result["requires_sensitive_review"]


def _escalate_review(run, name, requested):
    with run._lock:
        if not requested or run.plan["tier"] == "sensitive":
            return
        if name in {"script", "crypto", "independent"}:
            run.selected.update(
                audit
                for audit in run.strategy.audits
                if audit not in {"script", "crypto"}
            )
            profiles = list(run.strategy.adversarial_profiles)
            evidence = "Overview requested sensitive review"
        else:
            run.selected.update(("state", "concurrency"))
            profiles = run.plan["profiles"] or list(run.strategy.adversarial_profiles)
            evidence = f"{name} requested sensitive review"
            run.debug["routing"]["escalated_by"] = name
        run.selected.update(ADVERSARIAL_STAGES)
        if "design" in run.selected:
            run.selected.add("design_agy")
        run.plan = {
            **run.plan,
            "tier": "sensitive",
            "audits": [audit for audit in run.strategy.audits if audit in run.selected],
            "profiles": profiles,
            "evidence": run.plan["evidence"] + [evidence],
        }
        run.debug["routing"]["selected"] = run.plan
        run.select_profile()
        run.log_plan("escalation", source=name)


def _unchecked_test_paths(run):
    assessments = run.stages["tests"].get("test_coverage", [])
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
    return sorted((set(run.test_paths) - checked) | deferred)


def _merge_followup(run, followup):
    # Keep the initial output and model's stated limitations.
    # Recompute only the assignment coverage repaired by this pass.
    record = run.stages["tests"]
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
        run.snapshot,
        run.test_paths,
    )
    record["coverage"] = result["coverage"]
    record["test_coverage"] = result["test_coverage"]


def run_discovery_phase(run):
    """Execute discovery stages and concept research in parallel, then sort candidates."""
    running = {}
    completed = set()

    def launch(executor):
        for name in DISCOVERY_ORDER:
            if name in run.selected and name not in running and name not in completed:
                running[name] = executor.submit(_discover, run, name)

    # Discovery stages never see each other's output, so they share a pool.
    # Escalation only adds stages; newly selected ones start as soon as the
    # completed stage requests them. Concept opinions feed only verification.
    run.debug["pipeline_stage"] = "discovery"
    with ThreadPoolExecutor(max_workers=DISCOVERY_WORKERS) as executor:
        research_future = executor.submit(_run_research, run)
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
                    _escalate_review(run, name, _collect(run, name, result))
                    if name == "tests" and (remaining := _unchecked_test_paths(run)):
                        running["tests_followup"] = executor.submit(
                            _discover, run, "tests_followup", remaining
                        )
                    elif (
                        name == "tests_followup"
                        and result is not None
                        and run.stages["tests"]["status"] == "completed"
                    ):
                        _merge_followup(run, result)
                launch(executor)
            concept_candidate, alternatives_candidate = research_future.result()
        finally:
            for future in (research_future, *running.values()):
                future.cancel()
    for name in DISCOVERY_ORDER:
        if name != "tests_followup" and name not in completed:
            run.stages[name] = {
                "model": run.prompt_config.models[name],
                "status": "skipped",
                "turns": [],
                "tools": [],
            }
    order = {name: index for index, name in enumerate(DISCOVERY_ORDER)}
    run.candidates.sort(key=lambda finding: order[run.candidate_sources[finding["id"]]])
    return concept_candidate, alternatives_candidate


def _map_feedback(run):
    settings = run.prompt_config.profile.stages["feedback"]
    record = {
        "model": settings.model,
        "status": "running",
        "turns": [],
        "tools": [],
        "max_output_tokens": settings.max_output_tokens,
    }
    run.set_stage("feedback", record)
    try:
        answer, response = run.runtime.audit(
            "feedback",
            run.prompt_config.audit_prompts["feedback"],
            json.dumps(feedback.mapping_input(run.feedback_packet, run.candidates)),
            model_name=settings.model,
            max_output_tokens=record["max_output_tokens"],
            response_schema=feedback.mapping_schema(
                run.feedback_packet, run.candidates
            ),
            reasoning_effort=settings.reasoning_effort,
            debug_record=record,
            timeout=settings.timeout,
        )
        if response["status"] != "completed":
            raise protocol.InvalidReview("Feedback response was incomplete")
        with run._lock:
            record["status"] = "completed"
            record["raw_output"] = answer
            record["coverage"] = {"status": "complete", "limitations": []}
            run.debug["stage_outputs"]["feedback"] = answer
        return feedback.parse_feedback(answer, run.feedback_packet, run.candidates)
    except StaleReview:
        raise
    except Exception as exc:
        with run._lock:
            record.update(status="failed", error_type=type(exc).__name__)
            if isinstance(exc, protocol.InvalidReview):
                record["validation_error"] = str(exc)
        return None


def run_challenge_and_feedback(run):
    """Run candidate challenger and historical feedback mapping in parallel."""
    with ThreadPoolExecutor(max_workers=2) as executor:
        challenge = executor.submit(
            _challenge_candidates,
            run.run_stage,
            run.prompt_config,
            run.review,
            run.candidates,
            run.snapshot,
            run.debug,
        )
        mapping = (
            executor.submit(_map_feedback, run)
            if run.feedback_packet is not None
            else None
        )
        challenge.result()
        if mapping is not None:
            run.feedback_mappings = mapping.result()
