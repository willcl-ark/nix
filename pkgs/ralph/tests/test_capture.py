import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from ralph import artifacts, model
from ralph.usage import Ledger, RequestUsage


class CaptureTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "usage.sqlite3"
        self.root = self.path.parent / "evidence" / "objects"
        self.ledger = Ledger(self.path)

    def rows(self):
        with self.ledger._connection() as db:
            return db.execute(
                "SELECT status,attempt_id,call_id,request_sha256,response_sha256 "
                "FROM requests LEFT JOIN request_evidence USING(token) "
                "ORDER BY requests.rowid"
            ).fetchall()

    def test_capture_is_opt_in(self):
        usage = RequestUsage(self.ledger, "review")
        usage.complete(usage.start("one", {"model": "gpt"}), {"id": "example"})
        self.assertEqual(self.rows(), [("completed", None, None, None, None)])
        self.assertFalse(self.root.exists())

    def test_retries_share_call_but_distinct_attempts_keep_their_outcomes(self):
        usage = RequestUsage(self.ledger, "review", capture=True)
        other = RequestUsage(self.ledger, "review", capture=True)
        data = {"model": "gpt", "instructions": "Review"}
        result = {"id": "r", "status": "completed", "usage": {"input_tokens": 12}}
        bad_schema = {
            "id": "i",
            "status": "incomplete",
            "incomplete_details": {"reason": "schema_enforcement_failed"},
        }
        rejected = urllib.error.HTTPError("url", 429, "busy", {}, None)
        with (
            patch.object(model.time, "sleep"),
            patch.object(
                model.transport,
                "request",
                side_effect=[rejected, bad_schema, result, result],
            ),
        ):
            model.request_response("secret", data, "stage", usage=usage)
            model.request_response("secret", data, "stage", usage=other)
        rows = self.rows()
        self.assertEqual(
            [r[0] for r in rows], ["failed", "completed", "completed", "duplicate"]
        )
        self.assertEqual(
            [r[1] for r in rows], [usage.attempt_id] * 3 + [other.attempt_id]
        )
        self.assertNotEqual(usage.attempt_id, other.attempt_id)
        self.assertEqual(len({r[2] for r in rows[:3]}), 1)
        self.assertNotEqual(rows[2][2], rows[3][2])
        self.assertEqual(len({r[3] for r in rows}), 1)
        self.assertIsNone(rows[0][4])
        self.assertTrue(rows[1][4])
        self.assertNotEqual(rows[1][4], rows[2][4])
        self.assertEqual(rows[2][4], rows[3][4])
        self.assertEqual(usage.summary()["tokens"]["input_tokens"], 12)

    def test_only_visible_conversation_fields_survive_round_trip(self):
        usage = RequestUsage(self.ledger, "review", capture=True)
        call = {
            "type": "function_call",
            "name": "read",
            "call_id": "c",
            "arguments": "{}",
        }
        output = {"type": "function_call_output", "call_id": "c", "output": "source"}
        user = {"role": "user", "content": "changes"}
        assistant = {
            "type": "message",
            "role": "assistant",
            "claude_content": [{"type": "thinking", "thinking": "PRIVATE"}],
            "content": [
                {"type": "output_text", "text": "answer", "signature": "PRIVATE"}
            ],
        }
        private = {"type": "reasoning", "encrypted_content": "PRIVATE"}
        request = {
            "model": "gpt",
            "instructions": "inspect",
            "input": [user, private, assistant, call, output],
            "headers": {"Authorization": "PRIVATE"},
        }
        token = usage.start("stage", request)
        self.assertEqual(self.rows()[0][0], "pending")
        usage.complete(
            token,
            {
                "output": [private, assistant, call],
                "error": {"code": "refusal", "message": "PRIVATE"},
            },
        )
        row = self.rows()[0]
        req, res = [artifacts.get(self.root, digest) for digest in row[3:]]
        self.assertNotIn("PRIVATE", json.dumps([req, res]))
        self.assertEqual(req["input"][-2:], [call, output])
        self.assertEqual(res["output"][0]["content"][0]["text"], "answer")
        self.assertEqual(res["output"][1], call)
        self.assertEqual(res["failure_kind"], "provider_refusal")

    def test_unavailable_object_storage_preserves_ledger_and_logs_no_content(self):
        usage = RequestUsage(self.ledger, "review", capture=True)
        with (
            patch("ralph.artifacts.put", side_effect=OSError("PRIVATE")),
            self.assertLogs(level="WARNING") as logs,
        ):
            token = usage.start("stage", {"model": "gpt"})
            self.assertTrue(usage.complete(token, {"id": "r"}))
        self.assertNotIn("PRIVATE", str(logs.output))
        row = self.rows()[0]
        self.assertEqual(row[:2], ("completed", usage.attempt_id))
        self.assertEqual(row[3:], (None, None))
