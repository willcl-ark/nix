import hashlib
import io
import json
import subprocess
import unittest
import urllib.error
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ralph import claude, model, refusals, tools


class FakeUsage:
    def __init__(self):
        self.events = []
        self.requests = []
        self.http_statuses = []

    def start(self, stage, data, *, call_id):
        self.events.append(("start", stage, data["model"]))
        self.requests.append(data)
        return "token"

    def complete(self, token, response):
        self.events.append(("complete", token, response.get("id")))

    def fail(self, token, usage_unknown=True, http_status=None):
        self.events.append(("fail", token, usage_unknown))
        self.http_statuses.append(http_status)


class ModelUsageTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = SimpleNamespace(
            checkout=".",
            head_files=[],
            base_files=[],
            changed_paths=[],
            merge_base="other",
            diff_base_sha="base",
            head_sha="head",
        )

    def test_records_usage_before_callback_and_distinguishes_http_rejections(self):
        usage = FakeUsage()
        events = usage.events
        result = {
            "id": "response-1",
            "model": "gpt-6-luna",
            "status": "completed",
            "output": [],
            "usage": {"input_tokens": 10, "output_tokens": 4},
        }

        def callback(stage, _payload, _response):
            events.append(("callback", stage))

        with patch.object(model.transport, "request", return_value=result) as send:
            model.request_response(
                "secret",
                {"model": "gpt-6-luna", "stream": False},
                "tests",
                callback,
                usage,
            )
        self.assertIs(json.loads(send.call_args.args[1])["stream"], True)
        self.assertEqual(
            [event[0] for event in events], ["start", "complete", "callback"]
        )

        for code, expected_unknown in ((400, False), (429, False), (500, True)):
            usage.events.clear()
            error = urllib.error.HTTPError("url", code, "rejected", {}, None)
            with (
                patch.object(model.transport, "request", side_effect=error),
                patch.object(model.time, "sleep"),
                self.assertRaises(urllib.error.HTTPError),
            ):
                model.request_response(
                    "secret", {"model": "gpt-6-luna"}, "tests", usage=usage
                )
            self.assertEqual(usage.events[-1], ("fail", "token", expected_unknown))
            self.assertEqual(usage.http_statuses[-1], code)

    def test_stream_cancellation_is_stale_without_retry_and_retains_unknown_usage(self):
        usage = FakeUsage()
        cancelled = Mock(return_value=False)
        current = Mock(return_value=True)
        with (
            patch.object(
                model.transport,
                "request",
                side_effect=model.transport.RequestCancelled(),
            ) as send,
            self.assertRaises(model.StaleReview),
        ):
            model.request_response(
                "secret",
                {"model": "test"},
                "tests",
                usage=usage,
                is_cancelled=cancelled,
                is_current=current,
            )
        send.assert_called_once()
        self.assertIs(send.call_args.kwargs["is_cancelled"], cancelled)
        current.assert_called_once()
        self.assertEqual(
            usage.events, [("start", "tests", "test"), ("fail", "token", True)]
        )

    def test_stage_deadline_bounds_request_retries_without_new_attempts(self):
        usage = FakeUsage()
        clock = [100.0]

        def request(_url, _payload, _key, timeout, *, is_cancelled=None):
            self.assertEqual(timeout, 2.0)
            clock[0] += timeout
            raise TimeoutError("request deadline")

        with (
            patch.object(model.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(model.time, "sleep"),
            patch.object(model.transport, "request", side_effect=request) as send,
            self.assertRaisesRegex(TimeoutError, "stage deadline"),
        ):
            model.request_response(
                "secret",
                {"model": "gpt-6.1-sol"},
                "write_verifier",
                usage=usage,
                timeout=1800,
                deadline=102.0,
            )
        self.assertEqual(send.call_count, 1)
        self.assertEqual([event[0] for event in usage.events], ["start", "fail"])

    def test_transient_requests_retry_same_conversation_and_account_each_attempt(self):
        usage = FakeUsage()
        debug = {}
        rejected = urllib.error.HTTPError(
            "url",
            429,
            "rejected",
            {"Retry-After": "60"},
            io.BytesIO(b'{"error":{"message":"Too many requests"}}'),
        )
        unavailable = urllib.error.HTTPError(
            "url",
            503,
            "unavailable",
            {},
            io.BytesIO(b'{"detail":"Upstream unavailable"}'),
        )
        result = {
            "id": "finished",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "Review complete"}],
                }
            ],
        }
        with (
            patch.object(
                model.transport,
                "request",
                side_effect=[rejected, unavailable, result],
            ) as send,
            patch.object(model.time, "sleep") as sleep,
        ):
            answer, _ = model.run_audit(
                "secret",
                "verifier",
                "Verify.",
                "conversation",
                model_name="gpt-6-luna",
                max_output_tokens=100,
                usage=usage,
                debug=debug,
            )
        self.assertEqual(answer, "Review complete")
        self.assertEqual(len({call.args[1] for call in send.call_args_list}), 1)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [60, 2])
        self.assertEqual(
            usage.events,
            [
                ("start", "verifier", "gpt-6-luna"),
                ("fail", "token", False),
                ("start", "verifier", "gpt-6-luna"),
                ("fail", "token", True),
                ("start", "verifier", "gpt-6-luna"),
                ("complete", "token", "finished"),
            ],
        )
        self.assertEqual(
            [turn["http_status"] for turn in debug["turns"][:-1]], [429, 503]
        )
        self.assertEqual(debug["turns"][0]["error_message"], "Too many requests")
        self.assertTrue(debug["turns"][0]["retry"])

    def test_retry_after_beyond_allowed_wait_stops_without_early_retry(self):
        for retry_after in ("3600", "Thu, 01 Jan 1970 01:00:00 GMT"):
            with self.subTest(retry_after=retry_after):
                error = urllib.error.HTTPError(
                    "url", 429, "rejected", {"Retry-After": retry_after}, None
                )
                with (
                    patch.object(model.time, "time", return_value=0),
                    patch.object(model.transport, "request", side_effect=error) as send,
                    patch.object(model.time, "sleep") as sleep,
                    self.assertRaises(urllib.error.HTTPError),
                ):
                    model.request_response("secret", {"model": "gpt-6-luna"}, "tests")
                self.assertEqual(send.call_count, 1)
                sleep.assert_not_called()

    def test_retry_after_exceeding_deadline_does_not_dispatch_again(self):
        error = urllib.error.HTTPError(
            "url", 429, "rejected", {"Retry-After": "60"}, None
        )
        with (
            patch.object(model.time, "monotonic", return_value=100),
            patch.object(model.transport, "request", side_effect=error) as send,
            patch.object(model.time, "sleep") as sleep,
            self.assertRaises(TimeoutError),
        ):
            model.request_response(
                "secret", {"model": "gpt-6-luna"}, "tests", deadline=110
            )
        self.assertEqual(send.call_count, 1)
        sleep.assert_not_called()

    def test_local_cancellation_interrupts_retry_wait(self):
        for tool_loop in (False, True):
            with self.subTest(tool_loop=tool_loop):
                cancelled = [False]
                usage = FakeUsage()
                current = Mock(return_value=True)

                def cancel(delay):
                    self.assertLessEqual(delay, 0.1)
                    cancelled[0] = True

                with (
                    patch.object(
                        model.transport, "request", side_effect=TimeoutError
                    ) as send,
                    patch.object(model.time, "sleep", side_effect=cancel),
                    self.assertRaises(model.StaleReview),
                ):
                    options = dict(
                        usage=usage,
                        is_current=current,
                        is_cancelled=lambda: cancelled[0],
                        max_output_tokens=100,
                    )
                    if tool_loop:
                        model.openai_review(
                            "secret",
                            "input",
                            self.snapshot,
                            prompt="Review.",
                            model="gpt-6-luna",
                            **options,
                        )
                    else:
                        model.run_audit(
                            "secret",
                            "verifier",
                            "Verify.",
                            "input",
                            model_name="gpt-6-luna",
                            **options,
                        )
                self.assertEqual(send.call_count, 1)
                current.assert_called_once()
                self.assertEqual(usage.events[-1], ("fail", "token", True))

    def test_freshness_failure_preserves_safe_subprocess_diagnostic(self):
        for tool_loop in (False, True):
            with self.subTest(tool_loop=tool_loop):
                debug = {}
                usage = FakeUsage()
                error = subprocess.CalledProcessError(
                    128,
                    ["git", "ls-remote", "https://user:password@example.org/repo"],
                    stderr=(
                        b"fatal: unable to access https://user:password@example.org/repo: "
                        b"HTTP 503; ssh://transport-user:transport-pass@example.org/repo; "
                        b"Bearer credential; token=hidden; " + b"x" * 1000
                    ),
                )
                with (
                    patch.object(model.transport, "request") as send,
                    patch.object(model.time, "sleep") as sleep,
                    self.assertRaises(subprocess.CalledProcessError),
                ):
                    if tool_loop:
                        model.openai_review(
                            "secret",
                            "input",
                            self.snapshot,
                            prompt="Review.",
                            model="gpt-6-luna",
                            max_output_tokens=100,
                            debug=debug,
                            usage=usage,
                            is_current=Mock(side_effect=error),
                        )
                    else:
                        model.run_audit(
                            "secret",
                            "design",
                            "Review.",
                            "input",
                            model_name="gpt-6-luna",
                            max_output_tokens=100,
                            debug=debug,
                            usage=usage,
                            is_current=Mock(side_effect=error),
                        )
                send.assert_not_called()
                sleep.assert_not_called()
                self.assertEqual(usage.events, [])
                self.assertEqual(debug["status"], "failed")
                message = debug["error_message"]
                self.assertIn("exit status 128", message)
                self.assertIn("fatal: unable to access", message)
                self.assertIn("HTTP 503", message)
                self.assertLessEqual(len(message), 500)
                self.assertEqual(debug["turns"][-1]["error_message"], message)
                for private in (
                    "user:password",
                    "transport-user:transport-pass",
                    "credential",
                    "hidden",
                ):
                    self.assertNotIn(private, json.dumps(debug))

    def test_terminal_http_error_preserves_safe_provider_message_without_retry(self):
        debug = {}
        error = urllib.error.HTTPError(
            "url",
            400,
            "rejected",
            {},
            io.BytesIO(
                json.dumps(
                    {
                        "detail": (
                            "Unsupported parameter: max_tool_calls; Bearer secret; "
                            'api_key=hidden; {"token": "oauth credential", '
                            '"refresh_token": "refresh credential"}'
                        ),
                        "request": {"input": "private conversation"},
                    }
                ).encode()
            ),
        )
        with (
            patch.object(model.transport, "request", side_effect=error) as send,
            patch.object(model.time, "sleep") as sleep,
            self.assertRaises(urllib.error.HTTPError),
        ):
            model.run_audit(
                "secret",
                "verifier",
                "Verify.",
                "private conversation",
                model_name="gpt-6-luna",
                max_output_tokens=100,
                debug=debug,
            )
        send.assert_called_once()
        sleep.assert_not_called()
        self.assertIn("Unsupported parameter: max_tool_calls", debug["error_message"])
        self.assertNotIn("secret", debug["error_message"])
        self.assertNotIn("hidden", debug["error_message"])
        self.assertNotIn("oauth credential", debug["error_message"])
        self.assertNotIn("refresh credential", debug["error_message"])
        self.assertNotIn("private conversation", json.dumps(debug))
        self.assertEqual(debug["http_status"], 400)

    def test_stream_errors_keep_unknown_charges_and_retry_only_transient_failures(self):
        for code, retryable in (
            ("server_error", True),
            ("invalid_request_error", False),
        ):
            with self.subTest(code=code):
                usage = FakeUsage()
                failures = []
                callback = Mock()
                error = model.transport.StreamError(
                    {"code": code, "message": "Provider failed; Bearer secret"}
                )
                result = {"id": "finished", "status": "completed", "output": []}
                with (
                    patch.object(
                        model.transport, "request", side_effect=[error, result]
                    ) as send,
                    patch.object(model.time, "sleep") as sleep,
                ):
                    if retryable:
                        response, _, _ = model.request_response(
                            "secret",
                            {"model": "gpt-6-luna"},
                            "verifier",
                            callback,
                            usage,
                            on_retry_failure=failures.append,
                        )
                        self.assertEqual(response, result)
                    else:
                        with self.assertRaises(model.transport.StreamError):
                            model.request_response(
                                "secret",
                                {"model": "gpt-6-luna"},
                                "verifier",
                                callback,
                                usage,
                                on_retry_failure=failures.append,
                            )
                self.assertEqual(send.call_count, 2 if retryable else 1)
                self.assertEqual(callback.call_count, 1 if retryable else 0)
                self.assertEqual(sleep.call_count, 1 if retryable else 0)
                self.assertEqual(usage.events[1], ("fail", "token", True))
                message = model.request_failure_record({}, error)["error_message"]
                self.assertIn("Provider failed", message)
                self.assertNotIn("secret", message)
                if retryable:
                    self.assertEqual(
                        len({call.args[1] for call in send.call_args_list}), 1
                    )
                    self.assertEqual(failures[0]["error_message"], message)
                    self.assertEqual(
                        usage.events[-1], ("complete", "token", "finished")
                    )

    def test_overloaded_stream_waits_for_the_provider_before_retrying(self):
        for headers, expected in (
            ({"retry-after": "308"}, 308),
            (None, 330),
            ({"retry-after": "601"}, None),
        ):
            with self.subTest(headers=headers):
                error = model.transport.StreamError(
                    {
                        "type": "service_unavailable_error",
                        "code": "server_is_overloaded",
                        "headers": headers,
                    }
                )
                result = {"id": "finished", "status": "completed", "output": []}
                with (
                    patch.object(
                        model.transport, "request", side_effect=[error, result]
                    ),
                    patch.object(model.time, "sleep") as sleep,
                ):
                    if expected is None:
                        with self.assertRaises(model.transport.StreamError):
                            model.request_response("key", {"model": "gpt"}, "judge")
                        sleep.assert_not_called()
                    else:
                        response, _, _ = model.request_response(
                            "key", {"model": "gpt"}, "judge"
                        )
                        self.assertEqual(response, result)
                        sleep.assert_called_once_with(expected)

    def test_refusal_stops_retryable_http_and_stream_errors(self):
        message = (
            "This content was flagged for possible cybersecurity risk; Bearer secret"
        )
        errors = [
            urllib.error.HTTPError(
                "url",
                503,
                "rejected",
                {},
                io.BytesIO(json.dumps({"error": {"message": message}}).encode()),
            ),
            model.transport.StreamError({"code": "server_error", "message": message}),
            urllib.error.HTTPError(
                "url",
                503,
                "rejected",
                {},
                io.BytesIO(b'{"error":{"code":"refusal","message":"Declined"}}'),
            ),
        ]
        for index, error in enumerate(errors):
            expected = "provider_refusal" if index == 2 else "cyber_refusal"
            with self.subTest(error=type(error).__name__, index=index):
                usage, debug = FakeUsage(), {}
                with (
                    patch.object(model.transport, "request", side_effect=error) as send,
                    patch.object(model.time, "sleep") as sleep,
                    self.assertRaises(type(error)),
                ):
                    model.run_audit(
                        "secret",
                        "verifier",
                        "Verify.",
                        "input",
                        model_name="test",
                        max_output_tokens=100,
                        usage=usage,
                        debug=debug,
                    )
                send.assert_called_once()
                sleep.assert_not_called()
                self.assertEqual(debug["failure_kind"], expected)
                self.assertEqual(debug["turns"][0]["failure_kind"], expected)
                self.assertNotIn("secret", debug["error_message"])
                self.assertEqual(usage.events[-1], ("fail", "token", True))

    def test_terminal_refusals_preserve_usage_and_fail_both_stage_paths(self):
        results = [
            {
                "status": "failed",
                "error": {
                    "message": "This content was flagged for possible cybersecurity risk; Bearer secret"
                },
                "output": [],
            },
            {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "refusal", "refusal": "Declined"}],
                    }
                ],
            },
            claude.response({"stop_reason": "refusal", "content": [], "usage": {}}),
        ]
        for index, result in enumerate(results):
            result.update(id="refused", usage={"input_tokens": 10, "output_tokens": 4})
            expected = "cyber_refusal" if index == 0 else "provider_refusal"
            for tool_loop in (False, True):
                with self.subTest(index=index, tool_loop=tool_loop):
                    usage, debug = FakeUsage(), {}
                    with patch.object(
                        model.transport, "request", return_value=result
                    ) as send:
                        if tool_loop:
                            with self.assertRaisesRegex(ValueError, "did not complete"):
                                model.openai_review(
                                    "secret",
                                    "input",
                                    self.snapshot,
                                    debug,
                                    prompt="Review.",
                                    model="test",
                                    max_output_tokens=100,
                                    usage=usage,
                                )
                        else:
                            _, record = model.run_audit(
                                "secret",
                                "verifier",
                                "Verify.",
                                "input",
                                model_name="test",
                                max_output_tokens=100,
                                usage=usage,
                                debug=debug,
                            )
                            self.assertEqual(record["status"], "failed")
                    send.assert_called_once()
                    stage = debug
                    self.assertEqual(stage["status"], "failed")
                    self.assertEqual(stage["failure_kind"], expected)
                    self.assertEqual(stage["turns"][0]["failure_kind"], expected)
                    self.assertTrue(stage["turns"][0]["usage_known"])
                    self.assertNotIn("secret", stage["error_message"])
                    self.assertEqual(usage.events[-1], ("complete", "token", "refused"))

    def test_classifier_ignores_review_prose_and_reads_historical_provider_errors(self):
        phrase = "This content was flagged for possible cybersecurity risk"
        self.assertIsNone(
            refusals.failure_kind(
                {
                    "status": "failed",
                    "raw_output": phrase,
                    "http_status": 403,
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": phrase}],
                        }
                    ],
                }
            )
        )
        self.assertEqual(
            refusals.failure_kind(
                {
                    "status": "failed",
                    "turns": [{"status": "failed", "error": {"code": "refusal"}}],
                }
            ),
            "provider_refusal",
        )

    def test_transport_retry_is_bounded_and_checks_staleness_before_reserving(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                usage = FakeUsage()
                debug = {}
                states = iter([True, False] if stale else [True] * 3)
                expected = model.StaleReview if stale else TimeoutError
                with (
                    patch.object(
                        model.transport, "request", side_effect=TimeoutError
                    ) as send,
                    patch.object(model.time, "sleep"),
                    self.assertRaises(expected),
                ):
                    model.run_audit(
                        "secret",
                        "verifier",
                        "Verify.",
                        "conversation",
                        model_name="gpt-6-luna",
                        max_output_tokens=100,
                        usage=usage,
                        debug=debug,
                        is_current=lambda states=states: next(states),
                    )
                self.assertEqual(send.call_count, 1 if stale else 3)
                self.assertEqual(len(usage.requests), send.call_count)
                self.assertEqual(len(debug["turns"]), send.call_count)
                self.assertTrue(
                    all(
                        event[-1] is True
                        for event in usage.events
                        if event[0] == "fail"
                    )
                )

    def test_callback_failure_never_retries_a_completed_response(self):
        usage = FakeUsage()
        callback = Mock(side_effect=TimeoutError("local callback failed"))
        with (
            patch.object(
                model.transport, "request", return_value={"id": "paid"}
            ) as send,
            patch.object(model.time, "sleep") as sleep,
            self.assertRaises(TimeoutError),
        ):
            model.request_response(
                "secret",
                {"model": "gpt-6-luna"},
                "verifier",
                callback,
                usage,
            )
        send.assert_called_once()
        sleep.assert_not_called()
        self.assertEqual([event[0] for event in usage.events], ["start", "complete"])

    def test_inspection_limit_returns_final_answer_and_records_skipped_calls(self):
        calls = [
            {
                "type": "function_call",
                "call_id": f"call-{i}",
                "name": name,
                "arguments": json.dumps(args),
            }
            for i, (name, args) in enumerate(
                [
                    ("search_discussions", {"query": "prior change"}),
                    ("search_discussions", {"query": "another change"}),
                    ("read_commit", {"commit": "base", "path": "src/a.cpp"}),
                    ("read_commit", {"commit": "head", "path": "src/a.cpp"}),
                    ("read_file", {"path": "src/a.cpp", "start_line": 1}),
                    ("read_file", {"path": "src/b.cpp", "start_line": 1}),
                ]
            )
        ]
        raw = '{"coverage":{"status":"partial","limitations":["Caller not inspected"]}}'
        results = [
            {
                "id": "tools",
                "status": "completed",
                "output": [{"type": "web_search_call", "action": {"type": "search"}}]
                + calls,
                "usage": {"output_tokens": 30},
            },
            {
                "id": "final",
                "status": "completed",
                "usage": {"output_tokens": 20},
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": raw}],
                    }
                ],
            },
        ]
        debug = {}
        usage = FakeUsage()
        discussion = Mock(
            return_value={"output": "Discussion", "sources": [], "notices": []}
        )
        with (
            patch.object(
                model.transport,
                "request",
                side_effect=results,
            ) as send,
            patch.object(tools, "cite_range", return_value="1: evidence") as read,
            patch.object(
                tools, "read_commit", return_value="Commit evidence"
            ) as history,
        ):
            answer = model.openai_review(
                "secret",
                "patch",
                self.snapshot,
                debug,
                prompt="Review.",
                model="gpt-6-luna",
                max_tool_calls=6,
                max_context_calls=1,
                max_history_calls=1,
                max_web_search_calls_per_response=1,
                tools=model.ARCHAEOLOGY_TOOLS,
                allow_web_search=True,
                discussion_lookup=discussion,
                usage=usage,
                reasoning_effort="xhigh",
                max_output_tokens=25_000,
            )
        self.assertEqual(answer, raw)
        for call in send.call_args_list:
            self.assertNotIn("max_tool_calls", json.loads(call.args[1]))
        self.assertEqual(usage.requests[0]["max_tool_calls"], 1)
        read.assert_called_once()
        history.assert_called_once()
        discussion.assert_called_once()
        final_request = json.loads(send.call_args_list[-1].args[1])
        self.assertEqual(final_request["tool_choice"], "none")
        self.assertEqual(final_request["reasoning"], {"effort": "xhigh"})
        self.assertEqual(final_request["max_output_tokens"], 25_000)
        self.assertIn("Inspection limit reached", final_request["input"][-1]["output"])
        self.assertIn(
            "6 of 6 tool calls, 1 of 1 discussion lookups, 1 of 1 history lookups left",
            final_request["instructions"],
        )
        self.assertIn(
            "0 of 6 tool calls, 0 of 1 discussion lookups, 0 of 1 history lookups left",
            final_request["input"][-1]["output"],
        )
        self.assertEqual(debug["max_tool_calls"], 6)
        self.assertEqual(debug["reasoning_effort"], "xhigh")
        self.assertEqual(debug["max_output_tokens"], 25_000)
        self.assertEqual(debug["tools"][-1]["skipped"], "inspection_limit")
        self.assertNotIn("skipped", debug["tools"][0])
        self.assertEqual(
            debug["limits"],
            {
                "output_tokens": {"limit": 25_000, "used": 30, "hit": False},
                "tool_calls": {"limit": 6, "used": 6, "hit": True},
                "context_calls": {"limit": 1, "used": 1, "hit": True},
                "history_calls": {"limit": 1, "used": 1, "hit": True},
                "web_search_calls_per_response": {"limit": 1, "used": 1, "hit": None},
            },
        )
        self.assertEqual(
            [event[0] for event in usage.events],
            ["start", "complete", "start", "complete"],
        )

    def test_failed_search_request_records_transmitted_payload(self):
        debug = {}
        error = urllib.error.HTTPError("url", 400, "rejected", {}, None)
        with (
            patch.object(model.transport, "request", side_effect=error) as send,
            self.assertRaises(urllib.error.HTTPError),
        ):
            model.openai_review(
                "secret",
                "patch",
                self.snapshot,
                debug,
                prompt="Review.",
                model="gpt-6-luna",
                max_output_tokens=model.MAX_OUTPUT_TOKENS,
                tools=model.ARCHAEOLOGY_TOOLS,
                allow_web_search=True,
            )
        payload = send.call_args.args[1]
        self.assertNotIn("max_tool_calls", json.loads(payload))
        self.assertEqual(debug["turns"][0]["request_bytes"], len(payload))
        self.assertEqual(
            debug["turns"][0]["request_sha256"], hashlib.sha256(payload).hexdigest()
        )

    def test_invalid_answer_gets_one_correction_that_must_improve_it(self):
        def response(text, status="completed"):
            return {
                "id": text,
                "status": status,
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                    }
                ],
                "usage": {"output_tokens": 1},
            }

        problems = {"good": [], "bad": ["a: omitted", "b: omitted"], "half": ["a: x"]}
        for first, second, expected, requests in (
            ("good", None, "good", 1),
            ("bad", response("good"), "good", 2),
            ("bad", response("half"), "half", 2),
            ("half", response("bad"), "half", 2),
            ("bad", response("good", "incomplete"), "bad", 2),
            ("bad", urllib.error.HTTPError("u", 400, "no", {}, None), "bad", 2),
        ):
            with self.subTest(first=first, second=second):
                debug = {}
                with patch.object(
                    model.transport, "request", side_effect=[response(first), second]
                ) as send:
                    answer = model.openai_review(
                        "secret",
                        "patch",
                        self.snapshot,
                        debug,
                        prompt="Review.",
                        model="gpt-6-luna",
                        max_output_tokens=1000,
                        first_tool_required=False,
                        stage_name="verifier",
                        check_answer=problems.__getitem__,
                    )
                self.assertEqual(answer, expected)
                self.assertEqual(send.call_count, requests)
                self.assertEqual(len(debug["turns"]), requests)
                self.assertEqual(debug["status"], "completed")
                if requests == 2:
                    payload = json.loads(send.call_args.args[1])
                    self.assertEqual(payload["tool_choice"], "none")
                    self.assertIn(problems[first][0], json.dumps(payload["input"][-1]))
                    self.assertFalse(debug["limits"]["tool_calls"]["hit"])
                    self.assertEqual(debug["correction"]["accepted"], expected != first)

    def test_stale_review_between_turns_does_not_start_again(self):
        call = {
            "type": "function_call",
            "call_id": "call-1",
            "name": "read_file",
            "arguments": '{"path":"src/a.cpp","start_line":1}',
        }
        first = {
            "id": "response-tool",
            "model": "gpt-6-luna",
            "status": "completed",
            "output": [call],
            "usage": {"input_tokens": 10, "output_tokens": 2},
        }
        debug = {}
        usage = FakeUsage()
        states = iter([True, False])
        with (
            patch.object(model.transport, "request", return_value=first) as send,
            patch.object(tools, "cite_range", return_value="1: content"),
            self.assertRaises(model.StaleReview),
        ):
            model.openai_review(
                "secret",
                "patch",
                self.snapshot,
                debug,
                prompt="Review.",
                model="gpt-6-luna",
                max_output_tokens=model.MAX_OUTPUT_TOKENS,
                usage=usage,
                max_tool_calls=1,
                is_current=lambda: next(states),
            )
        send.assert_called_once()
        self.assertEqual([event[0] for event in usage.events], ["start", "complete"])
        self.assertEqual(debug["limits"]["tool_calls"]["used"], 1)
        self.assertEqual(debug["limits"]["output_tokens"]["used"], 2)
        self.assertFalse(debug["limits"]["tool_calls"]["hit"])

    def test_claude_uses_auto_tools_preserves_thinking_and_requires_inspection(self):
        thinking = {
            "type": "thinking",
            "thinking": "Inspect source",
            "signature": "opaque-signed-thinking",
        }
        first = model.claude.response(
            {
                "stop_reason": "tool_use",
                "content": [
                    thinking,
                    {
                        "type": "tool_use",
                        "id": "call-1",
                        "name": "read_file",
                        "input": {"path": "src/a.cpp", "start_line": 1},
                    },
                ],
            }
        )
        final = {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": '{"findings":[]}'}],
                }
            ],
        }
        options = {
            "prompt": "Inspect code before returning findings.",
            "model": "claude-opus-5-5",
            "reasoning_effort": "xhigh",
            "max_output_tokens": 64_000,
            "max_tool_calls": 1,
            "first_tool_required": True,
        }
        with (
            patch.object(
                model.transport,
                "request",
                side_effect=[first, final],
            ) as send,
            patch.object(tools, "cite_range", return_value="1: evidence") as read,
        ):
            answer = model.openai_review("proxy-key", "patch", self.snapshot, **options)
        self.assertEqual(json.loads(answer), {"findings": []})
        read.assert_called_once()
        sent = [json.loads(call.args[1]) for call in send.call_args_list]
        self.assertEqual(
            [request["tool_choice"] for request in sent],
            [{"type": "auto"}, {"type": "none"}],
        )
        self.assertEqual(sent[0]["output_config"]["effort"], "xhigh")
        self.assertEqual(sent[1]["messages"][1]["content"][0], thinking)
        self.assertEqual(sent[1]["messages"][-1]["content"][0]["type"], "tool_result")

        with (
            patch.object(model.transport, "request", return_value=final) as send,
            self.assertRaisesRegex(ValueError, "without inspecting"),
        ):
            model.openai_review("proxy-key", "patch", self.snapshot, **options)
        send.assert_called_once()

        # With room for a follow-up turn, Claude is nudged once to inspect code.
        nudge_options = {**options, "max_tool_calls": 2}
        with (
            patch.object(
                model.transport,
                "request",
                side_effect=[final, first, final],
            ) as send,
            patch.object(tools, "cite_range", return_value="1: evidence") as read,
        ):
            answer = model.openai_review(
                "proxy-key", "patch", self.snapshot, **nudge_options
            )
        self.assertEqual(json.loads(answer), {"findings": []})
        read.assert_called_once()
        self.assertEqual(send.call_count, 3)

    def test_audit_output_limit_preserves_partial_usage(self):
        result = {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "usage": {"output_tokens": 100},
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "Partial review"}],
                }
            ],
        }
        debug = {}
        with patch.object(model.transport, "request", return_value=result):
            answer, record = model.run_audit(
                "secret",
                "router",
                "Review.",
                "patch",
                model_name="gpt-6-luna",
                max_output_tokens=100,
                debug=debug,
            )
        self.assertEqual(answer, "Partial review")
        self.assertEqual(
            debug["limits"],
            {
                "output_tokens": {"limit": 100, "used": 100, "hit": True},
            },
        )
        self.assertEqual(record["limits"], debug["limits"])

        usage = FakeUsage()
        debug = {}
        with (
            patch.object(model.transport, "request", return_value=result) as send,
            self.assertRaisesRegex(ValueError, "did not complete"),
        ):
            model.openai_review(
                "secret",
                "patch",
                self.snapshot,
                debug,
                prompt="Review.",
                model="gpt-6-luna",
                max_output_tokens=100,
                usage=usage,
            )
        send.assert_called_once()
        self.assertEqual([event[0] for event in usage.events], ["start", "complete"])
        self.assertEqual(debug["status"], "incomplete")
        self.assertEqual(debug["raw_output"], "Partial review")
        self.assertEqual(debug["turns"][0]["output_tokens"], 100)

    def test_connection_failure_records_sanitized_error_message(self):
        debug = {}
        error = ConnectionError(
            "Model stream connection failed: Cannot connect to https://user:secret@proxy.invalid:8443/v1 Bearer secret"
        )
        with (
            patch.object(model.transport, "request", side_effect=error),
            patch.object(model.time, "sleep"),
            self.assertRaises(ConnectionError),
        ):
            model.run_audit(
                "secret",
                "router",
                "Route.",
                "patch",
                model_name="gpt-6-luna",
                max_output_tokens=100,
                debug=debug,
            )
        self.assertEqual(debug["error"], "ConnectionError")
        self.assertIn("proxy.invalid:8443", debug["error_message"])
        self.assertNotIn("secret", debug["error_message"])
        self.assertEqual(debug["turns"][-1]["error_message"], debug["error_message"])
        direct = model.request_failure_record(
            {"model": "gpt-6-luna"},
            TimeoutError("stage deadline expired with Bearer tok123"),
        )
        self.assertIn("stage deadline expired", direct["error_message"])
        self.assertNotIn("tok123", direct["error_message"])

    def test_schema_enforcement_failed_retries_discarding_partial_response(self):
        failed = claude.response(
            {
                "id": "msg_partial",
                "model": "claude-opus-5-6",
                "stop_reason": "schema_enforcement_failed",
                "content": [{"type": "text", "text": '{"findings":[{"title":"x"'}],
                "usage": {"input_tokens": 50, "output_tokens": 12},
            }
        )
        succeeded = claude.response(
            {
                "id": "msg_ok",
                "model": "claude-opus-5-6",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": '{"findings":[]}'}],
                "usage": {"input_tokens": 50, "output_tokens": 8},
            }
        )
        usage = FakeUsage()
        debug = {}
        payloads = []

        def fake_request(url, payload, api_key, timeout, is_cancelled=None):
            payloads.append(payload)
            return failed if len(payloads) == 1 else succeeded

        with (
            patch.object(model.transport, "request", side_effect=fake_request),
            patch.object(model.time, "sleep") as sleep,
        ):
            answer = model.openai_review(
                "secret",
                "patch",
                self.snapshot,
                debug,
                prompt="Review.",
                model="claude-opus-5-6",
                max_output_tokens=100,
                first_tool_required=False,
                usage=usage,
            )
        self.assertEqual(answer, '{"findings":[]}')
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads[0], payloads[1])
        sleep.assert_called_once_with(1)
        self.assertEqual(
            usage.events,
            [
                ("start", "independent", "claude-opus-5-6"),
                ("complete", "token", "msg_partial"),
                ("start", "independent", "claude-opus-5-6"),
                ("complete", "token", "msg_ok"),
            ],
        )
        self.assertEqual(debug["status"], "completed")
        self.assertEqual(len(debug["turns"]), 2)
        self.assertTrue(debug["turns"][0]["retry"])
        self.assertEqual(
            debug["turns"][0]["incomplete_reason"], "schema_enforcement_failed"
        )
        self.assertEqual(debug["turns"][1]["response_id"], "msg_ok")


if __name__ == "__main__":
    unittest.main()
