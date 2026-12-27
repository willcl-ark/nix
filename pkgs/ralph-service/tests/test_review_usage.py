import unittest

from ralph_service.review_usage import summary


class ReviewUsageTests(unittest.TestCase):
    def test_duration_and_ledger_usage_take_priority_over_model_totals(self):
        record = {
            "elapsed_seconds": 125.7,
            "metrics": {"total_model_seconds": 634, "total_input_tokens": 1},
            "usage": {
                "usage_complete": True,
                "tokens": {
                    "input_tokens": 1000234,
                    "output_tokens": 4567,
                    "reasoning_tokens": 3000,
                },
            },
        }
        self.assertEqual(
            summary(record),
            "Review time 2m 6s · Tokens 1,000,234 input / 4,567 output",
        )

    def test_model_time_is_labelled_and_partial_usage_stays_partial(self):
        record = {
            "metrics": {"total_model_seconds": 2619.88},
            "usage": {"usage_complete": False, "tokens": {"input_tokens": 345}},
        }
        self.assertEqual(
            summary(record), "Model time 43m 40s · Tokens 345 input (partial)"
        )

    def test_unreported_metrics_do_not_become_zero_or_estimated_charges(self):
        self.assertEqual(summary({}), "")
        self.assertEqual(summary({"elapsed_seconds": 0.2}), "Review time <1s")
        self.assertEqual(
            summary(
                {
                    "metrics": {"total_model_seconds": 0, "estimated_cost_usd": 9},
                    "usage": {"tokens": {"input_tokens": None, "output_tokens": None}},
                }
            ),
            "",
        )
