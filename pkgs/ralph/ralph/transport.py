"""Responses streaming with a deadline for the entire HTTP attempt."""

import asyncio
import io
import json
import urllib.error

import aiohttp

from . import claude

# Most requests start within seconds, but healthy ones have taken four minutes.
FIRST_EVENT_TIMEOUT_SECONDS = 600


class RequestCancelled(Exception):
    """Local cancellation stopped an attempt with unknown remote execution."""


class StreamError(Exception):
    """A provider error delivered after the HTTP response started."""

    def __init__(self, error):
        super().__init__("Model response stream failed")
        self.error = error if isinstance(error, dict) else {}
        code = self.error.get("code")
        try:
            status = int(code)
        except (TypeError, ValueError):
            status = 0
        self.retryable = self.error.get("retryable") is not False and (
            status == 429
            or 500 <= status < 600
            or code in ("server_error", "rate_limit_exceeded", "server_is_overloaded")
            or self.error.get("type")
            in (
                "server_error",
                "rate_limit_error",
                "overloaded_error",
                "api_error",
                "service_unavailable_error",
            )
        )
        headers = self.error.get("headers")
        self.retry_after = (
            headers.get("retry-after") if isinstance(headers, dict) else None
        )
        # Codex overloads ask for just over five minutes; proxies may drop the header.
        if self.retry_after is None and code == "server_is_overloaded":
            self.retry_after = "330"


async def _events(content):
    pending = b""
    data = []
    async for chunk in content.iter_any():
        pending += chunk
        *lines, pending = pending.split(b"\n")
        for line in lines:
            line = line.removesuffix(b"\r")
            if line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" "))
            elif not line and data:
                payload = b"\n".join(data)
                data.clear()
                if payload == b"[DONE]":
                    return
                event = json.loads(payload)
                if not isinstance(event, dict):
                    raise ValueError("Model stream event was not a JSON object")
                if event.get("type") == "error":
                    raise StreamError(event.get("error", event))
                yield event


async def _started(events, start_deadline):
    """Lift the start deadline once the provider, not a proxy, sends an event."""
    async for event in events:
        if event.get("type") not in ("ping", "keepalive"):
            start_deadline.reschedule(None)
        yield event


async def _request(url, payload, api_key, timeout, *, provider=None):
    # Disable deadline rounding so the configured allowance is a real limit.
    native_claude = (
        provider == "claude_messages"
        if provider is not None
        else url.rstrip("/").endswith("/messages")
    )
    deadline = aiohttp.ClientTimeout(total=timeout, ceil_threshold=float("inf"))
    async with (
        asyncio.timeout(FIRST_EVENT_TIMEOUT_SECONDS) as start_deadline,
        aiohttp.ClientSession(timeout=deadline, trust_env=True) as session,
    ):
        async with session.post(
            url,
            data=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                **(
                    {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
                    if native_claude
                    else {}
                ),
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
            },
        ) as response:
            if response.status >= 400:
                try:
                    body = await response.content.readexactly(8192)
                except asyncio.IncompleteReadError as error:
                    body = error.partial
                except (TimeoutError, aiohttp.ClientError):
                    # The headers already establish whether this was a definite
                    # rejection; diagnostics must not change charge accounting.
                    body = b""
                raise urllib.error.HTTPError(
                    url,
                    response.status,
                    response.reason,
                    response.headers,
                    io.BytesIO(body),
                )
            if response.content_type != "text/event-stream":
                raise ValueError("Model response was not an event stream")
            events = _started(_events(response.content), start_deadline)
            if native_claude:
                return await claude.read_stream(events)
            async for event in events:
                kind = event.get("type")
                if kind in (
                    "response.completed",
                    "response.incomplete",
                    "response.failed",
                ):
                    result = event.get("response")
                    if not isinstance(result, dict) or result.get(
                        "status"
                    ) != kind.removeprefix("response."):
                        raise ValueError("Invalid terminal model response")
                    # Preserve incomplete/failed usage and status for the existing
                    # callers; only completed responses may execute tools.
                    return result
            raise ConnectionError("Model stream ended before a terminal response")


async def _cancellable_request(
    url, payload, api_key, timeout, is_cancelled, *, provider=None
):
    if is_cancelled is None:
        return await _request(url, payload, api_key, timeout, provider=provider)
    task = asyncio.create_task(
        _request(url, payload, api_key, timeout, provider=provider)
    )
    try:
        while not task.done():
            if is_cancelled():
                raise RequestCancelled("Model request cancelled locally")
            await asyncio.wait({task}, timeout=0.1)
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def request(url, payload, api_key, timeout, *, is_cancelled=None, provider=None):
    try:
        return asyncio.run(
            _cancellable_request(
                url, payload, api_key, timeout, is_cancelled, provider=provider
            )
        )
    except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError) as error:
        detail = " ".join(str(error).split())
        message = (
            f"Model stream connection failed: {detail}"
            if detail
            else "Model stream connection failed"
        )
        raise ConnectionError(message) from error
