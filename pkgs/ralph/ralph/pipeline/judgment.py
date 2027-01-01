"""Judge findings, reconcile published review memory, and render the final review."""

import json

from ..final_comment import render_report as render

from .. import coverage, protocol
from ..errors import StaleReview
from .state import ReviewResult, _record_validation_failure
from .verification import EXPERIMENT_EVIDENCE_CHARS, _experiment_evidence

MAX_JUDGE_INPUT_BYTES = 180_000
_CONTEXT_LIMIT_MARKERS = (
    "context window",
    "context_length_exceeded",
    "maximum context length",
    "too many tokens",
    "prompt is too long",
    "input is too long",
)


def _judge_review_header(review, snapshot):
    """Strip the inline PR patch for judge; judge inspects decisive source via tools."""
    header, sep, _patch = review.partition("\nPatch:\n")
    if not sep:
        if review.startswith("Patch:\n"):
            header = ""
        else:
            return review
    changed = "\n".join(sorted(getattr(snapshot, "changed_paths", ())))
    note = (
        "Inline patch omitted for judgment. Use read_diff, read_file, "
        "read_base_file, read_pr_commit, and read_pr_commit_file to inspect "
        "decisive source."
    )
    if changed:
        note += f"\nChanged files:\n{changed}"
    return f"{header}\n\n{note}" if header else note


def _is_context_length_error(exc, record):
    messages = [str(exc)]
    exc_error = getattr(exc, "error", None)
    if isinstance(exc_error, dict):
        messages.extend(
            str(exc_error[key])
            for key in ("code", "type", "message")
            if exc_error.get(key)
        )
    if isinstance(record, dict):
        for key in ("error_message", "error_detail"):
            if record.get(key):
                messages.append(str(record[key]))
        rec_error = record.get("error")
        if isinstance(rec_error, dict):
            messages.extend(
                str(rec_error[key])
                for key in ("code", "type", "message")
                if rec_error.get(key)
            )
        for turn in record.get("turns") or []:
            if isinstance(turn, dict):
                if turn.get("error_message"):
                    messages.append(str(turn["error_message"]))
                turn_error = turn.get("error")
                if isinstance(turn_error, dict):
                    messages.extend(
                        str(turn_error[key])
                        for key in ("code", "type", "message")
                        if turn_error.get(key)
                    )
    combined = " ".join(messages).casefold()
    return any(marker in combined for marker in _CONTEXT_LIMIT_MARKERS)


def _judge_input_text(
    review_header,
    batch_findings,
    candidate_ids,
    batch_concept,
    debug,
    *,
    max_experiment_chars=EXPERIMENT_EVIDENCE_CHARS,
):
    stages = debug["stages"]
    finding_ids = {finding["id"] for finding in batch_findings}
    relevant_candidates = {
        candidate_id
        for finding_id in finding_ids
        for candidate_id in candidate_ids.get(finding_id, ())
    }
    filtered_candidates = {
        finding_id: candidate_ids[finding_id]
        for finding_id in candidate_ids
        if finding_id in finding_ids
    }
    challenges = [
        challenge
        for challenge in debug.get("challenges", [])
        if challenge.get("candidate_id") in relevant_candidates
    ]
    verification = [
        {key: value for key, value in decision.items() if key != "finding"}
        for decision in stages["verifier"]["decisions"]
        if any(
            candidate_id in relevant_candidates
            for candidate_id in decision.get("candidate_ids", ())
        )
    ]
    payload = {
        "findings": batch_findings,
        "finding_candidates": filtered_candidates,
        "concept_assessment": batch_concept,
        "challenges": challenges,
        "verification": verification,
        "experiment_evidence": _experiment_evidence(
            stages["write_verifier"],
            finding_ids=finding_ids,
            max_chars=max_experiment_chars,
        ),
        "inspection_gaps": [
            issue
            for issue in coverage.summarize(debug)["issues"]
            if issue["category"] == "inspection"
        ],
    }
    return review_header + "\n\nJudgment input:\n" + json.dumps(payload)


def _pack_judge_batches(review_header, verified, debug, max_bytes=MAX_JUDGE_INPUT_BYTES):
    """Split verified findings into batches that fit within max_bytes."""
    batches = []
    current = []
    for finding in verified.findings:
        trial = [*current, finding]
        trial_concept = verified.concept if not batches else None
        text = _judge_input_text(
            review_header, trial, verified.candidate_ids, trial_concept, debug
        )
        if current and len(text.encode()) > max_bytes:
            batches.append((current, verified.concept if not batches else None))
            current = [finding]
        else:
            current = trial
    if current:
        batches.append((current, verified.concept if not batches else None))
    elif verified.concept is not None:
        batches.append(([], verified.concept))
    return batches


def _unresolved_batch(batch_findings, batch_concept, reason):
    decisions = [
        {
            "finding_id": finding["id"],
            "disposition": "unresolved",
            "reason": reason,
        }
        for finding in batch_findings
    ]
    concept = (
        {
            "disposition": "unresolved",
            "reason": "Concept publication withheld because judging did not complete.",
        }
        if batch_concept is not None
        else None
    )
    return decisions, concept


