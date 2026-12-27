import json
from pathlib import Path
import tempfile
import unittest

from migrations.import_traces import migrate
from ralph import usage
from ralph_service import db


class ImportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.traces = self.state / "review-traces"
        self.traces.mkdir()
        self.ledger = self.state / "usage.sqlite3"
        usage.Ledger(self.ledger).start("review", "model", "pr:7:10:2")
        with db.connection(self.state / "jobs.sqlite3", write=True) as conn:
            conn.execute(
                "CREATE TABLE jobs (repo_id, number, id, generation, head, merge_sha, review_result)"
            )
            conn.execute(
                "INSERT INTO jobs VALUES ('core', 7, 10, 2, 'abc', NULL, '{}')"
            )
        self.result = {
            "pr": 7,
            "engine": {"name": "current"},
            "schema_version": 1,
            "head_sha": "abc",
            "run": {"review_id": "pr:7:10:2", "status": "completed"},
            "output": {"schema_version": 2, "data": {"schema_version": 2}},
        }

    def test_replay_imports_only_identified_current_traces(self):
        (self.traces / "old.json").write_text("{}")
        (self.traces / "broken.json").write_text("{")
        (self.traces / "review.json").write_text(json.dumps(self.result))
        (self.state / "7-abc-10-2.json").write_text(
            json.dumps(
                {"head": "abc", "report_id": "7-abc-10-2", "status": "completed"}
            )
        )
        for _ in range(2):
            self.assertEqual(
                migrate(self.state, self.state),
                {"unsupported": 1, "invalid_json": 1, "verified": 1},
            )
        with db.readonly(self.ledger, row_factory=None) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT review_id, report_id FROM review_attempts"
                ).fetchall(),
                [("pr:7:10:2", "7-abc-10-2")],
            )
            self.assertEqual(
                conn.execute("SELECT status FROM requests").fetchall(), [("pending",)]
            )
            self.assertEqual(
                conn.execute("SELECT * FROM request_evidence").fetchall(), []
            )

    def test_mismatched_head_aborts(self):
        self.result["head_sha"] = "different"
        (self.traces / "review.json").write_text(json.dumps(self.result))
        with self.assertRaisesRegex(ValueError, "Job mismatch"):
            migrate(self.state, self.state)

    def test_superseded_result_has_no_invented_report(self):
        (self.traces / "review.json").write_text(json.dumps(self.result))
        self.assertEqual(migrate(self.state, self.state), {"verified": 1})
        with db.readonly(self.ledger) as conn:
            self.assertIsNone(
                conn.execute("SELECT report_id FROM review_attempts").fetchone()[0]
            )
