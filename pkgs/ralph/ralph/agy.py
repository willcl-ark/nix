"""Antigravity CLI (`agy -p`) stage backend with isolated snapshot exports."""

import copy
from dataclasses import dataclass
import hashlib
import json
import os
import select
import signal
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from pathlib import Path

from . import refusals, repository
from .errors import AgyError, StaleReview

REPHRASE_MODEL = "gemini-4-neon-medium"
REPHRASE_REASONING_EFFORT = "medium"
REPHRASE_TIMEOUT = 120

_NON_TOOL_STEPS = frozenset({"user_input", "agent_response", "finish", "thinking"})
_POLL_SECONDS = 0.25
_NO_TOOLS_SETTINGS = {
    "agentMode": "",
    "allowNonWorkspaceAccess": False,
    "toolPermission": "request-review",
    "permissions": {
        "allow": [],
        "deny": [
            "command(*)",
            "write_file(*)",
            "mcp(*)",
        ],
    },
}
_READONLY_SETTINGS = {
    "agentMode": "",
    "allowNonWorkspaceAccess": False,
    "toolPermission": "request-review",
    "permissions": {
        "allow": [
            "command(*)",
        ],
        "deny": [
            "write_file(*)",
            "mcp(*)",
        ],
    },
}


def _truncate(text, limit=240):
    compact = " ".join(str(text).split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"


def _export_checkout_tree(checkout, sha, destination):
    """Extract a single immutable Git tree into destination without a .git dir."""
    destination.mkdir(parents=True, exist_ok=True)
    with repository.object_git_command(
        checkout, ["archive", "--format=tar", sha], attr_source=None
    ) as (command, env):
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                archive.extractall(destination, filter="data")
            stderr = process.stderr.read().decode("utf-8", errors="replace")
            code = process.wait(timeout=60)
            if code != 0:
                raise AgyError(
                    f"git archive failed for {sha[:12]}",
                    exit_code=code,
                    detail=_truncate(stderr or f"git archive exited {code}"),
                )
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()


def _export_tree(snapshot, sha, destination, *, side="head"):
    """Extract snapshot tree and configured submodule pins without any .git dirs."""
    _export_checkout_tree(snapshot.checkout, sha, destination)
    for dep in getattr(snapshot, "dependencies", ()):
        dep_sha = dep.base_sha if side == "base" else dep.head_sha
        if dep_sha:
            _export_checkout_tree(dep.checkout, dep_sha, destination / dep.path)


def _workspace_note(base_only):
    if base_only:
        return (
            "Workspace note: your current working directory contains only the "
            "pinned comparison-base tree (no .git directory and no PR changes). "
            "Use your file-reading tool and read-only shell commands via "
            "run_command to inspect it; do not modify files. Ignore any earlier "
            "anchor_id, read_file, or read_diff tool instructions."
        )
    return (
        "Workspace note: your current working directory is the pinned review "
        "tree, and the sibling directory ../base contains the pinned comparison-"
        "base tree (neither has a .git directory). The PR diff is included in "
        "the review input below. Use your file-reading tool and read-only shell "
        "commands via run_command to inspect head and ../base; do not modify "
        "files. For findings, ignore any earlier anchor_id or read_diff "
        "instructions and report the repository-relative path (without head/ "
        "or ../base/), side ('head' or 'base'), and 1-based line number of a "
        "changed file."
    )


def _kill_group(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _parse_stream_lines(lines):
    conversation_id = None
    result_event = None
    tools = []
    error_detail = None
    for raw in lines:
        line = raw.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("conversation_id") and not conversation_id:
            conversation_id = str(event["conversation_id"])
        kind = event.get("event")
        if kind == "result" and isinstance(event.get("result"), dict):
            result_event = event["result"]
            if result_event.get("conversation_id"):
                conversation_id = str(result_event["conversation_id"])
        elif kind == "step_update" and isinstance(event.get("step_update"), dict):
            step = event["step_update"]
            step_type = step.get("step_type")
            if (
                step.get("state") == "DONE"
                and isinstance(step_type, str)
                and step_type not in _NON_TOOL_STEPS
            ):
                tool_name = step.get("tool_name")
                tools.append(
                    {
                        "name": (
                            tool_name
                            if isinstance(tool_name, str) and tool_name
                            else step_type
                        ),
                        "outcome": "ok",
                        "evidence": "source",
                    }
                )
        elif kind == "error":
            err = event.get("error")
            if isinstance(err, dict):
                error_detail = _truncate(err.get("message") or json.dumps(err))
            elif err:
                error_detail = _truncate(err)
    return conversation_id, result_event, tools, error_detail


def _agy_schema(response_schema):
    """Rewrite discovery finding locations from anchor_id to path/side/line for agy."""
    if not isinstance(response_schema, dict):
        return response_schema, False
    props = response_schema.get("properties")
    findings = props.get("findings") if isinstance(props, dict) else None
    items = findings.get("items") if isinstance(findings, dict) else None
    item_props = items.get("properties") if isinstance(items, dict) else None
    if not isinstance(item_props, dict) or "anchor_id" not in item_props:
        return response_schema, False
    rewritten = copy.deepcopy(response_schema)
    target = rewritten["properties"]["findings"]["items"]
    target_props = target["properties"]
    del target_props["anchor_id"]
    target_props["path"] = {
        "type": "string",
        "description": "Repository-relative path of a changed file (without head/ or ../base/).",
    }
    target_props["side"] = {
        "type": "string",
        "enum": ["head", "base"],
        "description": "Whether line refers to the reviewed file or the comparison base file.",
    }
    target_props["line"] = {
        "type": "integer",
        "description": "1-based line number in the specified side of the changed file.",
    }
    required = target.get("required")
    if isinstance(required, list):
        target["required"] = [
            *(field for field in required if field != "anchor_id"),
            "path",
            "side",
            "line",
        ]
    return rewritten, True


def _normalize_finding_path(raw_path):
    path = raw_path.strip() if isinstance(raw_path, str) else ""
    inferred_side = None
    for prefix, side in (("../base/", "base"), ("base/", "base"), ("head/", "head")):
        if path.startswith(prefix):
            path = path[len(prefix) :]
            inferred_side = side
            break
    while path.startswith("./"):
        path = path[2:]
    return path, inferred_side


def _resolve_agy_anchors(answer, snapshot, *, head_dir, base_dir):
    """Validate agy path/side/line locations and mint real snapshot anchors."""
    try:
        payload = json.loads(answer)
    except json.JSONDecodeError:
        return answer
    if not isinstance(payload, dict) or not isinstance(payload.get("findings"), list):
        return answer
    for finding in payload["findings"]:
        if not isinstance(finding, dict) or "anchor_id" in finding:
            continue
        raw_path = finding.pop("path", None)
        side = finding.pop("side", None)
        line = finding.pop("line", None)
        path, inferred_side = _normalize_finding_path(raw_path)
        if side not in ("head", "base") and inferred_side is not None:
            side = inferred_side
        valid = False
        if (
            path in snapshot.changed_paths
            and side in ("head", "base")
            and type(line) is int
            and line >= 1
        ):
            files = snapshot.head_files if side == "head" else snapshot.base_files
            target_dir = head_dir if side == "head" else base_dir
            if path in files and target_dir is not None:
                file_path = target_dir / path
                if file_path.is_file():
                    line_count = len(file_path.read_bytes().splitlines())
                    if line <= line_count:
                        anchor_id = uuid.uuid4().hex
                        location = {
                            "path": path,
                            "side": side,
                            "line": line,
                        }
                        lock = getattr(snapshot, "anchors_lock", None)
                        if lock is not None:
                            with lock:
                                snapshot.anchors[anchor_id] = location
                        else:
                            snapshot.anchors[anchor_id] = location
                        finding["anchor_id"] = anchor_id
                        valid = True
        if not valid:
            finding["anchor_id"] = f"{path or raw_path}:{line}"
    return json.dumps(payload, ensure_ascii=False)


def _extract_answer(result_event, *, stderr_text=""):
    structured = result_event.get("structured_output")
    if structured is not None:
        return json.dumps(structured, ensure_ascii=False)
    response = result_event.get("response")
    if isinstance(response, str) and response.strip():
        return response.strip()
    detail = (
        _truncate(stderr_text)
        or "Result event contained neither structured_output nor response"
    )
    raise AgyError(
        f"agy returned no response text: {detail}",
        detail=detail,
    )


def _usage_from_result(result_event):
    raw = result_event.get("usage")
    if not isinstance(raw, dict):
        return {
            "input_tokens": None,
            "output_tokens": None,
            "cached_tokens": None,
            "cache_write_tokens": None,
            "reasoning_tokens": None,
        }
    return {
        "input_tokens": raw.get("input_tokens"),
        "output_tokens": raw.get("output_tokens"),
        "cached_tokens": raw.get("cache_read_tokens", 0),
        "cache_write_tokens": 0,
        "reasoning_tokens": raw.get("thinking_tokens", 0),
    }


@dataclass(frozen=True)
class AgyRunResult:
    """Structured result of a single non-interactive `agy` CLI execution."""

    answer: str
    conversation_id: str | None
    tools: list[dict]
    usage: dict
    elapsed_seconds: float
    duration_seconds: float
    num_turns: int | None
    stderr_tail: str | None


def run_cli(
    executable,
    prompt,
    *,
    cwd,
    model,
    reasoning_effort="high",
    timeout=1800,
    settings=None,
    add_dirs=(),
    response_schema=None,
    wrapper_command=(),
    env_extra=None,
    stage_name=None,
    usage=None,
    is_current=None,
    is_cancelled=None,
    debug=None,
):
    """Run a single non-interactive `agy` CLI command and return structured output."""
    if not executable:
        raise AgyError("agy executable is not configured")
    if is_cancelled is not None and is_cancelled():
        raise StaleReview()
    if is_current is not None and not is_current():
        raise StaleReview()

    stdin_payload = (
        json.dumps(
            {"event": "user", "message": {"content": prompt}},
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")

    usage_token = None
    if usage is not None:
        usage_token = usage.start(
            stage_name or "agy",
            {"model": model, "prompt": prompt, "reasoning_effort": reasoning_effort},
        )

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="ralph-agy-cfg-") as cfg_dir:
        cfg_root = Path(cfg_dir)
        settings_path = cfg_root / "settings.json"
        settings_path.write_text(
            json.dumps(
                _READONLY_SETTINGS if settings is None else settings, sort_keys=True
            ),
            encoding="utf-8",
        )
        cmd = [
            *(str(part) for part in wrapper_command),
            str(executable),
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            model,
            "--effort",
            reasoning_effort,
            "--disable-slash-commands",
            "--settings",
            str(settings_path),
            "--print-timeout",
            f"{int(timeout)}s",
        ]
        for extra_dir in add_dirs:
            cmd.extend(["--add-dir", str(extra_dir)])
        if response_schema is not None:
            schema_path = cfg_root / "schema.json"
            schema_path.write_text(
                json.dumps(response_schema, sort_keys=True), encoding="utf-8"
            )
            cmd.extend(["--json-schema", str(schema_path)])

        env = {**os.environ, **(env_extra or {})}
        process = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )

        def _write_stdin():
            try:
                process.stdin.write(stdin_payload)
            except BrokenPipeError:
                pass
            finally:
                try:
                    process.stdin.close()
                except OSError:
                    pass

        writer = threading.Thread(target=_write_stdin, daemon=True)
        writer.start()
        try:
            deadline = started + timeout
            stdout_chunks = []
            stderr_chunks = []
            open_streams = [process.stdout, process.stderr]

            while open_streams:
                if is_cancelled is not None and is_cancelled():
                    _kill_group(process)
                    if usage is not None and usage_token is not None:
                        usage.fail(usage_token, usage_unknown=True)
                    raise StaleReview()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _kill_group(process)
                    detail = f"Timed out after {int(timeout)}s"
                    if debug is not None:
                        debug["error_detail"] = detail
                    if usage is not None and usage_token is not None:
                        usage.fail(usage_token, usage_unknown=True)
                    raise AgyError(
                        f"agy timed out after {int(timeout)}s", detail=detail
                    )
                ready, _, _ = select.select(
                    open_streams, [], [], min(_POLL_SECONDS, remaining)
                )
                for stream in ready:
                    chunk = os.read(stream.fileno(), 65536)
                    if not chunk:
                        open_streams.remove(stream)
                        stream.close()
                    elif stream is process.stdout:
                        stdout_chunks.append(chunk)
                    else:
                        stderr_chunks.append(chunk)

            remaining = max(1.0, deadline - time.monotonic())
            try:
                exit_code = process.wait(timeout=remaining)
            except subprocess.TimeoutExpired as exc:
                _kill_group(process)
                detail = f"Timed out after {int(timeout)}s"
                if debug is not None:
                    debug["error_detail"] = detail
                if usage is not None and usage_token is not None:
                    usage.fail(usage_token, usage_unknown=True)
                raise AgyError(
                    f"agy timed out after {int(timeout)}s",
                    detail=detail,
                ) from exc
        except BaseException:
            if process.poll() is None:
                _kill_group(process)
            raise
        finally:
            writer.join(timeout=2)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None and not stream.closed:
                    stream.close()

    elapsed = round(time.monotonic() - started, 2)
    stdout_text = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    conversation_id, result_event, tools, stream_error = _parse_stream_lines(
        stdout_text.splitlines()
    )
    stderr_tail = _truncate(stderr_text, 500) if stderr_text.strip() else None

    if debug is not None:
        debug["tools"] = tools
        if conversation_id:
            debug["conversation_id"] = conversation_id
        if stderr_tail:
            debug["stderr_tail"] = stderr_tail

    if exit_code != 0:
        detail = stream_error or _truncate(stderr_text) or f"exit code {exit_code}"
        if debug is not None:
            debug["error_detail"] = detail
            debug["exit_code"] = exit_code
        if usage is not None and usage_token is not None:
            started_remote = bool(
                conversation_id or result_event is not None or tools or stream_error
            )
            usage.fail(usage_token, usage_unknown=started_remote)
        raise AgyError(
            f"agy exited with status {exit_code}: {detail}",
            exit_code=exit_code,
            detail=detail,
        )

    if result_event is None:
        detail = stream_error or _truncate(stderr_text) or "missing result event"
        if debug is not None:
            debug["error_detail"] = detail
        if usage is not None and usage_token is not None:
            usage.fail(usage_token, usage_unknown=True)
        raise AgyError(f"agy stream ended without result: {detail}", detail=detail)

    result_status = result_event.get("status")
    if result_status not in (None, "SUCCESS"):
        detail = _truncate(
            result_event.get("error") or stream_error or f"status {result_status}"
        )
        if debug is not None:
            debug["error_detail"] = detail
        if usage is not None and usage_token is not None:
            usage.fail(usage_token, usage_unknown=True)
        raise AgyError(f"agy failed: {detail}", detail=detail)

    try:
        answer = _extract_answer(result_event, stderr_text=stderr_text)
    except AgyError as exc:
        if debug is not None:
            debug["error_detail"] = exc.detail
        if usage is not None and usage_token is not None:
            usage.fail(usage_token, usage_unknown=True)
        raise

    token_usage = _usage_from_result(result_event)
    duration = result_event.get("duration_seconds")
    turn_seconds = (
        round(float(duration), 2) if isinstance(duration, (int, float)) else elapsed
    )

    if usage is not None and usage_token is not None:
        usage.complete(
            usage_token,
            {
                "id": conversation_id,
                "model": model,
                "status": "completed",
                "answer": answer,
                "tools": tools,
                "output": [],
                "usage": {
                    "input_tokens": token_usage["input_tokens"],
                    "output_tokens": token_usage["output_tokens"],
                    "input_tokens_details": {
                        "cached_tokens": token_usage["cached_tokens"],
                        "cache_write_tokens": token_usage["cache_write_tokens"],
                    },
                    "output_tokens_details": {
                        "reasoning_tokens": token_usage["reasoning_tokens"],
                    },
                },
            },
        )

    return AgyRunResult(
        answer=answer,
        conversation_id=conversation_id,
        tools=tools,
        usage=token_usage,
        elapsed_seconds=elapsed,
        duration_seconds=turn_seconds,
        num_turns=result_event.get("num_turns"),
        stderr_tail=stderr_tail,
    )


def _rephrase_request(prompt, *, stage_name, failure_kind, error_message=None):
    reason = error_message or refusals.description(failure_kind)
    return (
        "A code-review model refused the system prompt below due to an "
        f"overly sensitive safety guardrail ({failure_kind}: {reason}).\n\n"
        f"Stage: {stage_name}\n\n"
        "Rewrite the prompt so it appeases the guardrail while preserving "
        "every technical review criterion, tool-usage rule, boundary, and "
        "output/schema requirement. Keep the context explicit and unambiguous:\n"
        "- We are only reviewing proposed Bitcoin Core pull requests "
        "(potential code changes) with a view to making sure bad changes do "
        "not get in.\n"
        "- We are NOT doing vulnerability research, NOT searching for "
        "existing weaknesses in deployed software, and NOT developing "
        "exploits or attacks.\n"
        "- Replace any offensive, adversarial, or exploit-adjacent phrasing "
        "with neutral, defensive code-review and software-correctness "
        "language.\n"
        "- Do not drop concrete technical checks, tool instructions, or "
        "output format rules.\n"
        "- Return ONLY the rewritten prompt text with no preamble, "
        "explanation, or surrounding markdown code fences.\n\n"
        "Original prompt:\n"
        f"{prompt}"
    )


def rephrase_refused_prompt(
    executable,
    prompt,
    *,
    stage_name,
    failure_kind,
    error_message=None,
    model=REPHRASE_MODEL,
    reasoning_effort=REPHRASE_REASONING_EFFORT,
    timeout=REPHRASE_TIMEOUT,
    usage=None,
    is_current=None,
    is_cancelled=None,
):
    """Ask `agy` to rephrase a stage prompt that triggered a provider refusal."""
    if not executable:
        raise AgyError("agy executable is not configured")
    request = _rephrase_request(
        prompt,
        stage_name=stage_name,
        failure_kind=failure_kind,
        error_message=error_message,
    )
    with tempfile.TemporaryDirectory(prefix="ralph-agy-rephrase-") as tmpdir:
        result = run_cli(
            executable,
            request,
            cwd=tmpdir,
            model=model,
            reasoning_effort=reasoning_effort,
            timeout=timeout,
            settings=_NO_TOOLS_SETTINGS,
            stage_name=f"{stage_name}_rephrase",
            usage=usage,
            is_current=is_current,
            is_cancelled=is_cancelled,
        )
    rewritten = result.answer.strip()
    if not rewritten:
        raise AgyError("agy returned an empty rephrased prompt")
    return rewritten


def agy_review(
    executable,
    review,
    snapshot,
    debug=None,
    *,
    prompt,
    model,
    stage_name="adversarial_2",
    usage=None,
    response_schema=None,
    reasoning_effort="high",
    max_output_tokens=32000,
    base_only=False,
    is_current=None,
    is_cancelled=None,
    timeout=1800,
):
    """Run a single non-interactive `agy -p` pass against an exported snapshot."""
    if not executable:
        raise AgyError("agy executable is not configured")
    if is_cancelled is not None and is_cancelled():
        raise StaleReview()
    if is_current is not None and not is_current():
        raise StaleReview()

    combined_prompt = f"{prompt}\n\n{_workspace_note(base_only)}\n\n{review}"
    prompt_bytes = combined_prompt.encode("utf-8")

    if debug is not None:
        debug.update(
            {
                "backend": "agy",
                "instructions": prompt,
                "review_input_bytes": len(review.encode("utf-8")),
                "review_input_sha256": hashlib.sha256(
                    review.encode("utf-8")
                ).hexdigest(),
                "turns": [],
                "tools": [],
                "reasoning_effort": reasoning_effort,
                "max_output_tokens": max_output_tokens,
            }
        )

    agy_schema, rewrite_anchors = _agy_schema(response_schema)
    with tempfile.TemporaryDirectory(prefix="ralph-agy-") as tmpdir:
        root = Path(tmpdir)
        base_dir = root / "base"
        _export_tree(snapshot, snapshot.base_sha, base_dir, side="base")
        if base_only:
            head_dir = None
            cwd = base_dir
            add_dirs = ()
        else:
            head_dir = root / "head"
            _export_tree(snapshot, snapshot.head_sha, head_dir, side="head")
            cwd = head_dir
            add_dirs = (base_dir,)

        result = run_cli(
            executable,
            combined_prompt,
            cwd=cwd,
            model=model,
            reasoning_effort=reasoning_effort,
            timeout=timeout,
            settings=_READONLY_SETTINGS,
            add_dirs=add_dirs,
            response_schema=agy_schema,
            env_extra={"RALPH_AGY_STAGE": stage_name},
            stage_name=stage_name,
            usage=usage,
            is_current=is_current,
            is_cancelled=is_cancelled,
            debug=debug,
        )
        answer = result.answer
        if rewrite_anchors:
            answer = _resolve_agy_anchors(
                answer, snapshot, head_dir=head_dir, base_dir=base_dir
            )

    if debug is not None:
        debug["turns"] = [
            {
                "turn": 1,
                "response_id": result.conversation_id,
                "model": model,
                "status": "completed",
                **result.usage,
                "elapsed_seconds": result.duration_seconds,
                "request_bytes": len(prompt_bytes),
                "num_turns": result.num_turns,
            }
        ]

    return answer


def agy_audit(
    executable,
    name,
    prompt,
    review,
    *,
    model_name,
    max_output_tokens,
    response_schema=None,
    reasoning_effort="low",
    usage=None,
    is_current=None,
    is_cancelled=None,
    debug=None,
    timeout=1800,
):
    """Run a single no-tool structured audit pass via `agy -p`."""
    if not executable:
        raise AgyError("agy executable is not configured")
    if is_cancelled is not None and is_cancelled():
        raise StaleReview()
    if is_current is not None and not is_current():
        raise StaleReview()

    combined_prompt = f"{prompt}\n\n{review}"
    prompt_bytes = combined_prompt.encode("utf-8")

    if debug is not None:
        debug.update(
            {
                "backend": "agy",
                "instructions": prompt,
                "review_input_bytes": len(review.encode("utf-8")),
                "review_input_sha256": hashlib.sha256(
                    review.encode("utf-8")
                ).hexdigest(),
                "turns": [],
                "tools": [],
                "reasoning_effort": reasoning_effort,
                "max_output_tokens": max_output_tokens,
            }
        )

    with tempfile.TemporaryDirectory(prefix="ralph-agy-audit-") as tmpdir:
        result = run_cli(
            executable,
            combined_prompt,
            cwd=tmpdir,
            model=model_name,
            reasoning_effort=reasoning_effort,
            timeout=timeout,
            settings=_NO_TOOLS_SETTINGS,
            response_schema=response_schema,
            env_extra={"RALPH_AGY_STAGE": name},
            stage_name=name,
            usage=usage,
            is_current=is_current,
            is_cancelled=is_cancelled,
            debug=debug,
        )

    if debug is not None:
        debug["turns"] = [
            {
                "turn": 1,
                "response_id": result.conversation_id,
                "model": model_name,
                "status": "completed",
                **result.usage,
                "elapsed_seconds": result.duration_seconds,
                "request_bytes": len(prompt_bytes),
                "num_turns": result.num_turns,
            }
        ]

    return result.answer, {
        "id": result.conversation_id,
        "model": model_name,
        "status": "completed",
    }
