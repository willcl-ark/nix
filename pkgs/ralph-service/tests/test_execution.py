import unittest

from ralph_service import report


class ExecutionTests(unittest.TestCase):
    def archive(self, **fields):
        record = {
            "pr": 42,
            "head": "a" * 40,
            "base": "b" * 40,
            "metrics": {},
            "notice": "Notice",
            **fields,
        }
        return report._html_archive(record, "run.json", "/report/run.html")

    def test_stage_table_links_to_attempt_and_distinguishes_refusal(self):
        page = self.archive(
            stages={
                "write_verifier": {
                    "status": "failed",
                    "failure_kind": "provider_refusal",
                    "model": "a<b",
                    "raw_output": "stage answer",
                }
            },
            stage_metrics={
                "write_verifier": {
                    "model_turns": 1,
                    "tool_calls": 0,
                    "total_model_seconds": 5.31,
                    "total_input_tokens": 52164,
                    "total_output_tokens": 249,
                }
            },
        )
        table, details = page.split("</table>", 1)
        self.assertIn('href="#stage-write_verifier"', table)
        self.assertIn("a&lt;b", table)
        self.assertIn("provider_refusal", table)
        self.assertIn("5.31s", table)
        self.assertIn("52,164", table)
        self.assertIn(">0</td>", table)
        self.assertIn('id="stage-write_verifier"', details)
        self.assertIn("stage answer", details)

    def test_missing_metrics_and_large_history(self):
        page = self.archive(
            stages={"skipped": {"status": "skipped"}},
            review_memory=[{"body": "long text"}],
        )
        self.assertIn(">—</td>", page)
        self.assertIn('<details><summary>Previous findings and replies', page)
        self.assertIn("long text", page)
        self.assertIn('href="run.json" download', page)
        self.assertIn('id="challenger"', page)
        self.assertIn('id="coverage"', page)