def _run_judge_batches(
    run_stage,
    prompt_config,
    review_header,
    snapshot,
    verified,
    debug,
    batches,
    *,
    draft=False,
):
    stages = debug["stages"]
    queue = list(batches)
    all_decisions = []
    all_findings = []
    final_concept = None
    final_concept_summary = None
    limitations = []
    validation_errors = []
    batch_records = []
    all_turns = []
    all_tools = []
    any_partial = False
    any_completed = False
    last_model = prompt_config.models["judge"]

    while queue:
        batch_findings, batch_concept = queue.pop(0)
        batch_input = _judge_input_text(
            review_header,
            batch_findings,
            verified.candidate_ids,
            batch_concept,
            debug,
        )
        try:
            answer = run_stage(
                "judge",
                batch_input,
                prompt_config.audit_prompts["judge"],
                protocol.JUDGE_SCHEMA,
            )
            record = dict(stages["judge"])
            result, published, concept_summary = protocol.judgment(
                answer, batch_findings, batch_concept, snapshot, draft=draft
            )
            record.update(result)
            batch_records.append(record)
            last_model = record.get("model", last_model)
            all_turns.extend(record.get("turns") or [])
            all_tools.extend(record.get("tools") or [])
            all_decisions.extend(result["decisions"])
            all_findings.extend(published)
            if batch_concept is not None:
                final_concept = result["concept"]
                final_concept_summary = concept_summary
            limitations.extend(result["coverage"].get("limitations") or [])
            validation_errors.extend(result.get("validation_errors") or [])
            if result["coverage"].get("status") != "complete":
                any_partial = True
            any_completed = True
        except StaleReview:
            raise
        except Exception as exc:
            record = dict(stages.get("judge") or {})
            if _is_context_length_error(exc, record) and len(batch_findings) > 1:
                mid = len(batch_findings) // 2
                queue.insert(0, (batch_findings[mid:], None))
                queue.insert(0, (batch_findings[:mid], batch_concept))
                continue
            _record_validation_failure(stages["judge"], exc)
            record = dict(stages["judge"])
            batch_records.append(record)
            last_model = record.get("model", last_model)
            all_turns.extend(record.get("turns") or [])
            all_tools.extend(record.get("tools") or [])
            any_partial = True
            limitations.append(
                f"Judge batch failed ({type(exc).__name__}); affected findings withheld."
            )
            unresolved_decisions, unresolved_concept = _unresolved_batch(
                batch_findings,
                batch_concept,
                "Publication withheld because judging did not complete.",
            )
            all_decisions.extend(unresolved_decisions)
            if batch_concept is not None:
                final_concept = unresolved_concept

    merged_record = {
        "model": last_model,
        "status": "completed" if any_completed else "failed",
        "turns": all_turns,
        "tools": all_tools,
        "batches": batch_records,
        "decisions": all_decisions,
        "concept": final_concept,
        "coverage": {
            "status": "partial" if any_partial or limitations else "complete",
            "limitations": list(dict.fromkeys(limitations)),
        },
        "validation_errors": validation_errors,
    }
    stages["judge"] = merged_record
    return all_decisions, all_findings, final_concept, final_concept_summary


def _judge_findings(
    run_stage, prompt_config, review, snapshot, verified, debug, draft=False
):
    stages = debug["stages"]
    findings = []
    concept_summary = None
    decisions = []
    concept = None
    if verified.findings or verified.concept is not None:
        review_header = _judge_review_header(review, snapshot)
        input_text = _judge_input_text(
            review_header,
            verified.findings,
            verified.candidate_ids,
            verified.concept,
            debug,
        )
        if (
            len(verified.findings) > 1
            and len(input_text.encode()) > MAX_JUDGE_INPUT_BYTES
        ):
            batches = _pack_judge_batches(
                review_header, verified, debug, max_bytes=MAX_JUDGE_INPUT_BYTES
            )
            decisions, findings, concept, concept_summary = _run_judge_batches(
                run_stage,
                prompt_config,
                review_header,
                snapshot,
                verified,
                debug,
                batches,
                draft=draft,
            )
        else:
            try:
                answer = run_stage(
                    "judge",
                    input_text,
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
                if (
                    _is_context_length_error(exc, stages.get("judge"))
                    and len(verified.findings) > 1
                ):
                    mid = len(verified.findings) // 2
                    batches = [
                        (verified.findings[:mid], verified.concept),
                        (verified.findings[mid:], None),
                    ]
                    decisions, findings, concept, concept_summary = _run_judge_batches(
                        run_stage,
                        prompt_config,
                        review_header,
                        snapshot,
                        verified,
                        debug,
                        batches,
                        draft=draft,
                    )
                else:
                    _record_validation_failure(stages["judge"], exc)
                    decisions, concept = _unresolved_batch(
                        verified.findings,
                        verified.concept,
                        "Publication withheld because judging did not complete.",
                    )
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
