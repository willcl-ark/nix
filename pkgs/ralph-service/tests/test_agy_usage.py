"""Gemini quota collection tests without running agy."""

import json
import subprocess
import unittest
from unittest.mock import patch

from ralph_service import agy_usage


def bucket(bucket_id, window, remaining, reset=None):
    result = {"id": bucket_id, "window": window, "remaining_fraction": remaining}
    if reset is not None:
        result["reset_time"] = reset
    return result


OUTPUT = {
    "status": "SUCCESS",
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        bucket("gemini-weekly", "weekly", 0.95, "2026-12-18T20:58:48Z"),
                        bucket("gemini-5h", "5h", 0.25, "2026-12-14T13:09:51Z"),
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        bucket("3p-weekly", "weekly", 1),
                        bucket("3p-5h", "5h", 1),
                    ],
                },
            ]
        },
    },
}


class AgyUsageTests(unittest.TestCase):
    def collect(self, stdout=None, error=None):
        completed = subprocess.CompletedProcess([], 0, stdout=stdout, stderr=b"")
        with patch.object(
            agy_usage.subprocess, "run", return_value=completed, side_effect=error
        ) as run:
            result = agy_usage.collect_usage("/bin/agy")
        self.assertEqual(run.call_args.args[0], ["/bin/agy", "usage", "--json"])
        return result

    def test_reports_only_gemini_windows(self):
        result = self.collect(json.dumps(OUTPUT).encode())
        self.assertEqual(result["provider"], "gemini")
        self.assertEqual(result["status"], "ok")
        self.assertIsNotNone(result["observed_at"])
        windows = {window["name"]: window for window in result["windows"]}
        self.assertEqual(set(windows), {"Weekly", "5-hour"})
        self.assertAlmostEqual(windows["Weekly"]["used_percent"], 5)
        self.assertEqual(windows["Weekly"]["resets_at"], "2026-12-18T20:58:48Z")
        self.assertEqual(windows["Weekly"]["window_seconds"], 604800)
        self.assertAlmostEqual(windows["5-hour"]["used_percent"], 75)
        self.assertEqual(windows["5-hour"]["window_seconds"], 18000)

    def test_failures_are_unavailable(self):
        for stdout, error in (
            (None, subprocess.CalledProcessError(1, "agy")),
            (None, subprocess.TimeoutExpired("agy", 60)),
            (None, FileNotFoundError()),
            (b"not json", None),
            (b'{"status": "ERROR"}', None),
            (json.dumps({"command": {"data": {"groups": []}}}).encode(), None),
        ):
            with self.subTest(stdout=stdout, error=error):
                result = self.collect(stdout, error)
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(result["windows"], [])
                self.assertIsNone(result["observed_at"])

    def test_invalid_fractions_are_skipped(self):
        output = json.loads(json.dumps(OUTPUT))
        output["command"]["data"]["groups"][0]["buckets"] = [
            bucket("gemini-weekly", "weekly", "0.5"),
            bucket("gemini-5h", "5h", True),
        ]
        result = self.collect(json.dumps(output).encode())
        self.assertEqual(result["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
