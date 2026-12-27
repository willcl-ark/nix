import unittest

from ralph_service.formal import runner
from ralph_service.formal.report import render_formal_report_html


def check(kind, status="passed", detail="1/1 configs", model="components/http"):
    return {"kind": kind, "model": model, "status": status, "detail": detail}


def summary(*rows, updated=(), matched=("components/http",)):
    return runner.verification_summary(
        matched, {"models_updated": updated, "verification_summary": list(rows)}
    )


class FormalCheckTests(unittest.TestCase):
    def test_edited_and_matched_models_are_not_execution_evidence(self):
        data = summary(check("spec-lint"), updated=["models/other"])
        self.assertEqual(data["checked"], [])
        self.assertEqual(data["updated"], ["models/other"])
        self.assertEqual(data["matched"], ["components/http"])
        self.assertFalse(data["complete"])
        self.assertTrue(data["limitations"])
        self.assertFalse(summary(matched=())["complete"])

    def test_required_and_optional_checks(self):
        rows = [check("check"), check("differential-check")]
        self.assertTrue(
            summary(*rows, check("differential-fuzz", "skipped"))["complete"]
        )
        self.assertFalse(summary(*rows, updated=["components/http"])["complete"])
        self.assertTrue(
            summary(*rows, check("spec-lint"), updated=["components/http"])["complete"]
        )
        self.assertFalse(
            summary(*rows, matched=["components/http", "lean/args"])["complete"]
        )
        self.assertFalse(summary(check("check"))["complete"])
        self.assertFalse(
            summary(*rows, check("differential-fuzz", "timeout"))["complete"]
        )

    def test_failures_are_distinct_from_skipped_or_unsubstantiated_results(self):
        for status in ("skipped", "timeout", "error", "not_applicable"):
            with self.subTest(status=status):
                data = summary(check("check", status))
                self.assertFalse(data["complete"])
                self.assertEqual(data["checked"], [])
        self.assertEqual(summary(check("check", detail=""))["checked"], [])
        data = summary(check("check", "failed"), check("differential-check"))
        self.assertFalse(data["complete"])
        self.assertEqual(data["checked"], ["components/http"])
        self.assertEqual(data["source"], "pass1")

    def test_partial_results_do_not_hide_missing_evidence(self):
        rows = [check("check"), check("differential-check")]
        self.assertFalse(summary(*rows, check("check", "skipped"))["complete"])
        missing_model = summary(
            check("check", model=""), check("differential-check", model=""), matched=[]
        )
        self.assertFalse(missing_model["complete"])
        self.assertEqual(missing_model["checked"], [])

    def test_audit_must_cover_each_candidate_once(self):
        candidates = [{"id": "one"}, {"id": "two"}]
        decisions = [{"candidate_id": "two"}, {"candidate_id": "one"}]
        runner._validate_audit(candidates, decisions)
        for partial in ([], decisions[:1], [decisions[0]] * 2):
            with self.assertRaises(ValueError):
                runner._validate_audit(candidates, partial)

    def test_no_findings_does_not_imply_all_checks_passed(self):
        data = summary(check("check", "timeout", "<script>oops</script>"))
        trace = {
            "number": 42,
            "pr_title": "Test",
            "head_sha": "a" * 40,
            "base_sha": "b" * 40,
            "merge_sha": "c" * 40,
            "verdict": "CLEAN",
            "verification": data,
            "surviving_findings": [],
            "dropped_candidates": [],
            "pass1": {"output": {}, "elapsed_seconds": 1, "tool_calls": 1},
            "pass2": {"skipped": True, "output": {}},
            "pass1_model": "first",
            "pass2_model": "second",
        }
        page = render_formal_report_html(trace, "")
        self.assertIn("No surviving findings", page)
        self.assertIn("Verification incomplete", page)
        self.assertIn("Reported by Pass 1", page)
        self.assertIn("timeout", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn(">CLEAN<", page)
