"""OpenAI response requests and bounded model tool calls."""

import hashlib
import http.client
import json
import re
import subprocess
import time
import urllib.error
import uuid
from email.utils import parsedate_to_datetime

from . import claude, progress, refusals, transport
from .errors import StaleReview as StaleReview
from .tools import (
    ARCHAEOLOGY_TOOLS as ARCHAEOLOGY_TOOLS,
    BACKPORT_TOOLS as BACKPORT_TOOLS,
    BASE_TOOLS as BASE_TOOLS,
    BKB_TOOLS as BKB_TOOLS,
    FOCUSED_TOOLS as FOCUSED_TOOLS,
    LIVE_RESEARCH_TOOL_NAMES as LIVE_RESEARCH_TOOL_NAMES,
    PR_COMMIT_FILE_TOOL as PR_COMMIT_FILE_TOOL,
    PR_COMMIT_TOOL as PR_COMMIT_TOOL,
    PR_DISCUSSION_TOOLS as PR_DISCUSSION_TOOLS,
    TOOL_SETS as TOOL_SETS,
    TOOLS as TOOLS,
    VERIFIER_TOOLS as VERIFIER_TOOLS,
    WEB_SEARCH_TOOL as WEB_SEARCH_TOOL,
    WEB_SEARCH_TOOL_TYPES as WEB_SEARCH_TOOL_TYPES,
    ToolDispatcher,
    available_tools as available_tools,
)
from .usage import web_search_calls

MAX_TOOL_CALLS = 48
MAX_OUTPUT_TOKENS = 6_000
MAX_AUDIT_OUTPUT_TOKENS = 4_000
MAX_AUDIT_OUTPUT_BYTES = 4_000
MAX_COLLATOR_OUTPUT_BYTES = 10_000
MAX_CONTEXT_CALLS = 8
MAX_HISTORY_CALLS = 8
MAX_WEB_SEARCH_CALLS_PER_RESPONSE = 2
REJECTED_HTTP_STATUSES = {400, 401, 403, 404, 429}
MAX_REQUEST_ATTEMPTS = 3
MAX_RETRY_DELAY_SECONDS = 600


def provider_for_model(model_name):
    """Select the wire-format provider for an HTTP model."""
    return (
        "claude_messages"
        if isinstance(model_name, str) and model_name.startswith("claude-")
        else "openai_responses"
    )


def _request_payload(data, provider=None):
    selected = provider or provider_for_model(data.get("model", ""))
    if selected == "claude_messages":
        return json.dumps(claude.request(data)).encode()
    # Codex rejects this field; keep it out of provider requests.
    payload = {k: v for k, v in data.items() if k != "max_tool_calls"}
    payload["stream"] = True
    return json.dumps(payload).encode()


def _provider_error_message(error, api_key):
    # Only retain the provider's diagnostic field, never an arbitrary response
    # body, which may contain a proxy page or an echoed request.
    try:
        with error:
            body = json.loads(error.read(8192))
    except (OSError, ValueError, http.client.HTTPException):
        return None
    if isinstance(body, dict):
        detail = body.get("error", body.get("detail"))
        error.failure_kind = refusals.failure_kind(
            {"error": detail} if isinstance(detail, dict) else {"error_message": detail}
        )
    return _provider_error_detail(body, api_key)


def _provider_error_detail(body, api_key):
    if not isinstance(body, dict):
        return None
    detail = body.get("error", body.get("detail"))
    if isinstance(detail, dict):
        detail = detail.get("message")
    if not isinstance(detail, str):
        return None
    return _safe_error_message(detail, api_key)


