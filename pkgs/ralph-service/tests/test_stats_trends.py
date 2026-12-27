import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from ralph_service import stats


class ProductionTrendTests(unittest.TestCase):
    def test_verified_review_requires_source_verification_and_final_judgment(self):
        stages = {
            "verifier": {"status": "completed"},
            "major_verifier": {"status": "completed"},
        }
        self.assertFalse(stats._verifier_completed({"stages": stages}))
        stages["judge"] = {"status": "skipped"}
        self.assertFalse(stats._verifier_completed({"stages": stages}))
        stages["judge"]["required"] = False
        self.assertTrue(stats._verifier_completed({"stages": stages}))
        stages["judge"] = {
            "status": "completed",
            "coverage": {"status": "complete", "limitations": []},
        }
        self.assertTrue(stats._verifier_completed({"stages": stages}))
        stages["judge"]["decisions"] = [
            {"disposition": "unresolved", "reason": "The caller remains unchecked."}
        ]
        self.assertFalse(stats._verifier_completed({"stages": stages}))
        stages["judge"]["decisions"] = []
        stages["verifier"] = {"status": "failed"}
        self.assertFalse(stats._verifier_completed({"stages": stages}))

    def test_repeat_reviews_use_each_saved_completion_not_publication_time(self):
        published = int(datetime.fromisoformat("2026-10-02T01:00:00Z").timestamp())
        records = []
        for job_id, (completed, delivered) in enumerate(
            (
                ("2026-10-01T00:30:00+02:00", published),
                ("2026-10-01T15:00:00Z", None),
                ("unknown", published),
                ("2026-10-02T23:00:00", None),
                (None, None),
            )
        ):
            summary = stats._review_summary(
                {
                    "id": job_id,
                    "generation": job_id,
                    "number": 42,
                    "head": "a" * 40,
                    "attempts": 0,
                    "status": "complete",
                    "completed_at": delivered,
                    "review_result": json.dumps(
                        {"schema_version": 1, "run": {"review_completed_at": completed}}
                    ),
                }
            )
            records.extend(summary["review_times"])
        with tempfile.TemporaryDirectory() as directory:
            series, undated = stats._time_series_summary(Path(directory), records, [])
        self.assertEqual(
            [(row["period"], row["reviews"]) for row in series],
            [("2026-09-30", 1), ("2026-10-01", 1), ("2026-10-02", 1)],
        )
        self.assertEqual(undated["reviews"], 2)

    def test_daily_events_use_utc_fill_gaps_and_preserve_unknowns(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "followup" / "checkout"
            checkout.mkdir(parents=True)

            def git(*args, **kwargs):
                return (
                    subprocess.check_output(
                        ["git", "-C", str(checkout), *args], **kwargs
                    )
                    .decode()
                    .strip()
                )

            git("init", "--quiet")
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
                "GIT_AUTHOR_DATE": "2026-09-01T12:00:00+00:00",
                # October 3 in UTC, despite the local date being October 2.
                "GIT_COMMITTER_DATE": "2026-10-02T23:30:00-02:00",
            }
            git("commit", "--quiet", "--allow-empty", "-m", "Assessment head", env=env)
            head = git("rev-parse", "HEAD")
            records = [
                {"day": "2026-09-30", "verified": True, "published_findings": 2},
                {"day": "2026-09-30", "verified": True, "published_findings": 1},
                {"day": "2026-10-02", "verified": None, "published_findings": None},
                {"day": None, "verified": True, "published_findings": 99},
            ]
            series, undated = stats._time_series_summary(
                root,
                records,
                [
                    {
                        "status": "addressed",
                        "new_head": head,
                        "assessed_at": "2026-10-10",
                    },
                    {"status": "partially_addressed", "new_head": head},
                    {"status": "addressed", "new_head": "f" * 40},
                    {"status": "unaddressed", "new_head": head},
                ],
            )

        self.assertEqual(
            series,
            [
                {
                    "period": "2026-09-30",
                    "reviews": 2,
                    "verified_reviews": 2,
                    "findings": 3,
                    "addressed": 0,
                },
                {
                    "period": "2026-10-01",
                    "reviews": 0,
                    "verified_reviews": 0,
                    "findings": 0,
                    "addressed": 0,
                },
                {
                    "period": "2026-10-02",
                    "reviews": 1,
                    "verified_reviews": None,
                    "findings": None,
                    "addressed": 0,
                },
                {
                    "period": "2026-10-03",
                    "reviews": 0,
                    "verified_reviews": 0,
                    "findings": 0,
                    "addressed": 2,
                },
            ],
        )
        self.assertEqual(undated["reviews"], 1)
        self.assertEqual(undated["addressed_missing_commit"], 1)


if __name__ == "__main__":
    unittest.main()
