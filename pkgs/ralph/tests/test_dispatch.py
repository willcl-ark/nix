import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ralph import agy, dispatch, model


def _write_fake_agy(directory, body):
    script = Path(directory) / "fake-agy"
    script.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


class DispatchTests(unittest.TestCase):
    def test_target_resolves_provider_and_transport(self):
        openai = dispatch.DispatchTarget(model="gpt-6.2-sol", backend="http")
        self.assertEqual(openai.provider, "openai")
        self.assertEqual(openai.transport, "openai_responses")

        claude = dispatch.DispatchTarget(model="claude-opus-5-6", backend="http")
        self.assertEqual(claude.provider, "claude")
        self.assertEqual(claude.transport, "claude_messages")

        gemini = dispatch.DispatchTarget(model="gemini-4-neon-high", backend="agy")
        self.assertEqual(gemini.provider, "gemini")
        self.assertEqual(gemini.transport, "agy")

    def test_require_backend_raises_when_agy_missing(self):
        with self.assertRaises(dispatch.BackendUnavailable):
            dispatch.require_backend("agy", None)
        dispatch.require_backend("http", None)

    def test_dispatch_review_routes_http_and_agy(self):
        http_target = dispatch.DispatchTarget(
            model="gpt-6.2-sol",
            backend="http",
            reasoning_effort="high",
            max_output_tokens=16000,
        )
        with patch.object(model, "openai_review", return_value='{"ok": true}') as run:
            result = dispatch.dispatch_review(
                stage_name="independent",
                input_text="diff",
                snapshot=object(),
                target=http_target,
                prompt="prompt",
                tools=[],
                max_tool_calls=12,
                response_schema={"type": "object"},
                api_key="key",
                api_base="http://127.0.0.1:8317/v1",
                record={},
            )
        self.assertEqual(result, '{"ok": true}')
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["model"], "gpt-6.2-sol")
        self.assertEqual(run.call_args.kwargs["api_base"], "http://127.0.0.1:8317/v1")

        agy_target = dispatch.DispatchTarget(
            model="gemini-4-neon-high",
            backend="agy",
            reasoning_effort="high",
            max_output_tokens=25000,
        )
        with patch.object(agy, "agy_review", return_value='{"ok": true}') as run_agy:
            result = dispatch.dispatch_review(
                stage_name="state",
                input_text="diff",
                snapshot=object(),
                target=agy_target,
                prompt="prompt",
                tools=[],
                max_tool_calls=12,
                response_schema={"type": "object"},
                api_key="key",
                agy_executable="/bin/fake-agy",
                record={},
            )
        self.assertEqual(result, '{"ok": true}')
        run_agy.assert_called_once()
        self.assertEqual(run_agy.call_args.kwargs["model"], "gemini-4-neon-high")

    def test_dispatch_audit_supports_agy_no_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            observed = Path(tmp) / "observed.json"
            fake = _write_fake_agy(
                tmp,
                f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
settings = json.loads(Path(args[args.index("--settings") + 1]).read_text())
Path({str(observed)!r}).write_text(json.dumps({{
    "model": args[args.index("--model") + 1],
    "effort": args[args.index("--effort") + 1],
    "allow": settings["permissions"]["allow"],
    "deny": settings["permissions"]["deny"],
    "has_add_dir": "--add-dir" in args,
}}))
print(json.dumps({{"event": "init", "conversation_id": "audit-1"}}))
print(json.dumps({{"event": "result", "result": {{
    "conversation_id": "audit-1",
    "status": "SUCCESS",
    "duration_seconds": 0.5,
    "num_turns": 1,
    "structured_output": {{"mapped": []}},
    "usage": {{"input_tokens": 50, "output_tokens": 10}},
}}}}))
""",
            )
            debug = {}
            target = dispatch.DispatchTarget(
                model="gemini-helium-low",
                backend="agy",
                reasoning_effort="low",
                max_output_tokens=4000,
            )
            answer, response = dispatch.dispatch_audit(
                stage_name="feedback",
                prompt="Map feedback",
                input_text="{}",
                target=target,
                response_schema={"type": "object", "properties": {"mapped": {"type": "array"}}},
                api_key="key",
                agy_executable=fake,
                debug=debug,
            )
            self.assertEqual(json.loads(answer), {"mapped": []})
            self.assertEqual(response["status"], "completed")
            self.assertEqual(debug["backend"], "agy")
            self.assertEqual(len(debug["turns"]), 1)
            seen = json.loads(observed.read_text())
            self.assertEqual(seen["model"], "gemini-helium-low")
            self.assertEqual(seen["allow"], [])
            self.assertIn("command(*)", seen["deny"])
            self.assertFalse(seen["has_add_dir"])


if __name__ == "__main__":
    unittest.main()
