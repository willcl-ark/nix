import unittest

from ralph_service import formal_findings
from ralph_service.formal.checks import verification_summary
from ralph_service.formal.report import render_formal_report_html


class FormalFindingTests(unittest.TestCase):
    def test_saved_section_labels_origins_without_changing_the_prose(self):
        section = (
            "### Formal verification (TLA+): Bugs found\n\n"
            "**First** (`should_fix`, `MODEL-FOUND`, `a`)\n\n"
            "Keep the literal `MODEL-FOUND` tag in the body.\n\n"
            "**Second** (`minor`, `CODE-READING`)\n"
        )
        rendered = formal_findings.annotate(section, {})
        self.assertIn("**First** · **TLA+ model checking**", rendered)
        self.assertIn("**Second** · **Source inspection**", rendered)
        self.assertIn("Keep the literal `MODEL-FOUND`", rendered)
        self.assertIn("`should_fix`, `a`", rendered)

    def test_formal_cards_show_only_recorded_provenance(self):
        trace = {
            "number": 42,
            "verdict": "BUGS FOUND",
            "verification": verification_summary([], {}),
            "pr_title": "Test",
            "head_sha": "a" * 40,
            "base_sha": "b" * 40,
            "merge_sha": "d" * 40,
            "surviving_findings": [
                {"candidate_id": "a", "provenance": "MODEL-FOUND"},
                {"candidate_id": "b", "provenance": "CODE-READING"},
                {"candidate_id": "c"},
            ],
            "dropped_candidates": [],
            "pass1": {"output": {}, "elapsed_seconds": 1, "tool_calls": 1},
            "pass2": {"skipped": True, "output": {}},
            "pass1_model": "first",
            "pass2_model": "second",
        }
        rendered = render_formal_report_html(trace, "")
        self.assertEqual(rendered.count("TLA+ model checking"), 1)
        self.assertEqual(rendered.count("Source inspection"), 1)
        self.assertIn("Origin unavailable", rendered)

    def test_nearby_links_use_matching_revision_and_published_location(self):
        finding = {
            "id": "finding:1",
            "severity": "major",
            "path": "src/view.cpp",
            "line": 1470,
            "side": "head",
        }
        record = {
            "status": "completed",
            "findings_export_status": "supported",
            "findings": [
                finding,
                dict(finding, path="src/other.cpp", id="elsewhere"),
                dict(finding, side="base", id="base"),
                dict(finding, side="commit", id="commit"),
                dict(finding, severity="suggestion", id="suggestion"),
                dict(finding, id="distant", line=1520),
                dict(finding, id=None),
            ],
        }
        header = "**First** (`should_fix`, `MODEL-FOUND`, `a`)\n\n"

        def check(location, expected):
            text = formal_findings.annotate(header + location, record)
            self.assertEqual(text.count("#finding-"), int(expected))
            if expected:
                self.assertIn("[Nearby major finding](#finding-finding%3A1)", text)

        check("Location: [`src/view.cpp:1464`](<https://example.org>)", True)
        record["merge_sha"] = "d" * 40
        check("Merge: `src/view.cpp:1464`", True)
        check("PR head: [`src/view.cpp:1464`](<https://example.org>)", False)
        finding["merge_location"] = {"head_line": 11}
        check("PR head: [`src/view.cpp:11`](<https://example.org>)", True)
        check("PR head: [`src/view.cpp:1464`](<https://example.org>)", False)
        check("Location: [`src/view.cpp:1464`](<https://example.org>)", False)
        record["status"] = "failed"
        check("Merge: `src/view.cpp:1464`", False)
        record["status"] = "completed"
        record["coverage"] = {"verification": {"status": "failed"}}
        check("Merge: `src/view.cpp:1464`", False)

    def test_review_links_target_nearby_surviving_formal_findings(self):
        finding = {
            "id": "finding:1",
            "severity": "major",
            "path": "src/view.cpp",
            "line": 1470,
            "merge_location": {"head_line": 11},
        }
        record = {
            "status": "completed",
            "merge_sha": "d" * 40,
            "findings_export_status": "supported",
            "findings": [finding, dict(finding, id="base", side="base")],
        }
        url = "https://example.org/formal/report.html"
        candidate = {
            "candidate_id": "case:1",
            "path": "./src/view.cpp",
            "line": 1464,
            "head_line": 9,
            "provenance": "MODEL-FOUND",
        }
        evidence = [
            candidate,
            dict(candidate, candidate_id="b", head_line=None, provenance="CODE-READING"),
            dict(candidate, candidate_id="far", head_line=1464),
            dict(candidate, candidate_id="wrong", path="src/other.cpp"),
            dict(candidate, candidate_id=""),
        ]
        links = formal_findings.nearby_links(record, evidence, url)
        self.assertEqual(list(links), ["finding:1"])
        link = links["finding:1"]
        self.assertEqual(link.count("<a "), 2)
        self.assertIn(f'href="{url}#finding-case%3A1"', link)
        self.assertIn("Nearby formal finding", link)
        self.assertIn("TLA+ model checking", link)
        self.assertIn("Source inspection", link)
        self.assertNotIn("confirmed", link.lower())
        for bad_url in (None, "javascript:alert(1)", "https://user@host/"):
            self.assertEqual(formal_findings.nearby_links(record, evidence, bad_url), {})
        record["status"] = "failed"
        self.assertEqual(formal_findings.nearby_links(record, evidence, url), {})
