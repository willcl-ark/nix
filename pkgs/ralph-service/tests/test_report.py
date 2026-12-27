import json
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from ralph import artifacts, repository

from ralph_service import comments, evidence, report


class ReportTests(unittest.TestCase):
    @staticmethod
    def review_result(body):
        return {
            "schema_version": 1,
            "engine": {"name": "current"},
            "content": body,
            "run": {"status": "completed"},
            "output": {
                "schema_version": 2,
                "data": {
                    "schema_version": 2,
                    "coverage": {
                        "status": "complete",
                        "verification": {"status": "complete"},
                    },
                },
                "exports": {
                    "findings": [
                        {
                            "id": "finding:1",
                            "severity": "minor",
                            "title": "Approved finding",
                            "summary": "Approved summary.",
                            "body": body,
                            "path": "src/example.cpp",
                            "line": 12,
                            "side": "head",
                        }
                    ]
                },
            },
        }

    def test_merge_source_links_and_formal_sections_are_pinned(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository.git(root, "init")
            repository.git(root, "config", "user.name", "Test")
            repository.git(root, "config", "user.email", "test@example.com")
            path = root / "src/example.cpp"
            path.parent.mkdir()
            path.write_text("line from PR\nrepeated\nrepeated\n")
            repository.git(root, "add", ".")
            repository.git(root, "commit", "-qm", "PR")
            head = repository.git(root, "rev-parse", "HEAD").strip()
            path.write_text(
                "merged <only> [link](url)\nline from PR\nrepeated\nrepeated\n"
            )
            repository.git(root, "commit", "-qam", "Merge")
            merge = repository.git(root, "rev-parse", "HEAD").strip()
            result = self.review_result("Approved explanation.")
            result.update(
                head_sha=head, merge_sha=merge, base_sha="b" * 40, merge_base="c" * 40
            )
            findings = result["output"]["exports"]["findings"]
            findings[0]["line"] = 2
            findings.append(dict(findings[0], id="finding:2", line=1))
            findings.append(dict(findings[0], id="finding:3", line=3))
            comments.prepare_locations(result, root)
            self.assertEqual(
                result["merge_locations"]["src/example.cpp:3"],
                {"head_line": None, "excerpt": "repeated"},
            )
            first = f"12-{head}-1-1"
            second = f"12-{head}-2-1"
            for name in (first, second):
                report.save_report(
                    root, 12, result, name, github_repository="owner/repo"
                )
            report.save_formal_section(
                root,
                "core",
                12,
                head,
                {"status": "Incomplete", "markdown": "### Formal status"},
                source_report_id=first,
                report_base_url="/reports",
                archive_base_url="/archive",
            )
            html = (root / "reports" / f"{first}.html").read_text()
            self.assertIn(merge[:12], html)
            self.assertIn("src/example.cpp:3 · <code>repeated</code> (merge)", html)
            self.assertIn(f"/blob/{head}/src/example.cpp#L1", html)
            self.assertNotIn(f"/blob/{head}/src/example.cpp#L2", html)
            self.assertIn("merged &lt;only&gt; [link](url)", html)
            self.assertIn("Formal status", html)
            self.assertNotIn(
                "Formal status", (root / "reports" / f"{second}.html").read_text()
            )

    def test_long_report_navigation_uses_published_titles_and_anchors(self):
        result = self.review_result("Example")
        findings = result["output"]["exports"]["findings"]

        def render():
            record = report._public_record(123, result, "navigation")
            return report._html_report(record, "/archive", "/history")

        self.assertNotIn("Jump to a finding", render())
        for index in range(2, 6):
            findings.append(
                dict(
                    findings[0], id=f"finding:{index}", presented_title=f"Other {index}"
                )
            )
        findings[-1].update(severity="major", presented_title="Check `x` <unsafe>")
        page = render()
        navigation = page.split('<nav aria-label="Findings">')[1].split("</nav>")[0]
        self.assertIn("Jump to a finding", navigation)
        self.assertIn("Check <code>x</code> &lt;unsafe&gt;", navigation)
        self.assertLess(navigation.index("Check"), navigation.index("Approved finding"))
        for index in range(1, 6):
            self.assertIn(f'href="#finding-finding%3A{index}"', navigation)
            self.assertEqual(page.count(f'id="finding-finding:{index}"'), 1)
        result["run"]["status"] = "failed"
        self.assertNotIn("Jump to a finding", render())

    def test_review_footer_shows_elapsed_time_and_usage(self):
        result = self.review_result("Approved explanation.")
        result["run"].update(
            elapsed_seconds=123.1,
            usage={
                "tokens": {"input_tokens": 1200, "output_tokens": 300},
                "usage_complete": True,
            },
        )
        record = report._public_record(123, result, "footer")
        footer = report._html_report(record, "/archive", "/history").split("<footer>")[
            1
        ]
        self.assertIn("Review time 2m 3s", footer)
        self.assertIn("1,200 input / 300 output", footer)

    def test_report_stylesheet_url_changes_with_styles(self):
        result = self.review_result("Example")
        record = report._public_record(123, result, "styles")

        def stylesheet():
            html = report._html_report(record, "/archive", "/history")
            return html.split('href="report.css', 1)[1].split('"', 1)[0]

        original = stylesheet()
        with patch.object(
            report, "_report_style", return_value="header { color: red; }"
        ):
            self.assertNotEqual(original, stylesheet())

    def test_formal_bugs_precede_minor_findings_and_suggestions(self):
        result = self.review_result("Approved explanation.")
        findings = result["output"]["exports"]["findings"]
        for severity in ("critical", "major", "suggestion"):
            findings.append(
                dict(
                    findings[0],
                    id=f"finding:{severity}",
                    severity=severity,
                    title=f"Approved {severity}",
                )
            )
        record = report._public_record(123, result, "formal-bugs")
        url = "https://reports.example/formal/123/report.html"
        rendered = report._html_report(
            record,
            "/archive",
            "/history",
            formal_section={
                "status": "Bugs found",
                "report_url": url,
                "markdown": (
                    "### Formal verification (TLA+): Bugs found\n\n"
                    "**A formal finding.** (`should_fix`, `MODEL-FOUND`, `test`)\n\n"
                    f"[Formal verification report](<{url}>)"
                ),
            },
        )
        summary, details = rendered.split("1 critical finding", 1)
        text = []
        parser = HTMLParser()
        parser.handle_data = text.append
        parser.feed(summary)
        self.assertIn(
            "Bugs found View formal findings ↓ Full verification report", "".join(text)
        )
        self.assertIn("Bugs found", summary)
        self.assertIn('href="#formal-verification"', summary)
        self.assertIn(f'href="{url}"', summary)
        self.assertEqual(rendered.count('id="formal-verification"'), 1)
        self.assertEqual(rendered.count("A formal finding."), 1)
        self.assertIn("TLA+ model checking", details)
        self.assertEqual(rendered.count('class="finding-feedback"'), 4)
        formal = details.index("A formal finding.")
        self.assertLess(details.index("Approved critical"), formal)
        self.assertLess(details.index("Approved major"), formal)
        self.assertLess(formal, details.index("Approved finding"))
        self.assertLess(formal, details.index("Optional improvements"))

    def test_formal_bugs_prevent_a_clean_summary_without_code_findings(self):
        result = self.review_result("")
        result["output"]["exports"]["findings"] = []
        record = report._public_record(123, result, "formal-only")
        rendered = report._html_report(
            record,
            "/archive",
            "/history",
            formal_section={
                "status": "Bugs found",
                "report_url": "javascript:alert(1)",
                "markdown": (
                    "### Formal verification (TLA+): Bugs found\n\n"
                    "A formal finding.\n\n"
                    "[Formal verification report](<javascript:alert(1)>)"
                ),
            },
        )
        self.assertNotIn("no actionable findings", rendered.lower())
        self.assertIn("A formal finding.", rendered)
        self.assertNotIn('href="javascript:', rendered)
        self.assertNotIn('class="finding-feedback"', rendered)

    def test_other_formal_verdicts_link_to_the_detail_after_findings(self):
        result = self.review_result("Approved explanation.")
        record = report._public_record(123, result, "formal-status")
        plain = report._html_report(record, "/archive", "/history")
        self.assertNotIn("#formal-verification", plain)
        for verdict in (
            "No surviving findings",
            "Incomplete",
            "In progress",
            "Cancelled",
        ):
            with self.subTest(verdict=verdict):
                rendered = report._html_report(
                    record,
                    "/archive",
                    "/history",
                    formal_section={
                        "status": verdict,
                        "markdown": (
                            f"### Formal verification (TLA+): {verdict}\n\nAudit details."
                        ),
                    },
                )
                summary, details = rendered.split("Approved finding", 1)
                self.assertIn(verdict, summary)
                self.assertIn('href="#formal-verification"', summary)
                self.assertIn('id="formal-verification"', details)
                self.assertIn("Audit details.", details)

    def test_historical_context_is_projected_and_rendered_with_safe_links(self):
        result = self.review_result("Approved explanation.")
        item = {
            "claim": "Listening and discovery serve different purposes.",
            "relevance": "Preserve the Tor privacy boundary in this refactor.",
            "citations": [
                "https://example.org/discussion#comment-1",
                "javascript:alert(1)",
            ],
            "private": "internal item metadata",
        }
        source = {
            "source_id": "read-1",
            "kind": "comment",
            "url": "https://example.org/discussion#comment-1",
            "content": "Original rationale.",
            "notices": ["Comment truncated."],
            "provenance": [],
        }
        item["source_records"] = [{**source, "private": "internal adapter metadata"}]
        result["output"]["data"]["historical_context"] = {
            "coverage": {"status": "partial", "limitations": ["internal limit detail"]},
            "documented_rationale": [item],
            "inferred_rationale": [],
            "unresolved_disagreements": [],
            "captured_sources": [{"output": "private raw source"}],
            "omitted_sources": 3,
        }
        record = report._public_record(123, result, "historical-context")
        public = record["historical_context"]
        self.assertEqual(
            public["documented_rationale"],
            [
                {
                    "claim": item["claim"],
                    "relevance": item["relevance"],
                    "source_records": [source],
                    "citations": ["https://example.org/discussion#comment-1"],
                }
            ],
        )
        self.assertNotIn("captured_sources", public)
        self.assertNotIn("internal", json.dumps(public))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = report.save_report(root, 123, result, "historical-context")
            rendered = (root / "reports" / name).read_text()
        self.assertIn("<details>\n<summary>Background</summary>", rendered)
        self.assertLess(
            rendered.index(item["claim"]),
            rendered.index("</details>", rendered.index("<summary>Background")),
        )
        self.assertIn(item["claim"], rendered)
        self.assertIn(item["relevance"], rendered)
        self.assertIn('href="https://example.org/discussion#comment-1"', rendered)
        self.assertNotIn("javascript:", rendered)
        self.assertNotIn("private raw source", rendered)
        self.assertNotIn("internal limit detail", rendered)

    def test_historical_research_selection_survives_trace_and_public_report(self):
        for mode, status, question in (
            ("focused", "completed", "Why was this compatibility guard added?"),
            ("none", "skipped", ""),
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                selection = {
                    "mode": mode,
                    "reason": "The routing decision follows the changed behavior.",
                    "question": question,
                }
                stage = {
                    "status": status,
                    "historical_research": {**selection, "private": "internal detail"},
                }
                if status == "completed":
                    stage["limits"] = {
                        "tool_calls": {"limit": 12, "used": 4, "hit": False}
                    }
                result = self.review_result("Approved explanation.")
                result["output"]["data"]["stages"] = {"historical_context": stage}
                root = Path(directory)
                result["run"]["review_id"] = "pr:core:123:42:1"
                digest = evidence.save(root / "usage.sqlite3", "private-attempt", result)
                saved = artifacts.get(root / "evidence" / "objects", digest)
                self.assertEqual(
                    saved["output"]["data"]["stages"]["historical_context"][
                        "historical_research"
                    ],
                    stage["historical_research"],
                )
                report.save_report(root, 123, result, "research-selection")
                public = json.loads((root / "research-selection.json").read_text())
                self.assertNotIn(digest, json.dumps(public))
                self.assertNotIn("private-attempt", json.dumps(public))
                projected = public["stages"]["historical_context"]
                self.assertEqual(projected["status"], status)
                self.assertEqual(projected["historical_research"], selection)
                self.assertEqual(projected.get("limits"), stage.get("limits"))
                self.assertNotIn("internal detail", json.dumps(public))

    def test_feedback_controls_follow_eligible_findings_and_saved_identity(self):
        result = self.review_result("Approved explanation.")
        result["head_sha"] = "a" * 40
        first = result["output"]["exports"]["findings"][0]
        first.update(
            id="finding:suggestion", severity="suggestion", title="Optional change"
        )
        result["output"]["exports"]["findings"].append(
            {
                **first,
                "id": "finding:major",
                "severity": "major",
                "title": "Important change",
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = report.save_report(
                root, 123, result, "feedback-run", repository_id="gui"
            )
            rendered = (root / "reports" / name).read_text()
            self.assertIn('data-feedback-url="/feedback/gui/feedback-run"', rendered)
            self.assertLess(
                rendered.index("Important change"),
                rendered.index('data-finding-id="finding:major"'),
            )
            self.assertLess(
                rendered.index('data-finding-id="finding:major"'),
                rendered.index("Optional change"),
            )
            self.assertLess(
                rendered.index("Optional change"),
                rendered.index('data-finding-id="finding:suggestion"'),
            )
            for identifier in ("finding:major", "finding:suggestion"):
                anchor = f"finding-{identifier}"
                self.assertEqual(rendered.count(f'id="{anchor}"'), 1)
                self.assertIn(f'<section id="{anchor}"', rendered)
                self.assertIn(
                    f'href="#finding-{identifier.replace(":", "%3A")}"', rendered
                )
                self.assertLess(
                    rendered.index(f'id="{anchor}"'),
                    rendered.index(f'data-finding-id="{identifier}"'),
                )
            self.assertEqual(rendered.count('class="finding-feedback"'), 2)
            self.assertTrue((root / "reports/gui/finding-feedback.js").is_file())
            self.assertTrue((root / "reports/gui/finding-feedback.css").is_file())
            result["head_sha"] = "b" * 40
            result["output"]["exports"]["findings"] = []
            report.save_report(
                root, 123, result, "feedback-run", repository_id="gui", refresh=True
            )
            self.assertEqual(rendered, (root / "reports" / name).read_text())

        result = self.review_result("Unverified content.")
        result["output"]["data"]["coverage"]["verification"]["status"] = "failed"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = report.save_report(root, 123, result, "failed-feedback")
            rendered = (root / "reports" / name).read_text()
            self.assertNotIn('class="finding-feedback"', rendered)

    def test_feedback_only_tracks_approved_findings(self):
        result = self.review_result("Current explanation.")
        result["head_sha"] = "a" * 40
        record = report._public_record(123, result, "retained-feedback")
        retained = {
            "key": "history:123",
            "severity": "minor",
            "title": "Retained concern",
            "checked_head": "a" * 40,
            "status": "still_present",
            "reason": "Still present at this head.",
            "source_evidence": [{"path": "a.cpp", "line": 1, "side": "head"}],
        }
        record["review_memory"] = [
            retained,
            {**retained, "key": "history:unconfirmed", "status": "unclear"},
        ]
        rendered = report._html_report(
            record, "/traces/retained-feedback.html", "/traces/123/"
        )
        self.assertNotIn('data-finding-id="history:123"', rendered)
        self.assertNotIn('data-finding-id="history:unconfirmed"', rendered)
        self.assertEqual(rendered.count('class="finding-feedback"'), 1)

    def test_commit_parent_location_survives_saved_report_refresh(self):
        result = self.review_result(
            "Reorder only if every intermediate commit remains safe."
        )
        result["head_sha"] = "a" * 40
        finding = result["output"]["exports"]["findings"][0]
        finding.update(
            side="commit", commit="b" * 40, parent="c" * 40, severity="suggestion"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = report.save_report(
                root,
                123,
                result,
                "commit-review",
                repository_url="https://forge.example/o/r",
                github_repository="bitcoin/bitcoin",
            )
            human = (root / "reports" / name).read_text()
            saved = json.loads((root / "commit-review.json").read_text())
            report.save_report(root, 123, {}, "commit-review", refresh=True)
            self.assertEqual(human, (root / "reports" / name).read_text())
        self.assertEqual(saved["findings"][0]["parent"], "c" * 40)
        self.assertIn(f"/blob/{'c' * 40}/src/example.cpp#L12", human)
        self.assertIn(f"parent of {'b' * 12}", human)

    def test_escape_with_code_boxes_backticked_spans_after_escaping(self):
        self.assertEqual(
            report._escape_with_code("`<span>` & `a`"),
            "<code>&lt;span&gt;</code> &amp; <code>a</code>",
        )

    def test_human_report_links_saved_revision_and_preserves_literal_code(self):
        result = self.review_result("Add an explicit `#include <span>`. ")
        result["head_sha"] = "a" * 40
        result["base_sha"] = "b" * 40
        result["run"]["pr_title"] = "Add <span> tests"
        result["output"]["exports"]["findings"][0]["summary"] = (
            "Relies on a transitive <span> inclusion."
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = report.save_report(
                root,
                123,
                result,
                "linked-review",
                repository_url="https://forge.example/mirrors/core",
                github_repository="bitcoin/bitcoin",
            )
            human = (root / "reports" / name).read_text()
            saved = json.loads((root / "linked-review.json").read_text())
            report.save_report(root, 123, {}, "linked-review", refresh=True)
            self.assertEqual(human, (root / "reports" / name).read_text())
        self.assertEqual(saved["github_repository"], "bitcoin/bitcoin")
        self.assertIn('href="https://github.com/bitcoin/bitcoin/pull/123"', human)
        self.assertIn(
            f'href="https://github.com/bitcoin/bitcoin/commit/{"a" * 40}"', human
        )
        self.assertIn(
            f'href="https://github.com/bitcoin/bitcoin/blob/{"a" * 40}/src/example.cpp#L12"',
            human,
        )
        self.assertEqual(saved["pr_title"], "Add <span> tests")
        self.assertIn("<h1>Add &lt;span&gt; tests</h1>", human)
        self.assertIn("transitive &lt;span&gt; inclusion", human)
        self.assertIn("<details>", human)
        self.assertIn(f"/commit/{'a' * 40}", human)
        self.assertIn(f"/blob/{'a' * 40}/src/example.cpp#L12", human)
        self.assertIn(f"<code>{'a' * 12}</code>", human)

    def test_empty_report_excludes_old_prose_and_raw_coverage(self):
        result = self.review_result("Alternative approach: old optional proposal")
        result["output"]["exports"]["findings"] = []
        result["output"]["data"]["coverage"] = {
            "status": "partial",
            "verification": {"status": "partial"},
            "limitations": [
                "tests: unreviewed.cpp " * 300,
                "design: caller not checked",
            ],
        }
        result["output"]["data"]["concept_assessment"] = {
            "status": "no_concern",
            "summary": "Not approved for publication.",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = report.save_report(root, 123, result, "empty-review")
            human = (root / "reports" / name).read_text()
            archive = (root / name).read_text()
            saved = json.loads((root / "empty-review.json").read_text())
        self.assertIn("review is inconclusive", human)
        self.assertNotIn("Review coverage was incomplete", human)
        self.assertIn('href="/traces/empty-review.html#coverage"', human)
        self.assertIn('id="coverage"', archive)
        self.assertNotIn("Alternative approach", human)
        self.assertNotIn("unreviewed.cpp", human)
        self.assertNotIn("caller not checked", human)
        self.assertNotIn("Not approved for publication", human)
        self.assertIn("unreviewed.cpp", archive)
        self.assertEqual(saved["review"], result["content"])

    def test_challenger_comparison_preserves_disagreement_and_safe_evidence(self):
        evidence = {
            "path": "src/example.cpp",
            "line": 12,
            "side": "head",
            "excerpt": "if (height < activation) return;",
        }
        debug = {
            "schema_version": 2,
            "candidate_sources": {"tests:1": "tests"},
            "challenges": [
                {
                    "candidate_id": "tests:1",
                    "outcome": "refuted",
                    "reason": "The guard already covers activation.",
                    "source_evidence": [
                        {**evidence, "private": "unpublished-runner-value"}
                    ],
                }
            ],
            "stages": {
                "tests": {
                    "raw_output": json.dumps(
                        {
                            "findings": [
                                {
                                    "title": "<script>candidate()</script>",
                                    "path": "src/example.cpp",
                                    "line": 12,
                                    "side": "head",
                                }
                            ]
                        }
                    )
                },
                "verifier": {
                    "decisions": [
                        {
                            "candidate_ids": ["tests:1"],
                            "disposition": "supported",
                            "reason": "The guard applies to another entry point.",
                        }
                    ]
                },
            },
            "decisions": [
                {
                    "candidate_ids": ["tests:1"],
                    "disposition": "publish",
                    "reason": "The uncovered entry point is reachable.",
                    "finding": {"id": "finding:1", "title": "Check both entry points"},
                }
            ],
        }
        result = {
            "schema_version": 1,
            "engine": {"name": "current"},
            "output": {"schema_version": 2, "data": debug},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = report.save_report(root, 123, result, "challenge-review")
            public = json.loads((root / "challenge-review.json").read_text())
            rendered = (root / name).read_text()
        challenge = public["challenges"][0]
        self.assertEqual(challenge["source_evidence"], [evidence])
        self.assertEqual(challenge["verifier_disposition"], "supported")
        self.assertEqual(challenge["final_disposition"], "publish")
        self.assertIn('id="challenger"', rendered)
        self.assertIn("Refuted, then approved", rendered)
        self.assertIn("The guard applies to another entry point.", rendered)
        self.assertIn("&lt;script&gt;candidate()&lt;/script&gt;", rendered)
        self.assertNotIn("<script>candidate()</script>", rendered)
        self.assertNotIn("unpublished-runner-value", rendered)
        self.assertNotIn("unpublished-runner-value", json.dumps(public))

    def test_automatic_high_profile_reports_effective_settings(self):
        result = {
            "schema_version": 1,
            "engine": {
                "name": "current",
                "config": {
                    "profile": {
                        "name": "default",
                        "stages": {"tests": {"model": "cheap"}},
                    },
                    "high_profile": {
                        "name": "high",
                        "stages": {"tests": {"model": "strong"}},
                    },
                },
            },
            "output": {
                "schema_version": 2,
                "data": {
                    "schema_version": 2,
                    "profile_selection": {
                        "requested": "default",
                        "effective": "high",
                        "reason": "Consensus review requires high settings.",
                    },
                    "stages": {
                        "router": {"model": "router-choice", "status": "completed"}
                    },
                },
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = report.save_report(root, 123, result, "auto-high")
            public = json.loads((root / "auto-high.json").read_text())
            self.assertEqual(public["profile"], "high")
            self.assertEqual(
                public["models"], {"tests": "strong", "router": "router-choice"}
            )
            self.assertIn("Requested profile: default", (root / name).read_text())

    def test_retry_preserves_snapshot_and_recovers_missing_html(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = self.review_result("Original review")
            result["head_sha"] = "a" * 40
            result["run"]["review_completed_at"] = "2026-10-30T12:00:00Z"
            name = report.save_report(root, 123, result, "123-first")
            original_html = (root / name).read_bytes()
            original_review = (root / "reports" / name).read_bytes()
            original_json = (root / "123-first.json").read_bytes()
            self.assertIn(b'href="123/#run-123-first"', original_html)
            result["content"] = "Changed on retry"
            result["output"]["exports"]["findings"][0]["body"] = "Changed on retry"
            report.save_report(root, 123, result, "123-first")
            self.assertEqual((root / name).read_bytes(), original_html)
            self.assertEqual((root / "123-first.json").read_bytes(), original_json)
            (root / "reports" / name).unlink()
            (root / name).write_text("Old combined report")
            report.save_report(root, 123, result, "123-first")
            self.assertEqual((root / name).read_bytes(), original_html)
            self.assertEqual((root / "reports" / name).read_bytes(), original_review)
            (root / name).unlink()
            report.save_report(root, 123, result, "123-first")
            self.assertEqual((root / name).read_bytes(), original_html)
            second = report.save_report(root, 123, result, "123-rerun")
            self.assertIn("Changed on retry", (root / "reports" / second).read_text())
            self.assertEqual((root / name).read_bytes(), original_html)
            self.assertEqual(
                json.loads(original_json)["review_completed_at"],
                "2026-10-30T12:00:00Z",
            )

    def test_report_and_archive_share_run_without_republishing_diagnostics(self):
        result = {
            "schema_version": 1,
            "content": "Approved finding explanation.",
            "head_sha": "a" * 40,
            "engine": {"name": "current"},
            "run": {"status": "completed"},
            "output": {
                "schema_version": 2,
                "data": {
                    "schema_version": 2,
                    "coverage": {
                        "status": "partial",
                        "limitations": ["The integration suite was unavailable."],
                    },
                    "stages": {
                        "independent": {
                            "status": "completed",
                            "raw_output": "Rejected candidate claim.",
                        },
                    },
                },
                "exports": {"findings": []},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = report.save_report(
                root,
                123,
                result,
                "paired",
                repository_id="gui",
                report_base_url="https://example.org/report",
                archive_base_url="https://example.org/traces",
            )
            review = (root / "reports" / name).read_text()
            archive = (root / name).read_text()
            self.assertNotIn("Approved finding explanation.", review)
            self.assertIn("review is inconclusive", review)
            self.assertNotIn("Approved finding explanation.", archive)
            self.assertIn("Rejected candidate claim.", archive)
            self.assertNotIn("Rejected candidate claim.", review)
            self.assertNotIn("The integration suite was unavailable.", review)
            self.assertIn("The integration suite was unavailable.", archive)
            self.assertIn('href="https://example.org/traces/gui/paired.html"', review)
            self.assertIn('href="https://example.org/traces/gui/123/"', review)
            self.assertIn('href="https://example.org/report/gui/paired.html"', archive)
            self.assertEqual(len(list(root.rglob("paired.json"))), 1)
            self.assertTrue((root / "reports/gui/theme.js").is_file())

    def test_review_markdown_is_rendered_and_sanitized(self):
        review = """See [the fix](https://example.org/fix).

<details>
<summary>Details for <code>divide()</code></summary>

```cpp
if (value < 1) return;
```

</details>

<script>alert('review')</script>

<a href="javascript:alert(1)" onclick="alert(2)">unsafe link</a>
<img src="x" onerror="alert(3)">
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = report.save_report(
                root, 123, self.review_result(review), "markdown-review"
            )
            rendered = (root / "reports" / name).read_text()
            public = json.loads((root / "markdown-review.json").read_text())
        self.assertIn('<a href="https://example.org/fix"', rendered)
        self.assertIn("<details>", rendered)
        self.assertIn("<summary>Details for <code>divide()</code></summary>", rendered)
        self.assertIn("if (value &lt; 1) return;", rendered)
        self.assertNotIn(
            "<script",
            rendered.replace('<script src="theme.js" defer></script>', "").replace(
                '<script src="finding-feedback.js" defer></script>', ""
            ),
        )
        attributes = []

        class Tags(HTMLParser):
            def handle_starttag(self, tag, attrs):
                attributes.extend(attrs)

        Tags().feed(rendered)
        self.assertFalse(any(key.startswith("on") for key, _ in attributes))
        self.assertFalse(
            any(value and value.startswith("javascript:") for _, value in attributes)
        )
        self.assertEqual(public["review"], review)

    def test_finding_summary_and_explanation_survive_public_report(self):
        finding = {
            "id": "finding:1",
            "severity": "major",
            "title": "Handle a zero divisor",
            "summary": "A zero divisor crashes the operation.",
            "body": "Reject zero before dividing the supplied value.",
        }
        source = {
            "citation_id": "source:example",
            "path": "src/example.cpp",
            "line": 12,
            "end_line": 12,
            "side": "head",
            "excerpt": "return value / divisor;",
        }
        for engine_name in ("current", "external"):
            with (
                self.subTest(engine=engine_name),
                tempfile.TemporaryDirectory() as directory,
            ):
                result = {
                    "schema_version": 1,
                    "engine": {"name": engine_name},
                    "output": {
                        "schema_version": 2,
                        "data": {
                            "schema_version": 2,
                            "decisions": [
                                {
                                    "disposition": "publish",
                                    "finding": finding,
                                    "source_evidence": [{**source, "private": "omit"}],
                                }
                            ],
                            "finding_attribution": [
                                {
                                    "finding_id": "finding:1",
                                    "verified_by": "verifier",
                                    "judged_by": "judge",
                                    "judged_by_model": "judge-model",
                                    "edited_by": "judge",
                                }
                            ],
                        },
                        "exports": {"findings": [finding]},
                    },
                }
                root = Path(directory)
                name = report.save_report(root, 123, result, "finding-review")
                rendered = (root / name).read_text()
                self.assertIn('id="coverage"', rendered)
                public = json.loads((root / "finding-review.json").read_text())
                for field in ("summary", "body"):
                    self.assertIn(finding[field], rendered)
                    self.assertEqual(public["findings"][0][field], finding[field])
                if engine_name == "current":
                    self.assertEqual(
                        public["decisions"][0]["source_evidence"], [source]
                    )
                    self.assertEqual(
                        public["finding_attribution"][0]["judged_by"], "judge"
                    )
                    self.assertEqual(
                        public["finding_attribution"][0]["judged_by_model"],
                        "judge-model",
                    )

    def test_experiment_artifacts_are_visible_without_exposing_runner_internals(self):
        command = {
            "id": "command:1",
            "finding_id": "finding:1",
            "side": "head",
            "revision": "a" * 40,
            "command": "python test_repro.py",
            "status": "completed",
            "exit_code": 1,
            "output": "AssertionError: <expected>",
            "patch": "+++ test_repro.py\n+assert False\n",
            "capture_complete": True,
            "private_environment": "PRIVATE-CREDENTIAL",
        }
        result = {
            "schema_version": 1,
            "engine": {"name": "current"},
            "run": {"status": "completed"},
            "output": {
                "schema_version": 2,
                "data": {
                    "schema_version": 2,
                    "coverage": {
                        "status": "complete",
                        "experiments": {
                            "status": "partial",
                            "limitations": ["Control unavailable"],
                        },
                    },
                    "stages": {
                        "write_verifier": {
                            "status": "completed",
                            "results": [
                                {
                                    "finding_id": "finding:1",
                                    "outcome": "inconclusive",
                                    "reason": "Control unavailable",
                                    "command_ids": ["command:1"],
                                }
                            ],
                            "execution": {
                                "head_sha": "a" * 40,
                                "commands": [command],
                                "private_path": "PRIVATE-CREDENTIAL",
                            },
                        }
                    },
                },
                "exports": {"findings": []},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = report.save_report(root, 123, result, "experiment-review")
            html = (root / name).read_text()
            public = json.loads((root / "experiment-review.json").read_text())
        execution = public["stages"]["write_verifier"]["execution"]
        self.assertEqual(execution["commands"][0]["patch"], command["patch"])
        self.assertEqual(execution["commands"][0]["exit_code"], 1)
        self.assertEqual(public["status"], "completed")
        self.assertEqual(public["coverage"]["experiments"]["status"], "partial")
        self.assertIn("AssertionError: &lt;expected&gt;", html)
        self.assertIn("Experiment evidence", html)
        self.assertNotIn("PRIVATE-CREDENTIAL", html + json.dumps(public))

    def test_optional_refusals_keep_approved_findings_and_explain_missing_work(self):
        result = self.review_result("Approved explanation.")
        result["output"]["data"]["stages"] = {
            "router": {
                "status": "failed",
                "turns": [
                    {
                        "status": "failed",
                        "error": {
                            "code": "refusal",
                            "message": "PRIVATE-PROVIDER-TEXT",
                        },
                    }
                ],
            },
            "write_verifier": {"status": "failed", "failure_kind": "cyber_refusal"},
        }
        public = report._public_record(123, result, "optional-refusal")
        self.assertEqual(public["stages"]["router"]["failure_kind"], "provider_refusal")
        self.assertEqual(public["status"], "completed")
        self.assertEqual(len(public["findings"]), 1)
        self.assertEqual(public["provisional_findings"], [])
        rendered = report._html_report(
            public, "https://reports.example/archive", "/history"
        )
        summary, details = rendered.split("Approved finding", 1)
        self.assertIn('href="#review-limitations"', summary)
        self.assertIn('id="review-limitations"', details)
        self.assertIn("Review limitations", details)
        self.assertNotIn("Provider refusals", summary)
        self.assertIn("conservative full-review plan", details)
        self.assertIn("Experiments remain incomplete", rendered)
        self.assertIn("cybersecurity restriction", rendered)
        self.assertNotIn("Review failed", rendered)
        self.assertNotIn("PRIVATE-PROVIDER-TEXT", rendered)

    def test_judge_failure_shows_only_validated_provisional_findings(self):
        result = self.review_result("Provisional explanation.")
        finding = result["output"]["exports"]["findings"].pop()
        finding["title"] = "Provisional concern"
        finding["private"] = "PRIVATE-FINDING-DATA"
        result["run"]["status"] = "failed"
        result["output"]["data"]["coverage"]["verification"]["status"] = "failed"
        stages = result["output"]["data"]["stages"] = {
            "verifier": {
                "status": "completed",
                "decisions": [
                    {"disposition": "supported", "finding": finding},
                    {"disposition": "refuted", "finding": None},
                    {"disposition": "unresolved", "finding": None},
                ],
                "raw_output": '{"finding": "UNVALIDATED-CLAIM"}',
            },
            "judge": {"status": "failed", "failure_kind": "cyber_refusal"},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = report.save_report(root, 123, result, "provisional")
            saved = (root / "provisional.json").read_bytes()
            public = json.loads(saved)
            self.assertEqual(public["status"], "failed")
            self.assertEqual(public["findings"], [])
            self.assertEqual(len(public["provisional_findings"]), 1)
            self.assertNotIn("PRIVATE-FINDING-DATA", saved.decode())
            rendered = (root / "reports" / name).read_text()
            self.assertIn("Review failed", rendered)
            self.assertIn("cybersecurity restriction", rendered)
            self.assertIn("Provisional concern", rendered)
            self.assertIn("have not received final adjudication", rendered)
            self.assertNotIn("UNVALIDATED-CLAIM", rendered)
            self.assertNotIn('class="finding-feedback"', rendered)
            report.save_report(root, 123, {}, "provisional", refresh=True)
            self.assertEqual((root / "provisional.json").read_bytes(), saved)
            self.assertIn("Provisional concern", (root / "reports" / name).read_text())
        stages["verifier"]["status"] = "invalid"
        public = report._public_record(123, result, "invalid-verifier")
        self.assertEqual(public["provisional_findings"], [])
        stages["verifier"]["status"] = "completed"
        stages["judge"]["status"] = "completed"
        public = report._public_record(123, result, "completed-judge")
        self.assertEqual(public["provisional_findings"], [])

    def test_failed_review_exports_status_and_safe_provider_diagnostic(self):
        result = {
            "schema_version": 1,
            "engine": {"name": "current"},
            "run": {"status": "failed"},
            "output": {
                "schema_version": 2,
                "data": {
                    "schema_version": 2,
                    "stages": {
                        "verifier": {
                            "status": "failed",
                            "error_message": "Unsupported parameter: max_tool_calls <bad>",
                            "http_status": 400,
                            "response_body": "PRIVATE-CREDENTIAL",
                            "headers": {"Authorization": "PRIVATE-CREDENTIAL"},
                        }
                    },
                },
                "exports": {"findings": []},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = report.save_report(root, 123, result, "failed-review")
            html = (root / name).read_text()
            human = (root / "reports" / name).read_text()
            public = json.loads((root / "failed-review.json").read_text())
        self.assertIn("Review failed during source verification", human)
        self.assertIn('href="/traces/failed-review.html#coverage"', human)
        self.assertIn("Run ended:", human)
        self.assertNotIn("Completed:", human)
        self.assertEqual(public["status"], "failed")
        self.assertEqual(public["stages"]["verifier"]["http_status"], 400)
        self.assertIn("Review failed", html)
        self.assertIn("Unsupported parameter: max_tool_calls &lt;bad&gt;", html)
        self.assertNotIn("PRIVATE-CREDENTIAL", html + json.dumps(public))

    def test_unknown_schema_does_not_export_retained_findings(self):
        result = {
            "schema_version": 1,
            "output": {
                "schema_version": 1,
                "exports": {
                    "review_memory": [{"severity": "major", "status": "unclear"}],
                },
            },
        }
        self.assertEqual(len(report.core_trace.unresolved_memory(result)), 1)
        result["schema_version"] = True
        self.assertEqual(report.core_trace.review_memory_export(result), [])
        result["schema_version"] = 1
        result["output"]["schema_version"] = 0
        self.assertEqual(report.core_trace.review_memory_export(result), [])

    def test_public_report_escapes_markup_and_excludes_private_data(self):
        secret = "PRIVATE-CREDENTIAL"
        hostile = "<script>alert('review')</script>"
        debug = {
            "instructions": secret,
            "review_input": secret,
            "private_state": {"token": secret},
            "coverage": {
                "status": "partial",
                "limitations": ["tests: Output failed validation"],
                "private": secret,
            },
            "decisions": [{"disposition": "reject", "private": secret}],
            "finding_attribution": [{"finding_id": "finding:1", "private": secret}],
            "concept_assessment": {"status": "verified", "private": secret},
            "stages": {
                "independent": {
                    "status": "completed",
                    "raw_output": hostile,
                    "private": secret,
                    "turns": [{"input": secret, "instructions": secret}],
                    "tools": [
                        {"name": "read_file", "arguments": secret, "output": secret}
                    ],
                }
            },
        }
        result = {
            "schema_version": 1,
            "head_sha": "a" * 40,
            "base_sha": "b" * 40,
            "content": hostile,
            "engine": {"name": "current"},
            "output": {
                "schema_version": 2,
                "data": {"schema_version": 2, **debug},
                "exports": {
                    "findings": [],
                    "review_memory": [
                        {
                            "key": "prior:1",
                            "title": "Prior concern",
                            "status": "unclear",
                            "body": hostile,
                        }
                    ],
                    "backport_assessment": {
                        "verdict": "Needs clarification",
                        "summary": hostile,
                        "limitations": ["Original PR unavailable"],
                        "private": secret,
                    },
                },
            },
            "run": {"status": "completed", "metrics": {}, "attempt": {}},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = report.save_report(root, 123, result, "123-abcdef")
            html = (root / name).read_text()
            public = (root / "123-abcdef.json").read_text()
        self.assertEqual(json.loads(public)["base"], result["base_sha"])
        self.assertIn(result["base_sha"], html)
        for limitation in debug["coverage"]["limitations"]:
            self.assertIn(limitation, html)
            self.assertIn(limitation, json.loads(public)["coverage"]["limitations"])
        self.assertNotIn(secret, html + public)
        self.assertNotIn("<script>alert", html)
        self.assertIn("&lt;script&gt;alert", html)
        self.assertEqual(json.loads(public)["review"], hostile)
        self.assertEqual(
            json.loads(public)["review_memory"],
            result["output"]["exports"]["review_memory"],
        )
        self.assertEqual(
            json.loads(public)["backport_assessment"]["verdict"], "Needs clarification"
        )
        self.assertEqual(
            json.loads(public)["backport_assessment"]["limitations"],
            ["Original PR unavailable"],
        )


if __name__ == "__main__":
    unittest.main()