def _safe_error_message(detail, api_key=None):
    if api_key:
        detail = detail.replace(api_key, "[redacted]")
    detail = re.sub(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@", r"\1[redacted]@", detail)
    detail = re.sub(r"(?i)\bbearer\s+\S+", "Bearer [redacted]", detail)
    detail = re.sub(r"\bsk-[A-Za-z0-9_-]+", "[redacted]", detail)
    detail = re.sub(
        r"(?i)\b(api[_-]?key|(?:access[_-]|refresh[_-])?token|password|secret)"
        r"""["']?\s*[:=]\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;]+)""",
        r"\1=[redacted]",
        detail,
    )
    return " ".join(detail.split())[:500]


_TRANSPORT_ERRORS = (
    urllib.error.URLError,
    TimeoutError,
    ConnectionError,
    http.client.HTTPException,
)


def _wait_retry(delay, is_cancelled):
    if is_cancelled is None:
        time.sleep(delay)
        return
    retry_at = time.monotonic() + delay
    while True:
        if is_cancelled():
            raise StaleReview("review cancelled during retry wait")
        remaining = retry_at - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.1, remaining))


def request_response(
    api_key,
    data,
    stage_name,
    on_response=None,
    usage=None,
    is_current=None,
    api_base="https://api.openai.com/v1",
    timeout=1800,
    on_retry_failure=None,
    deadline=None,
    is_cancelled=None,
):
    provider = provider_for_model(data.get("model", ""))
    payload = _request_payload(data, provider=provider)
    endpoint = "messages" if provider == "claude_messages" else "responses"
    url = f"{api_base.rstrip('/')}/{endpoint}"
    call_id = str(uuid.uuid4())
    for attempt in range(MAX_REQUEST_ATTEMPTS):
        if is_cancelled is not None and is_cancelled():
            raise StaleReview("review cancelled before model request")
        if is_current is not None and not is_current():
            raise StaleReview("review head changed before model request")
        request_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("write-verifier stage deadline expired")
            request_timeout = min(timeout, remaining)
        token = (
            usage.start(stage_name, data, call_id=call_id)
            if usage is not None
            else None
        )
        attempt_started = time.monotonic()
        try:
            try:
                result = transport.request(
                    url, payload, api_key, request_timeout, is_cancelled=is_cancelled
                )
            except transport.RequestCancelled as exc:
                raise StaleReview("review cancelled during model request") from exc
            if not isinstance(result, dict):
                raise ValueError("OpenAI response was not a JSON object")
        except Exception as exc:
            http_error = isinstance(exc, urllib.error.HTTPError)
            if usage is not None:
                usage.fail(
                    token,
                    usage_unknown=not (
                        http_error and exc.code in REJECTED_HTTP_STATUSES
                    ),
                    http_status=exc.code if http_error else None,
                )
            exc.request_elapsed_seconds = round(time.monotonic() - attempt_started, 2)
            if http_error:
                exc.provider_error_message = _provider_error_message(exc, api_key)
                retryable = exc.code == 429 or 500 <= exc.code < 600
            elif isinstance(exc, transport.StreamError):
                exc.provider_error_message = _provider_error_detail(
                    {"error": exc.error}, api_key
                )
                exc.failure_kind = refusals.failure_kind({"error": exc.error})
                retryable = exc.retryable
            else:
                retryable = isinstance(exc, _TRANSPORT_ERRORS)
                if retryable and str(exc).strip():
                    exc.provider_error_message = _safe_error_message(str(exc), api_key)
            if (
                getattr(exc, "failure_kind", None)
                or not retryable
                or attempt + 1 == MAX_REQUEST_ATTEMPTS
            ):
                raise
            delay = attempt + 1
            if http_error or isinstance(exc, transport.StreamError):
                try:
                    retry_after = (
                        exc.headers.get("Retry-After")
                        if http_error
                        else exc.retry_after
                    )
                    try:
                        provider_delay = int(retry_after)
                    except ValueError:
                        provider_delay = (
                            parsedate_to_datetime(retry_after).timestamp() - time.time()
                        )
                    delay = max(delay, provider_delay)
                except (TypeError, ValueError, AttributeError, OverflowError):
                    pass
            # Stop rather than retry before the provider permits it.
            if delay > MAX_RETRY_DELAY_SECONDS:
                raise
            if deadline is not None and delay >= deadline - time.monotonic():
                raise TimeoutError("retry wait exceeds stage deadline") from exc
            failure = request_failure_record(data, exc)
            failure.update(retry=True, retry_delay_seconds=delay)
            progress.emit(
                "request_retry",
                stage=stage_name,
                request_attempt=attempt + 1,
                delay_seconds=delay,
                error_type=type(exc).__name__,
                http_status=exc.code if http_error else None,
            )
            if on_retry_failure is not None:
                on_retry_failure(failure)
            _wait_retry(delay, is_cancelled)
        else:
            elapsed = round(time.monotonic() - attempt_started, 2)
            if usage is not None:
                usage.complete(token, result)
            if on_response is not None:
                on_response(stage_name, payload, result)
            incomplete_reason = (result.get("incomplete_details") or {}).get("reason")
            if (
                result.get("status") == "incomplete"
                and incomplete_reason == "schema_enforcement_failed"
                and attempt + 1 < MAX_REQUEST_ATTEMPTS
            ):
                delay = attempt + 1
                if deadline is not None and delay >= deadline - time.monotonic():
                    break
                failure = response_record(result, payload, elapsed)
                failure.update(
                    incomplete_reason=incomplete_reason,
                    retry=True,
                    retry_delay_seconds=delay,
                )
                progress.emit(
                    "request_retry",
                    stage=stage_name,
                    request_attempt=attempt + 1,
                    delay_seconds=delay,
                    error_type=incomplete_reason,
                    http_status=None,
                )
                if on_retry_failure is not None:
                    on_retry_failure(failure)
                _wait_retry(delay, is_cancelled)
                continue
            break
    kind = refusals.failure_kind(result)
    if kind:
        result = {
            **result,
            "status": "failed",
            "failure_kind": kind,
            "error_message": _provider_error_detail(result, api_key)
            or refusals.description(kind),
        }
    return result, payload, elapsed


