import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from contextlib import closing

from ralph_service import health, monitor, stats_page


class HealthTests(unittest.TestCase):
    def test_evidence_repair_and_eligible_saved_results(self):
        stage = {
            "status": "completed",
            "model": "test",
            "rejected_test_coverage": [{"assessment": {"paths": ["test/a.py"]}}],
            "test_coverage": [{"paths": ["test/a.py"], "status": "checked"}],
        }
        row = {"id": 1, "generation": 1, "number": 42, "status": "complete"}
        debug = {"stages": {"tests": stage, "skipped": {"status": "skipped"}}}
        self.assertEqual(health.stage_runs(debug, {}, row, None)[0]["reasons"], [])
        stage["test_coverage"] = []
        self.assertEqual(
            health.stage_runs(debug, {}, row, None)[0]["unrepaired_assessments"], 1
        )
        stage["rejected_test_coverage"].append({"assessment": None})
        self.assertEqual(
            health.stage_runs(debug, {}, row, None)[0]["unrepaired_assessments"], 2
        )
        stage["status"] = "invalid"
        self.assertIn(
            "Invalid stage output",
            health.stage_runs(debug, {}, row, None)[0]["reasons"],
        )
        stage.update(status="failed", failure_kind="cyber_refusal")
        reasons = health.stage_runs(debug, {}, row, None)[0]["reasons"]
        self.assertTrue(
            any("cybersecurity restriction" in reason for reason in reasons)
        )
        self.assertNotIn("Stage failed", reasons)
        row["status"] = "cancelled"
        self.assertEqual(health.stage_runs(debug, {}, row, None), [])

    def test_stats_to_notifications_threshold_restart_recovery_and_staleness(self):
        now = 1800000000
        runs, requests = [], []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "stats").mkdir()
            store = monitor.NotificationStore(root / "telegram.sqlite3")

            def add(job, failed):
                stage = {"model": "test", "status": "failed" if failed else "completed"}
                runs.extend(
                    health.stage_runs(
                        {"stages": {"state": stage}},
                        {"engine": {"code_sha256": str(job)}},
                        {
                            "id": job,
                            "generation": 1,
                            "number": job,
                            "status": "complete",
                        },
                        f"{job}.html",
                    )
                )
                requests.append(
                    {
                        "repository_id": "core",
                        "job_id": job,
                        "generation": 1,
                        "stage": "state",
                        "completed_at": now + job,
                    }
                )

            def observe(at):
                summary = {
                    "generated_at": datetime.fromtimestamp(at, UTC).isoformat(),
                    "health": health.summarize(runs, requests, at),
                }
                (root / "stats/stats.json").write_text(json.dumps(summary))
                store.observe_health(root, "https://reviews.example/traces", now=at)
                return summary

            def messages():
                with closing(store._connect()) as db:
                    return list(db.execute("SELECT text FROM outbox ORDER BY rowid"))

            for job in range(1, 5):
                add(job, job <= 3)
            observe(now + 5)
            self.assertEqual(messages(), [])
            add(5, False)
            summary = observe(now + 6)
            self.assertEqual(
                summary["health"]["stage_losses"],
                [{"stage": "state", "runs": 5, "lost": 3}],
            )
            self.assertEqual(
                monitor._stage_losses(root, now + 6),
                "Stage results lost: 3 of 5 (state 3/5)",
            )
            self.assertIn("unknown", monitor._stage_losses(root, now + 900))
            self.assertEqual(len(messages()), 1)
            self.assertIn("3/5", messages()[0][0])
            self.assertIn("https://reviews.example/stats/health/", messages()[0][0])
            delayed = monitor.NotificationStore(root / "delayed.sqlite3")
            delayed.observe_health(
                root, "https://reviews.example/traces", now=now + 366
            )
            with closing(delayed._connect()) as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM outbox").fetchone()[0], 1
                )
            stale = monitor.NotificationStore(root / "stale.sqlite3")
            stale.observe_health(root, "https://reviews.example/traces", now=now + 900)
            with closing(stale._connect()) as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0
                )
            store = monitor.NotificationStore(store.path)
            observe(now + 7)
            self.assertEqual(len(messages()), 1)
            for job in range(6, 9):
                add(job, False)
                observe(now + job)
            self.assertEqual(len(messages()), 2)
            self.assertIn("recovered", messages()[-1][0])
            for job in range(9, 12):
                add(job, True)
            observe(now + 12)
            self.assertEqual(len(messages()), 3)
            store.observe_health(root, "https://reviews.example/traces", now=now + 900)
            self.assertEqual(len(messages()), 3)
            self.assertEqual(
                health.summarize(runs, requests, now + 90000)["groups"], []
            )
            page = stats_page._health_html(summary, "https://reviews.example/traces")
            self.assertIn("3/5", page)
            self.assertIn("overwritten retry attempts", page)
            self.assertIn("Recent clean", page)
            expired = health.summarize(runs, requests, now + 90000)
            self.assertIsNotNone(expired["latest"])
            empty = stats_page._health_html({"health": expired}, None)
            self.assertIn("No eligible samples", empty)
            self.assertNotIn("At alert threshold", empty)
