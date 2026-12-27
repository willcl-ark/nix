import unittest
from unittest.mock import Mock

from ralph_service import evidence, http_server


class BadgeTests(unittest.TestCase):
    def test_unreadable_review_returns_unavailable(self):
        jobs = Mock()
        jobs.latest_completed_result.side_effect = evidence.EvidenceError("private")
        handler = Mock()
        with self.assertLogs(level="ERROR") as logs:
            http_server._serve_badge(handler, jobs, None, 42)
        handler.send_error.assert_called_once_with(503)
        handler.wfile.write.assert_not_called()
        self.assertNotIn("private", str(logs.output))