def response_record(result, payload, elapsed):
    usage = result.get("usage") or {}
    details = usage.get("input_tokens_details") or {}
    cache_write_tokens = details.get("cache_write_tokens")
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    return {
        "model": result.get("model"),
        "response_id": result.get("id"),
        "status": result.get("status"),
        "error": result.get("error"),
        **{
            key: result[key]
            for key in ("failure_kind", "error_message")
            if key in result
        },
        "request_bytes": len(payload),
        "request_sha256": hashlib.sha256(payload).hexdigest(),
        "response_output_sha256": hashlib.sha256(
            json.dumps(result.get("output", [])).encode()
        ).hexdigest(),
        "elapsed_seconds": elapsed,
        "input_tokens": input_tokens,
        "cached_tokens": details.get("cached_tokens"),
        "cache_write_tokens": cache_write_tokens,
        "output_tokens": output_tokens,
        "usage_known": input_tokens is not None and output_tokens is not None,
        "usage_complete": (
            input_tokens is not None
            and output_tokens is not None
            and cache_write_tokens is not None
            and details.get("cached_tokens") is not None
            and (usage.get("output_tokens_details") or {}).get("reasoning_tokens")
            is not None
        ),
        "web_search_calls": web_search_calls(result),
        "reasoning_tokens": (usage.get("output_tokens_details") or {}).get(
            "reasoning_tokens"
        ),
    }


def request_failure_record(data, error):
    payload = _request_payload(data)
    record = {
        "model": data.get("model"),
        "response_id": None,
        "status": "failed",
        "request_bytes": len(payload),
        "request_sha256": hashlib.sha256(payload).hexdigest(),
        "response_output_sha256": None,
        "elapsed_seconds": getattr(error, "request_elapsed_seconds", None),
        "input_tokens": None,
        "cached_tokens": None,
        "cache_write_tokens": None,
        "output_tokens": None,
        "usage_known": False,
        "usage_complete": False,
        "reasoning_tokens": None,
        "error": type(error).__name__,
    }
    if isinstance(error, urllib.error.HTTPError):
        record["http_status"] = error.code
    message = getattr(error, "provider_error_message", None)
    if isinstance(error, subprocess.CalledProcessError):
        stderr = error.stderr or "No stderr captured."
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        message = _safe_error_message(
            f"Subprocess failed with exit status {error.returncode}: {stderr}"
        )
    elif (
        message is None
        and isinstance(error, _TRANSPORT_ERRORS)
        and not isinstance(error, urllib.error.HTTPError)
        and str(error).strip()
    ):
        message = _safe_error_message(str(error))
    if message:
        record["error_message"] = message
    kind = getattr(error, "failure_kind", None)
    if kind:
        record["failure_kind"] = kind
    return record


