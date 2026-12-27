import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from ralph.usage import Ledger

from ralph_service import evidence, finding_feedback, monitor


def timestamp(value):
    return datetime.fromisoformat(value).replace(tzinfo=UTC).timestamp()


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.jobs_path = self.root / "jobs.sqlite3"
        with closing(sqlite3.connect(self.jobs_path)) as db, db:
            db.execute(
                "CREATE TABLE jobs (id INTEGER PRIMARY KEY, generation INTEGER, "
                "number INTEGER, status TEXT, review_result TEXT, head TEXT, repo_id TEXT)"
            )
        self.store = monitor.NotificationStore(self.root / "telegram.sqlite3")
        self.day = timestamp("2026-10-26T12:00:00")

    def job(self, job_id, status, *, result=None, repo_id="core", head="abc"):
        with closing(sqlite3.connect(self.jobs_path)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO jobs VALUES (?, 1, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    job_id + 100,
                    status,
                    json.dumps(result) if result else None,
                    head,
                    repo_id,
                ),
            )

    def observe(self, now=None):
        self.store.observe(
            self.root,
            "https://reports.example/reviews",
            {
                "core": {
                    "repository": "owner/core",
                    "repository_url": "https://forge.example/repo",
                },
                "gui": {
                    "repository": "owner/gui",
                    "repository_url": "https://forge.example/gui",
                },
            },
            report_dir=self.root / "reports",
            archive_base_url="https://archives.example/runs",
            now=self.day if now is None else now,
        )

    def messages(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            return dict(db.execute("SELECT key, text FROM outbox ORDER BY rowid"))

    def test_scans_read_only_newly_completed_results(self):
        result = {"run": {"report_url": "https://reports.example/1.html"}}
        self.job(1, "complete", result=result)
        self.observe()
        reads = []
        connect = monitor._readonly

        def traced(path):
            db = connect(path)
            db.set_trace_callback(reads.append)
            return db

        with patch.object(monitor, "_readonly", traced):
            self.observe()
            self.assertEqual(len(reads), 1)
            self.assertIn("review_result IS NOT NULL", reads.pop())
            self.job(2, "complete", result=result)
            with patch.object(
                monitor.telegram, "review_message", return_value="Reviewed"
            ):
                self.observe()
            self.assertEqual(len(reads), 2)
            self.assertIn("id = 2", reads[1])
        self.assertIn("review:2:1", self.messages())

    def test_unreadable_review_is_retried_without_blocking_other_notifications(self):
        self.observe()
        self.job(1, "complete", result={"run": {}})
        with closing(sqlite3.connect(self.jobs_path)) as db, db:
            db.execute("UPDATE jobs SET review_result = '{' WHERE id = 1")
        self.job(2, "complete", result={"run": {"pr_title": "Other review"}})
        with self.assertLogs(monitor.LOGGER, level="WARNING"):
            self.observe()
        self.assertNotIn("review:1:1", self.messages())
        self.assertIn("Other review", self.messages()["review:2:1"])
        self.job(1, "complete", result={"run": {"pr_title": "Recovered review"}})
        self.observe()
        self.assertIn("Recovered review", self.messages()["review:1:1"])

    def test_notification_reads_saved_attempt_and_delivery_link(self):
        self.observe()
        ledger = self.root / "usage.sqlite3"
        Ledger(ledger)
        head = "a" * 40
        result = {
            "schema_version": 1,
            "engine": {"name": "current"},
            "head_sha": head,
            "base_sha": "b" * 40,
            "merge_sha": "d" * 40,
            "run": {
                "review_id": "pr:gui:101:1:1",
                "report_id": f"101-{head}-1-1",
                "repository_id": "gui",
                "attempt_id": "attempt",
                "status": "completed",
                "pr_title": "Canonical title",
            },
            "output": {
                "schema_version": 2,
                "data": {"schema_version": 2},
                "exports": {"findings": [{"severity": "major", "id": "finding:1"}]},
            },
        }
        evidence.save(ledger, "attempt", result)
        result["run"]["report_url"] = "https://reports.example/gui/1.html"
        self.job(
            1, "complete", result=evidence.receipt(result), repo_id="gui", head=head
        )
        self.observe()
        message = self.messages()["review:1:1"]
        self.assertIn("Canonical title", message)
        self.assertIn("Major finding", message)
        self.assertIn(result["run"]["report_url"], message)

    def test_feedback_reminder_is_private_and_once_per_utc_week(self):
        self.store.observe_feedback(self.root, now=self.day)
        self.assertEqual(self.messages(), {})
        feedback = finding_feedback.FeedbackStore(self.root / "feedback.sqlite3")
        self.store.observe_feedback(self.root, now=self.day)
        self.assertEqual(self.messages(), {})
        record = {
            "repository_id": "core",
            "repository": "owner/core",
            "report_id": "run",
            "head": "a" * 40,
        }
        finding = {"id": "finding:1", "title": "Private finding title"}
        feedback.save(
            record,
            finding,
            "https://reports.example/run.html",
            "voter",
            -1,
            "Private explanation",
        )
        first = timestamp("2026-12-31T23:59:00")
        self.store.observe_feedback(self.root, now=first)
        self.store = monitor.NotificationStore(self.store.path)
        self.store.observe_feedback(self.root, now=timestamp("2027-01-01T12:00:00"))
        messages = self.messages()
        self.assertEqual(len(messages), 1)
        text = next(iter(messages.values()))
        self.assertIn("Unreviewed feedback entries: 1", text)
        self.assertIn("ralph-feedback --state-dir", text)
        self.assertNotIn("Private", text)
        row = feedback.pending()[0]
        feedback.mark_reviewed(row["id"], row["revision"])
        monday = timestamp("2027-01-04T00:00:00")
        self.store.observe_feedback(self.root, now=monday)
        self.assertEqual(self.messages(), messages)
        feedback.save(
            record,
            finding,
            "https://reports.example/run.html",
            "voter",
            1,
            "Changed private explanation",
        )
        self.store.observe_feedback(self.root, now=monday)
        self.store.observe_feedback(self.root, now=monday)
        self.assertEqual(len(self.messages()), 2)

    def test_complete_review_enqueued_once_after_baseline(self):
        self.observe()
        result = {
            "content": "Review body",
            "run": {
                "pr_title": "Example PR",
                "report_url": "https://report.example/1.html",
            },
        }
        self.job(1, "complete", result=result)
        with patch.object(
            monitor.telegram, "review_message", return_value="Review post"
        ) as render:
            self.observe()
            self.observe()
        render.assert_called_once_with(
            "https://forge.example/repo", 101, result, repository_id="core"
        )
        self.assertEqual(self.messages(), {"review:1:1": "Review post"})

    def test_missing_report_url_notifies_without_writing_reports(self):
        self.observe()
        self.job(
            1,
            "complete",
            repo_id="gui",
            result={
                "content": "Approved review",
                "run": {"status": "complete", "pr_title": "Example PR"},
            },
        )
        self.observe()
        self.observe()
        public = self.root / "reports"
        self.assertFalse((public / "gui/101-abc-1-1.html").exists())
        self.assertIn("gui#101: Example PR", self.messages()["review:1:1"])
        self.assertNotIn("Review report:", self.messages()["review:1:1"])
        self.assertEqual(len(self.messages()), 1)

    def test_same_number_notifications_use_their_repository(self):
        self.observe()
        result = {
            "run": {"pr_title": "Change", "report_url": "https://reports/review.html"}
        }
        self.job(1, "complete", result=result)
        self.job(2, "complete", result=result, repo_id="gui")
        with closing(sqlite3.connect(self.jobs_path)) as db, db:
            db.execute("UPDATE jobs SET number = 42")
        self.observe()
        messages = self.messages()
        self.assertIn("core#42", messages["review:1:1"])
        self.assertIn("https://forge.example/repo/pulls/42", messages["review:1:1"])
        self.assertIn("gui#42", messages["review:2:1"])
        self.assertIn("https://forge.example/gui/pulls/42", messages["review:2:1"])

    def test_outbox_is_idempotent_and_retries_with_rate_limit(self):
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.executemany(
                "INSERT OR IGNORE INTO outbox (key, text) VALUES (?, ?)",
                [("one", "message"), ("one", "duplicate"), ("two", "second message")],
            )
        error = monitor.telegram.TelegramError()
        error.retry_after = 120
        with patch.object(
            monitor.telegram, "send_message", side_effect=[error, None, None]
        ) as send:
            with self.assertLogs(monitor.LOGGER, level="WARNING") as logs:
                self.store.deliver("secret", "channel", now=100)
            self.assertNotIn("sensitive", " ".join(logs.output))
            self.store = monitor.NotificationStore(self.store.path)
            self.store.deliver("secret", "channel", now=219)
            self.assertEqual(send.call_count, 1)
            self.store.deliver("secret", "channel", now=220)
            self.assertEqual(send.call_count, 2)
            send.assert_called_with("secret", "channel", "message")
            self.store.deliver("secret", "channel", now=250)
            self.assertEqual(send.call_count, 3)
            send.assert_called_with("secret", "channel", "second message")
            self.store.deliver("secret", "channel", now=300)
            self.assertEqual(send.call_count, 3)

    def test_login_transitions_alert_once_and_ignore_stale_or_missing_state(self):
        stats = self.root / "stats/stats.json"
        stats.parent.mkdir()

        def observe(minute, *logins, age=0):
            now = self.day + minute * 60
            stats.write_text(
                json.dumps(
                    {
                        "generated_at": datetime.fromtimestamp(
                            now - age, UTC
                        ).isoformat(),
                        "subscriptions": {
                            "accounts": [
                                {"provider": "claude", "login": login}
                                for login in logins
                            ]
                        },
                    }
                )
            )
            self.store.observe_logins(self.root, now=now)
            return [text.splitlines()[0] for text in self.messages().values()]

        self.assertEqual(observe(0, "ok"), [])
        self.assertEqual(observe(1, "failed", age=601), [])
        self.assertEqual(observe(2, None), [])
        expected = ["Ralph: Claude login is not refreshing"]
        self.assertEqual(observe(3, "overdue"), expected)
        self.store = monitor.NotificationStore(self.store.path)
        self.assertEqual(observe(4, "overdue"), expected)
        expected.append("Ralph: Claude login has failed")
        self.assertEqual(observe(5, "failed", "ok"), expected)
        self.assertEqual(observe(6, "overdue"), expected)
        self.assertEqual(observe(7), expected)
        expected.append("Ralph: Claude login restored")
        self.assertEqual(observe(8, "ok"), expected)
        expected.append("Ralph: Claude login has failed")
        self.assertEqual(observe(9, "failed"), expected)

    def test_quota_alerts_once_when_weekly_rate_exhausts_before_reset(self):
        stats = self.root / "stats/stats.json"
        stats.parent.mkdir()
        observed = datetime(2026, 11, 26, 2, tzinfo=UTC)

        def observe(used, days_to_reset, *, window_seconds=604800, days_later=0):
            now = (observed + timedelta(days=days_later)).timestamp()
            reset = observed + timedelta(days=days_to_reset)
            stats.write_text(
                json.dumps(
                    {
                        "generated_at": datetime.fromtimestamp(now, UTC).isoformat(),
                        "subscriptions": {
                            "accounts": [
                                {
                                    "provider": "claude",
                                    "observed_at": observed.isoformat(),
                                    "windows": [
                                        {
                                            "name": "Weekly",
                                            "used_percent": used,
                                            "resets_at": reset.isoformat(),
                                            "window_seconds": window_seconds,
                                        }
                                    ],
                                }
                            ]
                        },
                    }
                )
            )
            self.store.observe_quotas(self.root, now=now)
            return list(self.messages().values())

        self.assertEqual(observe(40, 3), [])
        self.assertEqual(observe(50, 6.6), [])
        self.assertEqual(observe(80, 1, window_seconds=18000), [])
        alert = (
            "Ralph: Claude Weekly quota will run out before it resets\n"
            "80% used. At this window's average rate it runs out around "
            "Fri 02:00 UTC, 48 hours before the reset at Sun 02:00 UTC."
        )
        self.assertEqual(observe(80, 3, days_later=1.5), [])
        self.assertEqual(observe(80, 3), [alert])
        self.assertEqual(observe(84, 3), [alert])
        self.assertEqual(len(observe(84, 4)), 2)

    def test_quota_threshold_alerts_once_per_window_for_short_and_weekly_windows(self):
        stats = self.root / "stats/stats.json"
        stats.parent.mkdir()
        observed = datetime(2026, 11, 26, 2, tzinfo=UTC)

        def observe(
            provider, name, used, hours_to_reset, *, window_seconds, hours_later=0
        ):
            now = (observed + timedelta(hours=hours_later)).timestamp()
            reset = observed + timedelta(hours=hours_to_reset)
            stats.write_text(
                json.dumps(
                    {
                        "generated_at": datetime.fromtimestamp(now, UTC).isoformat(),
                        "subscriptions": {
                            "accounts": [
                                {
                                    "provider": provider,
                                    "observed_at": observed.isoformat(),
                                    "windows": [
                                        {
                                            "name": name,
                                            "used_percent": used,
                                            "resets_at": reset.isoformat(),
                                            "window_seconds": window_seconds,
                                        }
                                    ],
                                }
                            ]
                        },
                    }
                )
            )
            self.store.observe_quotas(self.root, now=now)
            return list(self.messages().values())

        self.assertEqual(observe("gemini", "5-hour", 84, 3, window_seconds=18000), [])
        self.assertEqual(
            observe("gemini", "5-hour", 90, 3, window_seconds=18000, hours_later=4),
            [],
        )
        short_alert = "Ralph: Gemini 5-hour quota reached 85%\nResets at Thu 05:00 UTC."
        self.assertEqual(
            observe("gemini", "5-hour", 85, 3, window_seconds=18000),
            [short_alert],
        )
        self.assertEqual(
            observe("gemini", "5-hour", 95, 3, window_seconds=18000),
            [short_alert],
        )
        weekly_alert = (
            "Ralph: Claude Weekly quota reached 88%\nResets at Wed 14:00 UTC."
        )
        self.assertEqual(
            observe("claude", "Weekly", 88, 156, window_seconds=604800),
            [short_alert, weekly_alert],
        )

    def test_digest_counts_recorded_usage_between_utc_21_hour_boundaries(self):
        path = self.root / "followup/usage.sqlite3"
        path.parent.mkdir()
        Ledger(path)
        with closing(sqlite3.connect(path)) as db, db:
            for started in (
                "2026-10-26T20:59:59",
                "2026-10-26T21:00:00",
                "2026-10-27T20:59:59",
                "2026-10-27T21:00:00",
            ):
                db.execute(
                    "INSERT INTO requests (token, review_id, stage, model, month, status, usage_json, requested_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        started,
                        "pr:1:1",
                        "followup",
                        "gpt-6-luna",
                        "2026-10",
                        "completed",
                        json.dumps(
                            {
                                "input_tokens": 1,
                                "output_tokens": 2,
                                "cached_tokens": 0,
                                "cache_write_tokens": 0,
                                "complete": True,
                            }
                        ),
                        timestamp(started),
                    ),
                )
        self.observe(timestamp("2026-10-26T22:00:00"))
        self.observe(timestamp("2026-10-27T22:00:00"))
        message = self.messages()["digest:2026-10-26"]
        self.assertIn("2 requests", message)
        self.assertIn("input 2", message)
        self.assertIn("output 4", message)
        self.assertNotIn("$", message)


if __name__ == "__main__":
    unittest.main()
