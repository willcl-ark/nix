import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ralph import artifacts, usage

from ralph_service import evidence


def review():
    return {
        "schema_version": 1,
        "engine": {"name": "current"},
        "head_sha": "head",
        "merge_sha": "merge",
        "run": {"review_id": "pr:core:7:42:1", "status": "completed"},
        "output": {
            "schema_version": 2,
            "data": {"schema_version": 2},
            "exports": {"findings": []},
        },
    }


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "usage.sqlite3"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)

    def test_save_without_requests_indexes_validated_results(self):
        result = review()
        result["run"]["report_id"] = "report"
        finding = {"id": "finding:1", "title": "Missing update", "severity": "major"}
        result["output"]["exports"]["findings"].append(finding)
        candidate_ids = ["tests:1", "review:1"]
        verified = {"candidate_ids": candidate_ids, "disposition": "supported"}
        published = {**verified, "disposition": "publish", "finding": finding}
        result["output"]["data"].update(
            stages={
                "verifier": {"status": "completed", "decisions": [verified]},
                "tests": {
                    "status": "completed",
                    "model": "m",
                    "raw_output": "x" * 200000,
                },
            },
            candidate_sources={"tests:1": "tests"},
            challenges=[
                {"candidate_id": "tests:1", "outcome": "unresolved", "reason": "why"}
            ],
            judge_decisions=[published],
            decisions=[published],
        )
        digest = evidence.save(self.path, "a", result)
        self.assertEqual(evidence.save(self.path, "a", result), digest)
        self.assertEqual(
            artifacts.get(self.path.parent / "evidence" / "objects", digest), result
        )
        self.assertEqual(
            self.db.execute(
                "SELECT attempt_id, report_id, head_sha, merge_sha, result_sha256 "
                "FROM review_attempts"
            ).fetchall(),
            [("a", "report", "head", "merge", digest)],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT name, model FROM review_stages WHERE model IS NOT NULL"
            ).fetchall(),
            [("tests", "m")],
        )
        self.assertEqual(
            self.db.execute("SELECT source, outcome FROM review_challenges").fetchall(),
            [("tests", "unresolved")],
        )
        self.assertEqual(
            self.db.execute("SELECT finding_id, title FROM review_findings").fetchall(),
            [("finding:1", "Missing update")],
        )
        rows = self.db.execute(
            "SELECT phase, disposition, candidate_ids, finding_id "
            "FROM review_decisions ORDER BY phase"
        )
        self.assertEqual(
            [
                (phase, disposition, json.loads(ids), fid)
                for phase, disposition, ids, fid in rows
            ],
            [
                ("final", "publish", candidate_ids, "finding:1"),
                ("verifier", "supported", candidate_ids, None),
            ],
        )
        self.assertNotIn("x" * 100, "\n".join(self.db.iterdump()))
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_retry_preserves_failure_and_distinguishes_missing_exports(self):
        failed = review()
        failed["run"].update(status="failed", attempt=failed.pop("output")["data"])
        failed["run"]["attempt"]["stages"] = {
            "audit": {"status": "failed", "failure_kind": "provider_refusal"}
        }
        evidence.save(self.path, "first", failed)
        retry = review()
        retry["run"]["skipped"] = True
        retry["output"]["data"]["challenges"] = []
        evidence.save(self.path, "second", retry)
        with self.assertRaisesRegex(ValueError, "first"):
            evidence.save(self.path, "first", retry)
        self.assertEqual(
            self.db.execute(
                "SELECT status, skipped, finding_count, challenge_count "
                "FROM review_attempts ORDER BY attempt_id"
            ).fetchall(),
            [("failed", 0, None, None), ("completed", 1, 0, 0)],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT attempt_id, failure_kind FROM review_stages"
            ).fetchall(),
            [("first", "provider_refusal")],
        )

    def test_interrupted_verification_and_skipped_judgment(self):
        result = review()
        data = result["output"]["data"]
        decisions = [{"candidate_ids": ["a:1"], "disposition": "refuted"}]
        data.update(
            stages={"verifier": {"status": "completed", "decisions": decisions}},
            decisions=decisions,
        )
        result["run"].update(status="superseded", attempt=data)
        result.pop("output")
        evidence.save(self.path, "first", result)
        data["stages"]["judge"] = {"status": "skipped"}
        data["decisions"] = data["judge_decisions"] = [
            {"candidate_ids": ["a:1"], "disposition": "drop"}
        ]
        evidence.save(self.path, "second", result)
        self.assertEqual(
            self.db.execute(
                "SELECT attempt_id, phase, disposition FROM review_decisions "
                "ORDER BY attempt_id, phase"
            ).fetchall(),
            [
                ("first", "verifier", "refuted"),
                ("second", "final", "drop"),
                ("second", "verifier", "refuted"),
            ],
        )

    def test_failed_indexing_cannot_leave_partial_attempt(self):
        evidence.save(self.path, "existing", review())
        broken = review()
        broken["output"]["data"]["challenges"] = [
            {"candidate_id": "a:1", "outcome": "unresolved", "reason": "why"}
        ] * 2
        with self.assertRaises(sqlite3.IntegrityError):
            evidence.save(self.path, "broken", broken)
        self.assertEqual(
            self.db.execute("SELECT attempt_id FROM review_attempts").fetchall(),
            [("existing",)],
        )

    def test_migration_is_part_of_callers_transaction(self):
        self.db.execute("BEGIN")
        evidence.install(self.db)
        evidence.insert(self.db, "a", review(), "1" * 64)
        self.db.rollback()
        self.assertEqual(
            self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall(),
            [],
        )


class ResolveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "usage.sqlite3"
        self.job = dict(repo_id="core", number=7, job_id=42, generation=1, head="head")
        self.result = review()
        self.usage = usage.RequestUsage(
            usage.Ledger(self.path), "pr:core:7:42:1", capture=True
        )
        self.result["run"].update(
            attempt_id=self.usage.attempt_id,
            report_id="7-head-42-1",
            usage={"request_count": 999},
            attempt={"secret": "PRIVATE"},
        )
        self.result["content"] = "Canonical review"
        self.result["run"]["review_feedback"] = {"details": "PRIVATE"}
        self.result["engine"]["config"] = {"prompts": {"system": "PRIVATE"}}
        self.digest = evidence.save(self.path, self.usage.attempt_id, self.result)
        self.result["run"]["report_url"] = "https://example.org/report"

    def test_receipt_resolves_exact_attempt_and_its_own_usage(self):
        token = self.usage.start("verifier", {"model": "test"})
        self.usage.complete(token, {"id": "one", "usage": {"output_tokens": 42}})
        receipt = evidence.receipt(self.result)
        self.assertNotIn("content", receipt)
        self.assertNotIn("attempt", receipt["run"])
        other = {**self.result, "run": {**self.result["run"], "attempt_id": "other"}}
        evidence.save(self.path, "other", other)
        saved = evidence.resolve(self.root, receipt, **self.job)
        self.assertEqual(saved["content"], "Canonical review")
        self.assertNotIn("PRIVATE", json.dumps(saved))
        self.assertEqual(saved["run"]["usage"]["request_count"], 1)
        self.assertEqual(saved["run"]["usage"]["tokens"]["output_tokens"], 42)
        self.assertEqual(saved["run"]["report_url"], "https://example.org/report")
        with self.assertRaises(evidence.EvidenceError):
            evidence.resolve(self.root, review(), indexed=True, **self.job)

    def test_bad_binding_cannot_fall_back_to_embedded_content(self):
        for key, value in (("repo_id", "gui"), ("generation", 2), ("head", "other")):
            with self.subTest(key=key), self.assertRaises(evidence.EvidenceError):
                evidence.resolve(self.root, self.result, **{**self.job, key: value})
        with self.assertRaises(evidence.EvidenceError):
            evidence.resolve(
                self.root, {**self.result, "merge_sha": "other"}, **self.job
            )
        self.result["run"]["attempt_id"] = "missing"
        with self.assertRaises(evidence.EvidenceError):
            evidence.resolve(self.root, self.result, **self.job)

    def test_corrupt_object_does_not_expose_contents(self):
        path = next(self.root.rglob(f"{self.digest}.json.gz"))
        path.write_bytes(b"PRIVATE")
        with self.assertRaises(evidence.EvidenceError) as caught:
            evidence.resolve(self.root, self.result, **self.job)
        self.assertNotIn("PRIVATE", str(caught.exception))