def _stage_record(debug, name, model):
    debug.setdefault("name", name)
    debug.setdefault("model", model)
    debug.setdefault("status", "pending")
    debug.setdefault("turns", [])
    debug.setdefault("tools", [])
    debug.setdefault("raw_output", "")
    return debug


def output_text(output):
    return "\n".join(
        part["text"]
        for item in output
        if item.get("type") == "message"
        for part in item.get("content", [])
        if part.get("type") == "output_text"
    )


def hosted_search_outputs(result):
    return [
        item
        for item in result.get("output", [])
        if isinstance(item, dict) and item.get("type") == "web_search_call"
    ]


def _limit_metrics(**limits):
    return {
        name: {
            "limit": limit,
            "used": None if name == "output_tokens" else 0,
            "hit": None if name == "web_search_calls_per_response" else False,
        }
        for name, limit in limits.items()
    }


def _calls_left(limits):
    labels = {
        "tool_calls": "tool calls",
        "context_calls": "discussion lookups",
        "history_calls": "history lookups",
    }
    counts = ", ".join(
        f"{max(0, limits[name]['limit'] - limits[name]['used'])} of "
        f"{limits[name]['limit']} {label}"
        for name, label in labels.items()
        if name in limits
    )
    return f"[Inspection limit: {counts} left]"


def _record_response_limits(limits, result):
    output = limits["output_tokens"]
    used = (result.get("usage") or {}).get("output_tokens")
    if type(used) is int and used >= 0:
        output["used"] = max(output["used"] or 0, used)
    if (
        result.get("status") == "incomplete"
        and (result.get("incomplete_details") or {}).get("reason")
        == "max_output_tokens"
    ):
        output["hit"] = True
    hosted_calls = len(hosted_search_outputs(result))
    if "web_search_calls_per_response" in limits:
        web = limits["web_search_calls_per_response"]
        web["used"] = max(web["used"], hosted_calls)
    if "tool_calls" in limits:
        limits["tool_calls"]["used"] += hosted_calls


def run_audit(
    api_key,
    name,
    prompt,
    review,
    *,
    model_name,
    max_output_tokens,
    on_response=None,
    usage=None,
    response_schema=None,
    reasoning_effort="low",
    is_current=None,
    is_cancelled=None,
    debug=None,
    api_base="https://api.openai.com/v1",
    timeout=1800,
):
    model = model_name
    limits = _limit_metrics(output_tokens=max_output_tokens)
    if debug is not None:
        debug.update(limits=limits)
    data = {
        "model": model,
        "store": False,
        "reasoning": {"effort": reasoning_effort},
        "instructions": prompt,
        "input": [{"role": "user", "content": review}],
        "max_output_tokens": max_output_tokens,
    }
    if response_schema is not None:
        data["text"] = {
            "format": {
                "type": "json_schema",
                "name": name,
                "strict": True,
                "schema": response_schema,
            }
        }
    try:
        result, payload, elapsed = request_response(
            api_key,
            data,
            name,
            on_response,
            usage,
            is_current,
            is_cancelled=is_cancelled,
            api_base=api_base,
            timeout=timeout,
            on_retry_failure=(
                lambda failure: _stage_record(debug, name, model)["turns"].append(
                    failure
                )
            )
            if debug is not None
            else None,
        )
    except StaleReview:
        if debug is not None:
            debug.update(status="stale", error="StaleReview")
        raise
    except Exception as exc:
        failure = request_failure_record(data, exc)
        if debug is not None:
            stage = _stage_record(debug, name, model)
            stage["status"] = "failed"
            stage["error"] = failure["error"]
            stage.update(
                {
                    key: failure[key]
                    for key in ("http_status", "error_message", "failure_kind")
                    if key in failure
                }
            )
            stage["turns"].append(failure)
        raise
    _record_response_limits(limits, result)
    answer = output_text(result.get("output", []))
    status = result.get("status")
    record = {
        "name": name,
        "model": model,
        "status": status,
        "incomplete_reason": (result.get("incomplete_details") or {}).get("reason"),
        **response_record(result, payload, elapsed),
        "raw_output": answer,
        "output_truncated": False,
        "limits": limits,
    }
    if debug is not None:
        stage = _stage_record(debug, name, model)
        stage.update(
            {
                "status": status,
                "raw_output": answer,
                "incomplete_reason": record["incomplete_reason"],
            }
        )
        stage.update(
            {
                key: record[key]
                for key in ("failure_kind", "error_message")
                if key in record
            }
        )
        stage["turns"].append(record.copy())
    if status != "completed" or not answer.strip():
        if status == "completed":
            record["status"] = "empty"
            record["error"] = "empty response"
            if debug is not None:
                stage["status"] = "empty"
        return answer, record
    return answer, record


