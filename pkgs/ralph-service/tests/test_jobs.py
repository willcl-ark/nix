import json
import sqlite3
import tempfile
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ralph_service import jobs

ENGINE = {
    "name": "current",
    "code_sha256": "a" * 64,
    "config_sha256": "b" * 64,
    "config": {},
}


class JobStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "jobs.sqlite"
        self.store = jobs.JobStore(self.path)

    def enqueue(self, head="a" * 40, *, force=False):
        return self.store.enqueue(
            42, "master", head, "synchronize", force, engine_identity=ENGINE
        )

    def test_queued_work_survives_restart_and_duplicate_event_coalesces(self):
        self.assertTrue(self.enqueue())
        self.assertFalse(self.enqueue())
        reopened = jobs.JobStore(self.path)
        self.assertEqual(reopened.active_attempts(), [])
        job = reopened.claim()
        self.assertEqual(
            (job["number"], job["head"], job["generation"]), (42, "a" * 40, 1)
        )
        self.assertTrue(reopened.complete(job))
        self.assertTrue(reopened.release_attempt(job["id"], job["token"]))
        self.assertFalse(
            reopened.enqueue(
                42, "master", "a" * 40, "synchronize", engine_identity=ENGINE
            )
        )
        alternate = {**ENGINE, "name": "narrative", "config_sha256": "c" * 64}
        self.assertFalse(
            reopened.enqueue(
                42, "master", "a" * 40, "synchronize", engine_identity=alternate
            )
        )
        self.assertIsNone(reopened.claim())
        self.assertTrue(
            reopened.enqueue(
                42,
                "master",
                "a" * 40,
                "synchronize",
                True,
                engine_identity=alternate,
            )
        )
        alternate_job = reopened.claim()
        self.assertEqual(
            (alternate_job["generation"], alternate_job["engine_identity"]),
            (2, alternate),
        )

    def test_retarget_supersedes_same_head(self):
        self.enqueue()
        job = self.store.claim()
        self.assertTrue(
            self.store.enqueue(
                42, "release", job["head"], "edited", engine_identity=ENGINE
            )
        )
        self.assertFalse(self.store.is_current(job))

    def test_retry_reuses_merge_but_forced_review_starts_fresh(self):
        self.store.retry_base_seconds = 0
        self.enqueue()
        job = self.store.claim()
        self.assertTrue(self.store.pin_merge(job, "b" * 40, "d" * 40))
        self.assertEqual(self.store.retry(job, TimeoutError()), "retry")
        self.store.release_attempt(job["id"], job["token"])
        retry = self.store.claim()
        self.assertEqual((retry["base_sha"], retry["merge_sha"]), ("b" * 40, "d" * 40))
        self.store.complete(retry)
        self.store.release_attempt(retry["id"], retry["token"])
        self.enqueue(force=True)
        fresh = self.store.claim()
        self.assertIsNone(fresh["merge_sha"])
        self.assertIsNone(fresh["base_sha"])

    def test_same_head_hints_preserve_pending_running_and_retry_work(self):
        self.enqueue()
        alternate = {**ENGINE, "config_sha256": "c" * 64}

        def reconcile():
            self.store.reconcile_hint(
                42, "master", "synchronized", engine_identity=alternate
            )
            hint = self.store.claim_reconciliation()
            self.assertTrue(self.store.finish_reconciliation(hint, "master", "a" * 40))

        reconcile()
        job = self.store.claim()
        self.assertEqual(job["generation"], 1)
        self.assertEqual(job["base_ref"], "master")
        self.assertEqual(job["engine_identity"], ENGINE)
        reconcile()
        self.assertTrue(self.store.is_current(job))
        self.assertEqual(self.store.retry(job, TimeoutError()), "retry")
        with self.store._connection() as db:
            before = dict(
                db.execute("SELECT * FROM jobs WHERE id = ?", (job["id"],)).fetchone()
            )
        reconcile()
        with self.store._connection() as db:
            after = dict(
                db.execute("SELECT * FROM jobs WHERE id = ?", (job["id"],)).fetchone()
            )
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
        self.assertEqual(before, after)

    def test_newer_head_is_not_lost_when_older_claim_completes(self):
        self.enqueue()
        old = self.store.claim()
        self.assertTrue(self.enqueue("b" * 40))
        self.assertFalse(self.store.is_current(old))
        self.assertIsNone(self.store.claim())
        self.assertTrue(self.store.complete(old))
        self.assertIsNone(self.store.claim())
        self.store.release_attempt(old["id"], old["token"])
        new = self.store.claim()
        self.assertEqual((new["head"], new["generation"]), ("b" * 40, 2))

    def test_recover_releases_claim_and_rejects_stale_token(self):
        self.enqueue()
        old = self.store.claim()
        restarted = jobs.JobStore(self.path, retry_base_seconds=0)
        self.assertEqual(len(restarted.active_attempts()), 1)
        self.assertIsNone(restarted.claim())
        self.assertTrue(restarted.release_attempt(old["id"], old["token"]))
        new = restarted.claim()
        self.assertEqual(new["id"], old["id"])
        self.assertNotEqual(new["token"], old["token"])
        self.assertFalse(restarted.save_result(old, {"content": "old"}))
        self.assertFalse(restarted.complete(old))
        self.assertIsNone(restarted.retry(old, "stale"))
        self.assertTrue(restarted.complete(new))

    def test_completed_and_retrying_workers_hold_capacity_until_unit_exit(self):
        store = jobs.JobStore(self.path, global_limit=1, retry_base_seconds=0)
        self.enqueue()
        old = store.claim()
        self.assertEqual(store.retry(old, TimeoutError()), "retry")
        self.assertIsNone(store.claim())
        self.assertEqual(store.active_attempts()[0]["attempt_token"], old["token"])
        self.assertFalse(store.release_attempt(old["id"], "wrong-token"))
        store.release_attempt(old["id"], old["token"])
        new = store.claim()
        self.assertNotEqual(new["token"], old["token"])
        self.assertFalse(store.release_attempt(old["id"], old["token"]))
        store.complete(new)
        self.enqueue("b" * 40)
        self.assertIsNone(store.claim())
        store.release_attempt(new["id"], new["token"])
        self.assertEqual(store.claim()["head"], "b" * 40)

    def test_dead_worker_with_saved_result_retries_publication(self):
        self.store.retry_base_seconds = 0
        self.enqueue()
        job = self.store.claim()
        result = {"content": "saved before publication"}
        self.store.save_result(job, result)
        self.store.release_attempt(job["id"], job["token"])
        self.assertIsNone(self.store.claim())
        with self.store._connection(write=True) as db:
            db.execute("UPDATE jobs SET next_attempt = 0")
        retried = self.store.claim()
        self.assertEqual(retried["review_result"], result)
        self.assertNotEqual(retried["token"], job["token"])

    def test_publication_does_not_use_or_wait_for_review_capacity(self):
        store = jobs.JobStore(
            self.path,
            global_limit=1,
            repository_limits={"core": 1},
            retry_base_seconds=0,
        )
        self.enqueue()
        publishing = store.claim()
        store.enqueue(43, "master", "b" * 40, "opened", engine_identity=ENGINE)
        self.assertIsNone(store.claim())
        store.save_result(publishing, {"content": "saved"})
        review = store.claim()
        self.assertEqual(review["number"], 43)
        store.enqueue(44, "master", "c" * 40, "opened", engine_identity=ENGINE)
        self.assertIsNone(store.claim())

        store.release_attempt(publishing["id"], publishing["token"])
        with store._connection(write=True) as db:
            db.execute("UPDATE jobs SET next_attempt = 0")
        self.assertEqual(store.claim()["id"], publishing["id"])
        # The PR still has only one worker, and the review cap still applies.
        self.assertIsNone(store.claim())

    def test_publication_retries_slowly_for_a_day_before_failing(self):
        self.enqueue()
        delays = []
        while True:
            job = self.store.claim()
            self.store.save_result(job, {"content": "saved"})
            with patch.object(jobs.time, "time", return_value=1000):
                status = self.store.retry(job, TimeoutError())
            self.store.release_attempt(job["id"], job["token"])
            if status != "retry":
                break
            with self.store._connection(write=True) as db:
                row = db.execute("SELECT next_attempt FROM jobs").fetchone()
                delays.append(row["next_attempt"] - 1000)
                db.execute("UPDATE jobs SET next_attempt = 0")
        self.assertEqual(status, "failed")
        self.assertEqual(delays[:5], [60, 300, 900, 3600, 3600])
        self.assertGreater(sum(delays), 24 * 3600)

    def test_publication_honours_provider_retry_delay(self):
        self.enqueue()
        job = self.store.claim()
        self.store.save_result(job, {"content": "saved"})
        error = urllib.error.HTTPError("url", 429, "", {"Retry-After": "700"}, None)
        with patch.object(jobs.time, "time", return_value=1000):
            self.store.retry(job, error)
        with self.store._connection() as db:
            row = db.execute("SELECT next_attempt FROM jobs").fetchone()
        self.assertEqual(row["next_attempt"], 1700)

    def test_crashed_workers_obey_backoff_and_attempt_limit(self):
        self.enqueue()
        first = self.store.claim()
        self.store.release_attempt(first["id"], first["token"])
        self.assertIsNone(self.store.claim())
        with self.store._connection(write=True) as db:
            row = db.execute(
                "SELECT status, attempts, next_attempt FROM jobs"
            ).fetchone()
            self.assertEqual((row["status"], row["attempts"]), ("retry", 1))
            self.assertGreater(row["next_attempt"], 0)
            db.execute("UPDATE jobs SET next_attempt = 0")
        self.store.retry_base_seconds = 0
        job = self.store.claim()
        self.store.release_attempt(job["id"], job["token"])
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.store.active_attempts(), [])
        with self.store._connection() as db:
            row = db.execute("SELECT status, attempts FROM jobs").fetchone()
            self.assertEqual(tuple(row), ("failed", 2))

    def test_configuration_refresh_uses_persisted_retry_limit(self):
        self.store.retry_base_seconds = 0
        self.enqueue()
        original = self.store.claim()
        refreshed = {**ENGINE, "config_sha256": "c" * 64}
        self.assertEqual(
            self.store.retry(
                original, ValueError("old config"), engine_identity=refreshed
            ),
            "retry",
        )
        self.store.release_attempt(original["id"], original["token"])
        restarted = jobs.JobStore(self.path, retry_base_seconds=0)
        retried = restarted.claim()
        self.assertEqual(retried["engine_identity"], refreshed)
        self.assertEqual(retried["attempts"], 1)
        self.assertIsNone(
            restarted.retry(original, ValueError("stale"), engine_identity=ENGINE)
        )
        self.assertEqual(
            restarted.retry(
                retried, ValueError("still invalid"), engine_identity=ENGINE
            ),
            "failed",
        )
        restarted.release_attempt(retried["id"], retried["token"])
        self.assertIsNone(restarted.claim())
        with restarted._connection() as db:
            row = db.execute("SELECT engine_identity, attempts FROM jobs").fetchone()
        self.assertEqual(json.loads(row["engine_identity"]), refreshed)
        self.assertEqual(row["attempts"], 2)

    def test_configuration_refresh_preserves_saved_result(self):
        self.enqueue()
        job = self.store.claim()
        self.store.save_result(job, {"content": "saved"})
        self.assertIsNone(
            self.store.retry(
                job,
                ValueError("old config"),
                engine_identity={**ENGINE, "config_sha256": "c" * 64},
            )
        )
        claimed = self.store.get_claim(job["id"], job["token"])
        self.assertEqual(claimed["engine_identity"], ENGINE)
        self.assertEqual(claimed["review_result"], {"content": "saved"})
        self.assertEqual(claimed["attempts"], 0)

    def test_configuration_refresh_preserves_superseded_identity(self):
        self.enqueue()
        job = self.store.claim()
        self.enqueue("b" * 40)
        self.assertEqual(
            self.store.retry(
                job,
                ValueError("old config"),
                engine_identity={**ENGINE, "config_sha256": "c" * 64},
            ),
            "superseded",
        )
        with self.store._connection() as db:
            row = db.execute(
                "SELECT engine_identity FROM jobs WHERE id = ?", (job["id"],)
            ).fetchone()
        self.assertEqual(json.loads(row["engine_identity"]), ENGINE)

    def test_worker_open_preserves_live_claim_and_does_not_migrate(self):
        self.enqueue()
        job = self.store.claim()
        worker = jobs.JobStore(self.path, initialize=False)
        self.assertEqual(worker.get_claim(job["id"], job["token"]), job)
        self.assertIsNone(worker.get_claim(job["id"], "wrong-token"))
        self.assertIsNone(
            worker.for_repository("gui").get_claim(job["id"], job["token"])
        )
        with self.store._connection(write=True) as db:
            db.execute("PRAGMA user_version = 1")
        with self.assertRaisesRegex(RuntimeError, "unsupported"):
            jobs.JobStore(self.path, initialize=False)
        with self.store._connection() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
        with self.assertRaisesRegex(RuntimeError, "drain legacy"):
            jobs.JobStore(self.path)
        with self.assertRaises(FileNotFoundError):
            jobs.JobStore(self.path.parent / "missing.sqlite", initialize=False)

    def test_simultaneous_claims_get_distinct_jobs_once(self):
        self.enqueue()
        self.store.enqueue(43, "master", "b" * 40, "opened", engine_identity=ENGINE)
        with ThreadPoolExecutor(max_workers=8) as pool:
            claims = list(pool.map(lambda _: self.store.claim(), range(8)))
        self.assertEqual({claim["number"] for claim in claims if claim}, {42, 43})
        self.assertEqual(sum(claim is not None for claim in claims), 2)


class MultiRepositoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "jobs.sqlite3"
        self.queue = jobs.JobStore(
            self.path, global_limit=2, repository_limits={"core": 2, "gui": 1}
        )
        self.core = self.queue.for_repository("core")
        self.gui = self.queue.for_repository("gui")

    def enqueue(self, store, number=42, head="a"):
        return store.enqueue(
            number, "master", head * 40, "opened", engine_identity=None
        )

    def test_same_number_and_request_are_independent_across_restart(self):
        for store in (self.core, self.gui):
            self.assertTrue(
                store.reconcile_hint(
                    42, "master", "opened", engine_identity=None, request_id="event:1"
                )
            )
            hint = store.claim_reconciliation()
            self.assertTrue(store.finish_reconciliation(hint, "master", "a" * 40))
        core = self.queue.claim()
        gui = self.queue.claim()
        self.assertEqual({core["repo_id"], gui["repo_id"]}, {"core", "gui"})
        self.assertEqual(core["generation"], gui["generation"])
        self.enqueue(self.gui, head="b")
        self.assertTrue(self.core.is_current(core))
        self.assertFalse(self.gui.is_current(gui))
        with self.assertRaises(ValueError):
            self.gui.complete(core)
        restarted = jobs.JobStore(
            self.path, repository_limits={"core": 2, "gui": 1}, retry_base_seconds=0
        )
        self.assertEqual(len(restarted.active_attempts()), 2)
        for job in (core, gui):
            self.assertTrue(restarted.release_attempt(job["id"], job["token"]))
        claimed = [restarted.claim(), restarted.claim()]
        self.assertEqual(
            {(j["repo_id"], j["head"]) for j in claimed},
            {("core", "a" * 40), ("gui", "b" * 40)},
        )
        for store in (
            restarted.for_repository("core"),
            restarted.for_repository("gui"),
        ):
            self.assertFalse(
                store.reconcile_hint(
                    42, "master", "opened", engine_identity=None, request_id="event:1"
                )
            )

    def test_global_admission_is_fair_and_caps_are_atomic(self):
        for number in range(5):
            self.enqueue(self.core, number)
            self.enqueue(self.gui, number)
        with ThreadPoolExecutor(max_workers=8) as pool:
            claimed = [
                job for job in pool.map(lambda _: self.queue.claim(), range(8)) if job
            ]
        self.assertEqual(len(claimed), 2)
        self.assertEqual({job["repo_id"] for job in claimed}, {"core", "gui"})
        core = next(job for job in claimed if job["repo_id"] == "core")
        self.queue.complete(core)
        self.assertIsNone(self.queue.claim())
        self.queue.release_attempt(core["id"], core["token"])
        # GUI is already at its cap, so another Core review can use spare capacity.
        self.assertEqual(self.queue.claim()["repo_id"], "core")
        self.assertIsNone(self.queue.claim())

    def test_reconciliation_epoch_is_scoped_to_repository(self):
        for store in (self.core, self.gui):
            store.reconcile_hint(42, "master", "opened", engine_identity=None)
        core = self.core.claim_reconciliation()
        gui = self.gui.claim_reconciliation()
        self.gui.reconcile_hint(42, "master", "synchronize", engine_identity=None)
        self.assertTrue(self.core.finish_reconciliation(core, "master", "a" * 40))
        self.assertFalse(self.gui.finish_reconciliation(gui, "master", "a" * 40))
        self.assertEqual(self.core.claim()["repo_id"], "core")
        self.assertIsNone(self.gui.claim())

    def test_metadata_columns_track_lifecycle_and_upgrade_existing_table(self):
        legacy = self.path.parent / "legacy-v2.sqlite3"
        with sqlite3.connect(legacy) as db:
            db.execute("""
                CREATE TABLE jobs (
                    id INTEGER PRIMARY KEY,
                    repo_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    generation INTEGER NOT NULL,
                    base_ref TEXT NOT NULL,
                    head TEXT NOT NULL,
                    action TEXT NOT NULL,
                    force INTEGER NOT NULL,
                    engine_identity TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt REAL NOT NULL DEFAULT 0,
                    review_result TEXT,
                    token TEXT,
                    error TEXT,
                    UNIQUE(repo_id, number, generation)
                )
            """)
            db.execute("PRAGMA user_version = 2")
        store = jobs.JobStore(legacy, retry_base_seconds=0)
        self.assertTrue(
            store.enqueue(7, "master", "a" * 40, "opened", engine_identity=None)
        )
        claimed = store.claim()
        self.assertIsInstance(claimed["created_at"], int)
        self.assertIsNone(claimed["completed_at"])
        self.assertIsNone(claimed["review_status"])
        self.assertIsNone(claimed["finding_counts"])
        result = {
            "run": {"status": "completed", "skipped": False},
            "output": {
                "exports": {
                    "findings": [
                        {"severity": "major"},
                        {"severity": "minor"},
                        {"severity": "major"},
                    ]
                }
            },
        }
        self.assertTrue(store.save_result(claimed, result))
        self.assertTrue(store.complete(claimed))
        with sqlite3.connect(legacy) as db:
            row = db.execute(
                "SELECT created_at, completed_at, review_status, finding_counts "
                "FROM jobs WHERE id = ?",
                (claimed["id"],),
            ).fetchone()
        self.assertIsInstance(row[0], int)
        self.assertIsInstance(row[1], int)
        self.assertGreaterEqual(row[1], row[0])
        self.assertEqual(row[2], "completed")
        self.assertEqual(json.loads(row[3]), {"major": 2, "minor": 1})

    def test_complete_compacts_duplicate_and_trace_only_fields(self):
        self.core.enqueue(12, "main", "a" * 40, "opened", engine_identity=None)
        claimed = self.core.claim()
        result = {
            "head_sha": "a" * 40,
            "run": {
                "status": "completed",
                "review_feedback": [{"huge": "x" * 1000}],
                "review_feedback_fingerprint": "abc",
            },
            "engine": {
                "name": "current",
                "config_sha256": "deadbeef",
                "config": {
                    "profile": {"name": "default", "stages": {}},
                    "prompts": {"adversarial": "p" * 1000},
                },
            },
            "output": {
                "exports": {
                    "findings": [{"severity": "minor"}],
                    "review_memory": [{"id": "m1"}],
                },
                "data": {
                    "review_memory": [{"id": "m1"}],
                    "decisions": [{"disposition": "publish"}],
                    "judge_decisions": [{"disposition": "publish"}],
                    "verifier_decisions": [{"disposition": "supported"}],
                    "stage_outputs": {"independent": "big"},
                    "historical_context": {"notes": "big"},
                    "challenges": [{"candidate_id": "c1"}],
                    "stages": {
                        "challenger": {
                            "model": "claude-opus-5-5",
                            "status": "completed",
                            "instructions": "prompt text",
                            "challenges": [{"candidate_id": "c1"}],
                            "turns": [{"elapsed_seconds": 1.2}],
                            "tools": [{"name": "read_file"}],
                        }
                    },
                },
            },
        }
        self.assertTrue(self.core.save_result(claimed, result))
        self.assertTrue(self.core.complete(claimed))
        stored = self.core.latest_completed_result(12)
        self.assertNotIn("review_feedback", stored["run"])
        self.assertEqual(stored["run"]["review_feedback_fingerprint"], "abc")
        self.assertNotIn("prompts", stored["engine"]["config"])
        self.assertIn("profile", stored["engine"]["config"])
        self.assertEqual(stored["output"]["exports"]["review_memory"], [{"id": "m1"}])
        data = stored["output"]["data"]
        self.assertNotIn("review_memory", data)
        self.assertNotIn("judge_decisions", data)
        self.assertNotIn("verifier_decisions", data)
        self.assertNotIn("stage_outputs", data)
        self.assertNotIn("historical_context", data)
        self.assertEqual(data["decisions"], [{"disposition": "publish"}])
        self.assertEqual(data["challenges"], [{"candidate_id": "c1"}])
        stage = data["stages"]["challenger"]
        self.assertNotIn("instructions", stage)
        self.assertNotIn("challenges", stage)
        self.assertEqual(stage["turns"], [{"elapsed_seconds": 1.2}])
        self.assertEqual(stage["tools"], [{"name": "read_file"}])


if __name__ == "__main__":
    unittest.main()
