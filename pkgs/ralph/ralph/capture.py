"""Private normalized exchanges, never provider envelopes or debug records."""

import logging

from . import artifacts, refusals

logger = logging.getLogger(__name__)


def _fields(data, *names):
    return {k: data[k] for k in names if isinstance(data.get(k), (str, int))}


def _visible(items):
    # The same assistant output can recur as input on later tool turns.
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "function_call":
            yield _fields(item, "type", "call_id", "name", "arguments")
        elif kind == "function_call_output":
            yield _fields(item, "type", "call_id", "output")
        elif kind == "web_search_call":
            action = item.get("action") or {}
            yield {
                **_fields(item, "type", "id", "status"),
                "action": _fields(action, "type", "query", "url", "pattern"),
            }
        elif kind in (None, "message") and "content" in item:
            content = item["content"]
            message = _fields(item, "type", "role", "content")
            if isinstance(content, list):
                message["content"] = [
                    _fields(part, "type", "text", "refusal")
                    for part in content
                    if isinstance(part, dict)
                    and part.get("type") in ("input_text", "output_text", "refusal")
                ]
            yield message


def request(data):
    if "prompt" in data:
        return _fields(data, "model", "prompt", "reasoning_effort")
    return {
        **_fields(data, "model", "instructions", "tool_choice", "max_output_tokens"),
        "reasoning_effort": (data.get("reasoning") or {}).get("effort"),
        "input": list(_visible(data.get("input", []))),
        "tool_names": [
            tool.get("name") or tool["type"] for tool in data.get("tools", [])
        ],
    }


def response(result):
    record = _fields(result, "id", "model", "status")
    if isinstance(result.get("answer"), str):
        record.update(
            answer=result["answer"],
            tools=[_fields(tool, "name", "outcome") for tool in result["tools"]],
        )
    else:
        record["output"] = list(_visible(result.get("output", [])))
        if kind := refusals.failure_kind(result):
            record["failure_kind"] = kind
        reason = (result.get("incomplete_details") or {}).get("reason")
        if isinstance(reason, str):
            record["incomplete_reason"] = reason
    return record


def store(root, project, data):
    # Artifacts are optional. A failure must not lose provider accounting or
    # expose private content from exception text in the journal.
    try:
        return artifacts.put(root, project(data))
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Cannot capture Ralph %s (%s)", project.__name__, type(exc).__name__
        )
        return None
