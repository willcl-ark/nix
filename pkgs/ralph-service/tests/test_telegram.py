import io
import unittest
import urllib.error
from unittest.mock import patch

from ralph_service import telegram


class TelegramTests(unittest.TestCase):
    def result(self, content="Review text", findings=()):
        return {
            "schema_version": 1,
            "content": content,
            "output": {"schema_version": 1, "exports": {"findings": list(findings)}},
            "run": {
                "pr_title": "Fix <handling> & parsing",
                "report_url": "https://reports.example/42.html",
            },
        }

    def render(self, result):
        return telegram.review_message(
            "https://forge.example/owner/repo", 42, result, repository_id="gui"
        )

    def test_failed_and_skipped_reviews_do_not_look_clean(self):
        for field, value, label in (
            ("status", "failed", "⚠️ Review failed"),
            ("skipped", True, "⚠️ Review skipped"),
        ):
            result = self.result()
            result["run"][field] = value
            text = self.render(result)
            self.assertIn(label, text)
            self.assertIn("Current findings: unavailable", text)
            self.assertIn("https://reports.example/42.html", text)
        self.assertNotIn("⚠️", self.render(self.result()))

    def test_only_lost_stages_are_named(self):
        result = self.result()
        result["engine"] = {"name": "current"}
        issues = [
            {"stage": "state", "category": "inspection", "kind": "lost"},
            {"stage": "tests", "category": "inspection", "kind": "limit"},
        ]
        result["output"].update(
            schema_version=2,
            data={"schema_version": 2, "coverage": {"issues": issues}},
        )
        self.assertIn("\nStages lost: state\n", self.render(result))
        issues.pop(0)
        self.assertNotIn("Stages lost", self.render(result))

    def test_agy_stage_failure_includes_remediation_detail(self):
        result = self.result()
        result["engine"] = {"name": "current"}
        result["output"].update(
            schema_version=2,
            data={
                "schema_version": 2,
                "coverage": {
                    "issues": [
                        {
                            "stage": "adversarial_agy",
                            "category": "inspection",
                            "kind": "lost",
                            "reason": "Antigravity CLI failed: OAuth token expired",
                        }
                    ]
                },
                "stages": {
                    "adversarial_agy": {
                        "backend": "agy",
                        "status": "failed",
                        "error_type": "AgyError",
                        "error_detail": "OAuth token expired",
                    }
                },
            },
        )
        text = self.render(result)
        self.assertIn("Stages lost: adversarial_agy", text)
        self.assertIn("adversarial_agy: OAuth token expired", text)
        self.assertNotIn("Review failed", text)

    def test_refusals_preserve_outcome_and_links_with_long_titles_and_stage_lists(self):
        result = self.result()
        result["engine"] = {"name": "current"}
        result["run"]["pr_title"] = "🚨" * 4096
        stages = {
            "router": {"status": "failed", "failure_kind": "provider_refusal"},
            **{
                f"audit_{n}": {"status": "failed", "failure_kind": "cyber_refusal"}
                for n in range(30)
            },
        }
        result["output"].update(
            schema_version=2, data={"schema_version": 2, "stages": stages}
        )
        text = self.render(result)
        self.assertLessEqual(telegram.message_length(text), telegram.MESSAGE_LIMIT)
        self.assertIn("router: Provider declined", text)
        self.assertIn("cybersecurity restriction", text)
        self.assertIn("https://reports.example/42.html", text)
        self.assertNotIn("Review failed", text)
        result["run"]["status"] = "failed"
        stages.clear()
        stages.update(
            {
                "judge": {"status": "failed", "failure_kind": "cyber_refusal"},
                "verifier": {
                    "status": "completed",
                    "decisions": [
                        {"disposition": "supported", "finding": {"title": "Concern"}},
                        {"disposition": "refuted", "finding": None},
                    ],
                },
            }
        )
        text = self.render(result)
        self.assertIn("Review failed", text)
        self.assertIn("Current findings: unavailable", text)
        self.assertIn("Provisional findings on report: 1", text)
        self.assertIn("https://reports.example/42.html", text)
        stages["verifier"]["status"] = "failed"
        self.assertNotIn("Provisional findings", self.render(result))

    def test_unicode_limit_and_oversized_title_keep_links(self):
        self.assertEqual(telegram.message_length("🚨"), 2)
        result = self.result(
            "🚨" * 2048,
            findings=[
                {"severity": severity}
                for severity in ("major", "minor", "minor", "suggestion")
            ],
        )
        self.assertNotIn("🚨" * 2048, self.render(result))
        summary = "Current findings: Major: 1 · Minor: 2 · Suggestions: 1"
        self.assertIn(summary, self.render(result))
        result["run"]["pr_title"] = "🚨" * 5000
        text = self.render(result)
        self.assertLessEqual(telegram.message_length(text), 4096)
        self.assertIn("https://forge.example/owner/repo/pulls/42", text)
        self.assertIn("https://reports.example/42.html", text)
        self.assertIn(summary, text)

    def test_retained_major_avoids_new_alarm_without_forgetting_the_concern(self):
        result = self.result(findings=[{"id": "new:1", "severity": "major"}])
        result["output"]["exports"]["review_memory"] = [
            {
                "key": "old:1",
                "severity": "major",
                "status": "still_present",
                "collapsed": True,
                "current_candidate_ids": ["independent:1"],
                "current_finding_ids": ["new:1"],
            }
        ]
        self.assertIn("Previously reported major concern", self.render(result))
        self.assertNotIn("🚨 Major finding", self.render(result))
        self.assertIn(
            "Current findings: Major: 1 · Minor: 0 · Suggestions: 0",
            self.render(result),
        )
        result["output"]["exports"]["findings"].append(
            {"id": "new:2", "severity": "major"}
        )
        self.assertIn("🚨 Major finding", self.render(result))
        result["output"]["exports"]["findings"] = []
        self.assertIn("Previously reported major concern", self.render(result))
        result["output"]["exports"]["review_memory"][0]["status"] = "fixed"
        self.assertNotIn("major concern", self.render(result))

    def test_counts_exclude_history_without_publication_approval(self):
        result = self.result(findings=[{"id": "new:1", "severity": "major"}])
        result["head_sha"] = "current-head"
        historical = {
            "key": "old:1",
            "severity": "minor",
            "title": "Earlier concern",
            "status": "still_present",
            "checked_head": "current-head",
            "reason": "Still reproducible",
            "source_evidence": [{"side": "head", "path": "file.cpp", "line": 1}],
        }
        result["output"]["exports"]["review_memory"] = [
            historical,
            {**historical, "key": "old:2", "duplicate_of": "old:1"},
            {**historical, "key": "old:3", "status": "fixed"},
            {**historical, "key": "old:4", "checked_head": "previous-head"},
            {**historical, "key": "old:5", "current_finding_ids": ["new:1"]},
        ]
        self.assertIn(
            "Current findings: Major: 1 · Minor: 0 · Suggestions: 0",
            self.render(result),
        )

    def test_short_reviews_use_counts_and_links_without_body(self):
        result = self.result(
            "A short review body", findings=[{"severity": "suggestion"}]
        )
        self.assertEqual(
            self.render(result),
            "gui#42: Fix <handling> & parsing\n"
            "Current findings: Major: 0 · Minor: 0 · Suggestions: 1\n"
            "https://forge.example/owner/repo/pulls/42\n"
            "Review report: https://reports.example/42.html",
        )
        result["output"]["exports"] = {}
        self.assertIn("Current findings: unavailable", self.render(result))

    def test_http_rate_limit_is_sanitized_and_preserves_retry_delay(self):
        error = urllib.error.HTTPError(
            "https://api.telegram.org/botsecret/sendMessage",
            429,
            "secret",
            {},
            io.BytesIO(b'{"ok": false, "parameters": {"retry_after": 123}}'),
        )
        with (
            patch.object(telegram.urllib.request, "urlopen", side_effect=error),
            self.assertRaises(telegram.TelegramError) as raised,
        ):
            telegram.send_message("123:secret", "@channel", "review")
        self.assertEqual(raised.exception.retry_after, 123)
        self.assertNotIn("secret", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