def _correct_answer(
    text,
    check_answer,
    data,
    output,
    record,
    *,
    request,
    timeout,
):
    """Ask once for a corrected answer; keep the original unless it improves."""
    problems = check_answer(text)
    if not problems:
        return text
    data = {
        key: value
        for key, value in data.items()
        if key not in ("max_tool_calls", "include")
    }
    data["input"] = [
        *data["input"],
        *output,
        {
            "role": "user",
            "content": "Your answer failed validation:\n"
            + "\n".join(f"- {problem}" for problem in problems)
            + "\n\nReturn the complete corrected answer, including every decision and "
            "finding that was already valid. Decide from the evidence you already "
            "have. Where the schema allows unresolved, use it if that evidence is "
            "insufficient. Do not call tools.",
        },
    ]
    data["tool_choice"] = "none"
    correction = {"problems": len(problems), "accepted": False}
    record["correction"] = correction
    turns = record.setdefault("turns", [])
    try:
        result, payload, elapsed = request(data, timeout, turns.append)
    except StaleReview:
        raise
    except Exception as exc:
        turns.append(request_failure_record(data, exc))
        correction["error"] = type(exc).__name__
        return text
    turns.append({**response_record(result, payload, elapsed), "tool_choice": "none"})
    corrected = output_text(result.get("output", []))
    if result.get("status") != "completed" or not corrected.strip():
        correction["error"] = "incomplete response"
        return text
    remaining = check_answer(corrected)
    correction["remaining"] = len(remaining)
    if len(remaining) >= len(problems):
        return text
    correction["accepted"] = True
    return corrected


