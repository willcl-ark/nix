import unittest

from ralph_service import report
from ralph_service.formal import report as formal_report


class RunViewsTests(unittest.TestCase):
    def test_formal_navigation_targets_exact_repository_and_run(self):
        nav = formal_report._run_navigation(
            {
                "repo_id": "gui",
                "number": 7,
                "source_report_id": "7-test",
                "review_urls": {
                    "report_base_url": "/review",
                    "archive_base_url": "/archive",
                },
            }
        )
        for link in (
            "/review/gui/7-test.html",
            "/archive/gui/7-test.html",
            "/archive/gui/7/#run-7-test",
        ):
            self.assertIn(f'href="{link}"', nav)

    def test_review_and_execution_use_the_structured_formal_result(self):
        record = report._public_record(
            7, {"head_sha": "a" * 40, "base_sha": "b" * 40}, "7-test"
        )
        section = {
            "status": "Bugs found",
            "markdown": "### Evidence\n\nFinding.",
            "report_url": "https://example.org/formal/7/report.html",
            "verification": {"complete": False, "checked": []},
        }
        review = report._html_report(
            record, "/archive/7.html", "/archive/7/", formal_section=section
        )
        archive = report._html_archive(
            record, "7.json", "/review/7.html", formal_section=section
        )
        for page in (review, archive):
            self.assertIn('aria-current="page"', page)
            self.assertIn('href="https://example.org/formal/7/report.html"', page)
            self.assertIn("History", page)
        self.assertIn("Bugs found", review)
        self.assertIn("Verification incomplete", review)
        self.assertIn("Evidence", review)