def openai_review(
    api_key,
    review,
    snapshot,
    debug=None,
    *,
    prompt,
    model,
    max_output_tokens,
    tools=None,
    max_tool_calls=MAX_TOOL_CALLS,
    max_context_calls=MAX_CONTEXT_CALLS,
    max_history_calls=MAX_HISTORY_CALLS,
    max_web_search_calls_per_response=MAX_WEB_SEARCH_CALLS_PER_RESPONSE,
    first_tool_required=True,
    stage_name="independent",
    on_response=None,
    usage=None,
    response_schema=None,
    reasoning_effort="low",
    discussion_lookup=None,
    excluded_discussion_url=None,
    allow_web_search=False,
    is_current=None,
    is_cancelled=None,
    api_base="https://api.openai.com/v1",
    research_evidence=None,
    backport_evidence=None,
    timeout=1800,
    final_timeout=1800,
    experiment_session=None,
    check_answer=None,
):
    if experiment_session is not None and stage_name != "write_verifier":
        raise ValueError("Experiment tools are restricted to write_verifier")
    tools = available_tools(
        TOOLS if tools is None else tools,
        discussion_lookup,
        research_evidence,
        allow_web_search,
    )
    allowed_tools = {tool["name"] for tool in tools if tool.get("type") == "function"}
    limits = _limit_metrics(output_tokens=max_output_tokens, tool_calls=max_tool_calls)
    if allowed_tools & LIVE_RESEARCH_TOOL_NAMES:
        limits.update(_limit_metrics(context_calls=max_context_calls))
    if allowed_tools & {"blame_base", "read_commit"}:
        limits.update(_limit_metrics(history_calls=max_history_calls))
    if any(tool.get("type") in WEB_SEARCH_TOOL_TYPES for tool in tools):
        limits.update(
            _limit_metrics(
                web_search_calls_per_response=max_web_search_calls_per_response
            )
        )
    if tools:
        prompt = f"{prompt}\n\n{_calls_left(limits)}"
    inputs = [{"role": "user", "content": review}]
    historical_sources = {}
    if debug is not None:
        debug["historical_sources"] = historical_sources
    research_captured_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if debug is not None:
        review_bytes = review.encode()
        debug.update(
            {
                "limits": limits,
                "instructions": prompt,
                "review_input_bytes": len(review_bytes),
                "review_input_sha256": hashlib.sha256(review_bytes).hexdigest(),
                "turns": [],
                "tools": [],
                "max_tool_calls": max_tool_calls,
                "reasoning_effort": reasoning_effort,
                "max_output_tokens": max_output_tokens,
            }
        )
        stage_debug = _stage_record(debug, stage_name, model)
    else:
        stage_debug = None
    request_options = (
        {"api_base": api_base} if api_base != "https://api.openai.com/v1" else {}
    )
    if experiment_session is not None:
        request_options["deadline"] = experiment_session.deadline
    dispatcher = ToolDispatcher(
        snapshot=snapshot,
        allowed_tools=allowed_tools,
        limits=limits,
        max_tool_calls=max_tool_calls,
        max_context_calls=max_context_calls,
        max_history_calls=max_history_calls,
        discussion_lookup=discussion_lookup,
        excluded_discussion_url=excluded_discussion_url,
        backport_evidence=backport_evidence,
        research_evidence=research_evidence,
        experiment_session=experiment_session,
        historical_sources=historical_sources,
        research_captured_at=research_captured_at,
        debug=debug,
    )
    evidence_nudged = False
    # Allow one inspection per turn, plus a final answer without tools.
    for turn in range(max_tool_calls + 1):
        input_data = json.dumps(inputs).encode()
        tool_choice = (
            "none"
            if dispatcher.calls_used >= max_tool_calls or turn == max_tool_calls
            else "required"
            if turn == 0
            and first_tool_required
            and provider_for_model(model) != "claude_messages"
            else "auto"
        )
        data = {
            "model": model,
            "store": False,
            "reasoning": {"effort": reasoning_effort},
            "instructions": prompt,
            "input": inputs,
            "tools": tools,
            "tool_choice": tool_choice,
            "max_output_tokens": max_output_tokens,
        }
        if tool_choice != "none" and any(
            tool.get("type") in WEB_SEARCH_TOOL_TYPES for tool in tools
        ):
            per_response_search_limit = min(
                max_web_search_calls_per_response,
                max(1, max_tool_calls - dispatcher.calls_used),
            )
            data["max_tool_calls"] = per_response_search_limit
            data["include"] = ["web_search_call.action.sources"]
        if response_schema is not None:
            data["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": stage_name,
                    "strict": True,
                    "schema": response_schema,
                }
            }
        try:
            result, payload, elapsed = request_response(
                api_key,
                data,
                stage_name,
                on_response,
                usage,
                is_current,
                is_cancelled=is_cancelled,
                timeout=(final_timeout if tool_choice == "none" else timeout),
                on_retry_failure=debug["turns"].append if debug is not None else None,
                **request_options,
            )
        except StaleReview:
            if stage_debug is not None:
                stage_debug.update(status="stale", error="StaleReview")
            raise
        except Exception as exc:
            failure = request_failure_record(data, exc)
            if debug is not None:
                debug["turns"].append(failure)
                stage_debug["status"] = "failed"
                stage_debug["error"] = failure["error"]
                stage_debug.update(
                    {
                        key: failure[key]
                        for key in ("http_status", "error_message", "failure_kind")
                        if key in failure
                    }
                )
            raise
        if tool_choice == "none" and tools:
            limits["tool_calls"]["hit"] = True
        _record_response_limits(limits, result)
        if debug is not None:
            turn_record = {
                **response_record(result, payload, elapsed),
                "input_bytes": len(input_data),
                "input_sha256": hashlib.sha256(input_data).hexdigest(),
                "tool_choice": tool_choice,
                "incomplete_reason": (result.get("incomplete_details") or {}).get(
                    "reason"
                ),
            }
            debug["turns"].append(turn_record)
            stage_debug["status"] = result.get("status")
            stage_debug.update(
                {
                    key: turn_record[key]
                    for key in ("failure_kind", "error_message")
                    if key in turn_record
                }
            )
        if result.get("status") != "completed":
            raw = output_text(result.get("output", []))
            if stage_debug is not None:
                stage_debug["raw_output"] = raw
                stage_debug["incomplete_reason"] = (
                    result.get("incomplete_details") or {}
                ).get("reason")
            raise ValueError("OpenAI response did not complete")
        output = result.get("output", [])
        hosted_search_items = hosted_search_outputs(result)
        dispatcher.calls_used += len(hosted_search_items)
        if debug is not None:
            for item in hosted_search_items:
                action = (
                    item.get("action") if isinstance(item.get("action"), dict) else {}
                )
                tool_record = {
                    "name": "web_search",
                    "outcome": (
                        "success"
                        if item.get("status") == "completed"
                        else "unavailable"
                        if item.get("status") == "failed"
                        else "unknown"
                    ),
                    "evidence": "context",
                    "arguments": json.dumps(action, sort_keys=True)[:160],
                    "arguments_sha256": hashlib.sha256(
                        json.dumps(action, sort_keys=True).encode()
                    ).hexdigest(),
                    "output_bytes": 0,
                    "output_sha256": hashlib.sha256(b"").hexdigest(),
                    "hosted": True,
                    "action_type": str(action.get("type") or "unknown")[:100],
                    "retrieved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
                sources = action.get("sources")
                if isinstance(sources, list):
                    normalized = []
                    for source in sources[:10]:
                        if isinstance(source, str):
                            normalized.append({"url": source})
                        elif isinstance(source, dict):
                            record = {
                                key: source[key]
                                for key in ("type", "url", "title")
                                if isinstance(source.get(key), str)
                            }
                            if record:
                                normalized.append(record)
                    if normalized:
                        tool_record["sources"] = normalized
                debug["tools"].append(tool_record)
        calls = [item for item in output if item.get("type") == "function_call"]
        if calls:
            inputs.extend(output)
            for call in calls:
                inputs.append(dispatcher.execute(call))
            inputs[-1]["output"] += f"\n\n{_calls_left(limits)}"
            continue
        text = output_text(output)
        if hosted_search_items and not text.strip():
            inputs.extend(output)
            continue
        if stage_debug is not None:
            stage_debug["raw_output"] = text
        if not text.strip():
            if stage_debug is not None:
                stage_debug["status"] = "empty"
                stage_debug["error"] = "OpenAI response contained no review text"
            raise ValueError("OpenAI response contained no review text")
        if (
            first_tool_required
            and tools
            and max_tool_calls > 0
            and dispatcher.calls_used == 0
        ):
            if (
                provider_for_model(model) == "claude_messages"
                and not evidence_nudged
                and turn + 1 < max_tool_calls
            ):
                evidence_nudged = True
                inputs.extend(output)
                inputs.append(
                    {
                        "role": "user",
                        "content": (
                            "Inspect the repository with at least one read-only "
                            "tool call to verify your claims before returning "
                            "your final review."
                        ),
                    }
                )
                continue
            raise ValueError("Review returned without inspecting repository evidence")
        if check_answer is not None:
            text = _correct_answer(
                text,
                check_answer,
                data,
                output,
                debug if debug is not None else {},
                request=lambda data, timeout, on_retry_failure: request_response(
                    api_key,
                    data,
                    stage_name,
                    on_response,
                    usage,
                    is_current,
                    is_cancelled=is_cancelled,
                    timeout=timeout,
                    on_retry_failure=on_retry_failure,
                    **request_options,
                ),
                timeout=final_timeout,
            )
        return text
    raise ValueError("OpenAI review exceeded model turn limit")
