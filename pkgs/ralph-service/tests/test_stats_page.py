import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ralph.usage import Ledger
from ralph_service import history, jobs, report, stats, stats_page


class StatsPageTests(unittest.TestCase):
    def test_refusal_recovered_by_another_model_is_counted(self):
        debug = {
            "stages": {
                "judge": {
                    "model": "fallback",
                    "status": "completed",
                    "refused_attempt": {
                        "model": "primary",
                        "status": "failed",
                        "failure_kind": "cyber_refusal",
                    },
                }
            }
        }
        self.assertEqual(
            stats._refusals(debug, "cyber_refusal"),
            [{"stage": "judge", "model": "primary"}],
        )

    def test_cyber_refusals_count_reviews_and_link_filterable_reports(self):
        refusal = "This content was flagged for possible cybersecurity risk."
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports = root / "reports"
            store = jobs.JobStore(root / "jobs.sqlite3")
            for number, error in (
                (42, refusal),
                (43, "Request timed out"),
                (44, None),
                (45, None),
            ):
                store.enqueue(
                    number,
                    "main",
                    "a" * 40,
                    "opened",
                    engine_identity={"name": "current"},
                )
                job = store.claim()
                result = {
                    "schema_version": 1,
                    "head_sha": "a" * 40,
                    "run": {"status": "failed"},
                    "engine": {"name": "current"},
                    "output": {
                        "schema_version": 2,
                        "exports": {"findings": []},
                        "data": {
                            "schema_version": 2,
                            "stages": {
                                name: {
                                    "model": "test-model",
                                    "status": "failed",
                                    "error_message": error,
                                    # Review prose must never classify a refusal.
                                    "raw_output": refusal,
                                }
                                for name in ("judge", "write_verifier")
                            },
                        },
                    },
                }
                if number in (44, 45):
                    result["run"]["status"] = "completed"
                    result["output"]["data"]["stages"] = {
                        "router": {
                            "status": "failed",
                            "model": "test-model",
                            "turns": [
                                {
                                    "status": "failed",
                                    "error": {
                                        "code": "refusal",
                                        "message": refusal
                                        if number == 44
                                        else "Provider refused",
                                    },
                                }
                            ],
                        }
                    }
                store.save_result(job, result)
                store.complete(job)
                report.save_report(
                    reports,
                    number,
                    result,
                    f"{number}-{'a' * 40}-{job['id']}-{job['generation']}",
                )
            summary = stats.collect_stats(root, reports)
            self.assertEqual(summary["overview"]["cyber_refusal_reviews"], 2)
            by_number = {item["number"]: item for item in summary["reviews"]}
            self.assertEqual(
                by_number[42]["cyber_refusals"],
                [
                    {"stage": name, "model": "test-model"}
                    for name in ("judge", "write_verifier")
                ],
            )
            self.assertEqual(by_number[43]["cyber_refusals"], [])
            self.assertEqual(by_number[45]["cyber_refusals"], [])
            self.assertEqual(
                by_number[44]["cyber_refusals"],
                [{"stage": "router", "model": "test-model"}],
            )
            page = stats_page._reviews_html(summary, None, "https://reports.example")
            overview = stats_page._html(summary, None, None)
            self.assertIn(
                'href="reviews/#warning=cyber&amp;runs=all">2 with cyber refusals',
                overview,
            )
            self.assertIn("50.0% of saved reviews", overview)
            self.assertEqual(page.count('data-filter="cyber"'), 2)
            self.assertIn('<option value="cyber">', page)
            self.assertEqual(page.count('data-filter="refused"'), 1)
            self.assertIn("Provider refusal: router / test-model", page)
            self.assertEqual(page.count(">[cyber]</span>"), 2)
            self.assertIn('</a></span><span class="outcome-badge', page)
            self.assertIn(
                'title="Review failed. Cyber refusal: '
                'judge / test-model; write_verifier / test-model"',
                page,
            )
            self.assertIn("https://reports.example/42-", page)
            self.assertNotIn(refusal, page)

    def test_outcome_tag_shows_most_specific_cause(self):
        refusal = [{"stage": "judge", "model": None}]
        for expected, review in (
            ("completed", {"review_status": "completed"}),
            (
                "completed",
                {"review_status": "completed", "verification_status": "unknown"},
            ),
            (
                "unverified",
                {"review_status": "completed", "verification_status": "failed"},
            ),
            (
                "completed",
                {"review_status": "completed", "verification_status": "partial"},
            ),
            ("failed", {"review_status": "failed", "verification_status": "failed"}),
            ("provisional", {"review_status": "failed", "provisional_findings": 2}),
            (
                "refused",
                {
                    "review_status": "failed",
                    "provisional_findings": 2,
                    "provider_refusals": refusal,
                },
            ),
            (
                "cyber",
                {
                    "review_status": "failed",
                    "provider_refusals": refusal,
                    "cyber_refusals": refusal,
                },
            ),
        ):
            with self.subTest(expected=expected, review=review):
                tag, html = stats_page._outcome_tag(review)
                self.assertEqual(tag, expected)
                if expected == "completed":
                    self.assertEqual(html, "")
                else:
                    self.assertIn(f">[{expected}]</span>", html)
                    self.assertIn("<svg ", html)
        self.assertIn("Provider refusal: judge / unknown model", html)

    def test_repository_scopes_preserve_same_number_reviews_and_source_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = jobs.JobStore(root / "jobs.sqlite3")
            repositories = {
                key: {
                    "repository": name,
                    "repository_url": "https://forge.example/" + name,
                }
                for key, name in (
                    ("core", "bitcoin/bitcoin"),
                    ("gui", "bitcoin-core/gui-qml"),
                )
            }
            repositories["gui"]["github_repository"] = "bitcoin-core/gui-qml"
            reports = root / "reports"
            ledger = Ledger(root / "usage.sqlite3")
            for key in repositories:
                scoped = store.for_repository(key)
                scoped.enqueue(
                    123, "main", "a" * 40, "opened", engine_identity={"name": "current"}
                )
                job = scoped.claim()
                result = {
                    "schema_version": 1,
                    "head_sha": "a" * 40,
                    "engine": {"name": "current"},
                    "output": {
                        "schema_version": 2,
                        "exports": {"findings": []},
                        "data": {},
                    },
                }
                scoped.save_result(job, result)
                scoped.complete(job)
                review_id = (
                    f"pr:123:{job['id']}:{job['generation']}"
                    if key == "core"
                    else f"pr:gui:123:{job['id']}:{job['generation']}"
                )
                token = ledger.start("tests", "test-model", review_id)
                ledger.complete(
                    token,
                    {
                        "id": key,
                        "usage": {
                            "input_tokens": 10 if key == "core" else 20,
                            "output_tokens": 1,
                        },
                    },
                )
                report.save_report(
                    reports,
                    123,
                    result,
                    f"123-{'a' * 40}-{job['id']}-{job['generation']}",
                    repository_id=key,
                    **repositories[key],
                )
            summary = stats.collect_stats(root, reports, repositories=repositories)
            self.assertEqual(summary["inventory"]["unique_prs"], 2)
            self.assertEqual(
                {item["repository_id"] for item in summary["reviews"]}, {"core", "gui"}
            )
            for key in repositories:
                scoped = summary["repositories"][key]
                self.assertEqual(scoped["inventory"]["unique_prs"], 1)
                self.assertEqual(
                    [item["repository_id"] for item in scoped["reviews"]], [key]
                )
                self.assertEqual(
                    scoped["reviews"][0]["tokens"]["input"], 10 if key == "core" else 20
                )
            output = reports / "stats"
            stats_page.save_stats(
                output,
                summary,
                None,
                "https://reports.example",
                archive_base_url="https://reports.example.org/traces",
            )
            page = (output / "reviews/index.html").read_text()
            self.assertEqual(page.count('data-latest="1"'), 2)
            self.assertIn("https://reports.example/123-", page)
            self.assertIn("https://reports.example/gui/123-", page)
            self.assertIn("bitcoin/bitcoin", page)
            self.assertIn("bitcoin-core/gui-qml", page)
            self.assertNotIn("https://forge.example/bitcoin-core/gui-qml", page)
            self.assertIn("https://github.com/bitcoin-core/gui-qml/pull/123", page)
            gui = (output / "repos/gui/reviews/index.html").read_text()
            self.assertIn("bitcoin-core/gui-qml", gui)
            self.assertIn("https://reports.example/gui/123-", gui)
            self.assertNotIn("https://reports.example/123-", gui)
            self.assertIn('href="../../../reviews/"', gui)

            pr = (output / "reviews/pr-123.html").read_text()
            self.assertIn("https://reports.example/123-", pr)
            self.assertIn("https://reports.example/gui/123-", pr)
            gui_pr = (output / "repos/gui/reviews/pr-123.html").read_text()
            self.assertIn("https://reports.example/gui/123-", gui_pr)
            self.assertNotIn("https://reports.example/123-", gui_pr)

            # Finished reviews appear in the month they started; every
            # repository's Tokens page reads the same files.
            (month,) = summary["token_months"].values()
            stage, model = month["names"]
            self.assertEqual((stage, model), ("tests", "test-model"))
            self.assertEqual(
                {
                    month["reviews"][run[0]][1]: run[month["run_fields"].index("input")]
                    for run in month["runs"]
                },
                {"core": 10, "gui": 20},
            )
            name = next(iter(summary["token_months"])) + ".json"
            self.assertEqual(
                json.loads((output / "tokens" / name).read_text())["runs"],
                month["runs"],
            )
            self.assertFalse((output / "repos/gui/tokens" / name).exists())
            page = (output / "repos/gui/tokens/index.html").read_text()
            self.assertIn('data-root="../../../tokens/"', page)
            unfinished = ledger.start("tests", "test-model", "pr:core:124:999:1")
            ledger.fail(unfinished)
            again = stats.collect_stats(root, reports, repositories=repositories)
            self.assertEqual(again["token_months"], summary["token_months"])

    def test_pr_pages_include_exact_matches_and_remove_obsolete_prs(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            count = stats_page.LIST_PAGE_SIZE + 1
            reviews = [
                {
                    "number": 123,
                    "job_id": index,
                    "report_name": f"123-run-{index}.html",
                }
                for index in range(count)
            ]
            other = {"number": 1234, "report_name": "1234-run.html"}
            summary = {"reviews": [*reviews, other]}
            stats_page.save_stats(
                output,
                summary,
                "https://example.com/repo",
                "https://example.com/reports",
                archive_base_url="https://reports.example.org/traces",
            )
            path = output / "reviews/pr-123.html"
            page = path.read_text()
            self.assertIn("<h1>Reviews for PR #123</h1>", page)
            self.assertEqual(
                page.count('<a href="https://example.com/reports/123-run-'), count
            )
            self.assertNotIn("1234-run.html", page)
            self.assertLess(
                page.index(f"123-run-{count - 1}.html"), page.index("123-run-0.html")
            )
            self.assertTrue((output / "reviews/pr-1234.html").is_file())

            summary["reviews"] = [other]
            stats_page.save_stats(
                output,
                summary,
                "https://example.com/repo",
                "https://example.com/reports",
                archive_base_url="https://reports.example.org/traces",
            )
            self.assertFalse(path.exists())
            self.assertTrue((output / "reviews/pr-1234.html").is_file())

    def test_timestamp_refresh_preserves_pages_and_removes_obsolete_agents(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            summary = {
                "generated_at": "2026-01-01T00:00:00Z",
                "stages": [{"stage": "tests", "configured_model": "model"}],
            }
            stats_page.save_stats(
                output,
                summary,
                "https://example.com/repo",
                "https://example.com/reports",
                archive_base_url="https://reports.example.org/traces",
            )
            pages = list(output.rglob("*.html"))
            before = {p: p.stat().st_mtime_ns for p in pages}
            summary["generated_at"] = "2026-01-01T00:01:00Z"
            stats_page.save_stats(
                output,
                summary,
                "https://example.com/repo",
                "https://example.com/reports",
                archive_base_url="https://reports.example.org/traces",
            )
            self.assertEqual(before, {p: p.stat().st_mtime_ns for p in pages})
            self.assertEqual(json.loads((output / "stats.json").read_text()), summary)
            self.assertEqual(
                json.loads((output / "freshness.json").read_text()),
                {"generated_at": summary["generated_at"]},
            )
            self.assertIn(
                'data-stats-freshness="freshness.json"',
                (output / "index.html").read_text(),
            )
            self.assertIn(
                'data-stats-freshness="../freshness.json"',
                (output / "reviews/index.html").read_text(),
            )
            page = output / "reviews/index.html"
            original_page = page.read_bytes()
            page.unlink()
            stats_page.save_stats(
                output,
                summary,
                "https://example.com/repo",
                "https://example.com/reports",
                archive_base_url="https://reports.example.org/traces",
            )
            self.assertEqual(page.read_bytes(), original_page)
            summary["stages"] = []
            stats_page.save_stats(
                output,
                summary,
                "https://example.com/repo",
                "https://example.com/reports",
                archive_base_url="https://reports.example.org/traces",
            )
            self.assertEqual(list((output / "agents").glob("agent-*.html")), [])

    def test_challenger_tracking_keeps_disagreements_and_unknowns_visible(self):
        title = "<script>candidate</script>"
        originals = [
            {"title": name, "path": "src/test.cpp", "line": index, "side": "head"}
            for index, name in enumerate(
                (title, "Pending verification", "Bad refutation"), 1
            )
        ]
        originals[1] = {"title": "Pending verification"}
        current = {
            "schema_version": 2,
            "candidate_sources": dict.fromkeys(
                ("tests:1", "tests:2", "tests:3"), "tests"
            ),
            "stages": {
                "tests": {"raw_output": json.dumps({"findings": originals})},
                "challenger": {
                    "model": "challenger-model",
                    "status": "completed",
                    "raw_output": json.dumps(
                        {
                            "challenges": [
                                {"candidate_id": "tests:3", "outcome": "refuted"}
                            ]
                        }
                    ),
                },
                "verifier": {
                    "decisions": [
                        {"candidate_ids": ["tests:1"], "disposition": "supported"}
                    ]
                },
            },
            "challenges": [
                {
                    "candidate_id": f"tests:{index}",
                    "outcome": outcome,
                    "reason": "Full explanation belongs only in the report.",
                    "source_evidence": [{"excerpt": "Full source stays in report."}],
                }
                for index, outcome in enumerate(("refuted", "refuted", "unresolved"), 1)
            ],
            "decisions": [{"candidate_ids": ["tests:1"], "disposition": "publish"}],
        }
        historical = {
            "schema_version": 2,
            "candidate_sources": {"challenger:1": "challenger"},
            "stages": {
                "challenger": {
                    "model": "challenger-model",
                    "status": "completed",
                    "raw_output": json.dumps(
                        {"findings": [{"title": "Earlier discovery"}]}
                    ),
                }
            },
            "decisions": [
                {"candidate_ids": ["challenger:1"], "disposition": "publish"}
            ],
            "finding_attribution": [
                {
                    "finding_id": "finding:1",
                    "raised_by": ["challenger"],
                    "candidate_ids": ["challenger:1"],
                    "title": "Earlier discovery",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports = root / "reports"
            store = jobs.JobStore(root / "jobs.sqlite3")
            for number, debug in ((42, current), (43, historical)):
                identity = {"name": "current"}
                head = "a" * 40
                store.enqueue(
                    number, "master", head, "opened", engine_identity=identity
                )
                job = store.claim()
                result = {
                    "schema_version": 1,
                    "head_sha": head,
                    "engine": identity,
                    "output": {
                        "schema_version": 2,
                        "data": debug,
                        "exports": {"findings": []},
                    },
                }
                store.save_result(job, result)
                store.complete(job)
                report.save_report(
                    reports,
                    number,
                    result,
                    f"{number}-{head}-{job['id']}-{job['generation']}",
                )
            summary = stats.collect_stats(root, reports)
            challenger = next(
                stage for stage in summary["stages"] if stage["stage"] == "challenger"
            )
            tracking = challenger["challenge_tracking"]
            self.assertEqual(challenger["saved_result_runs"], 2)
            self.assertEqual(challenger["accepted_findings"], 1)
            self.assertEqual(tracking["runs"], 1)
            self.assertEqual(tracking["outcomes"]["refuted"], 2)
            self.assertEqual(tracking["outcomes"]["unresolved"], 1)
            self.assertEqual(tracking["refuted_final_decisions"]["publish"], 1)
            self.assertEqual(tracking["refuted_final_decisions"]["unassessed"], 1)
            self.assertEqual(tracking["refuted_final_decisions"]["drop"], 0)
            self.assertEqual(len(tracking["candidates"]), 3)
            self.assertNotIn("source_evidence", tracking["candidates"][0])
            self.assertNotIn("reason", tracking["candidates"][0])
            self.assertIsNone(tracking["candidates"][1]["final_disposition"])
            self.assertIsNone(tracking["candidates"][1]["path"])
            self.assertIsNone(tracking["candidates"][1]["line"])
            self.assertIsNone(tracking["candidates"][1]["side"])
            public = root / "public"
            stats_page.save_stats(
                public,
                summary,
                "https://code.example.org/repo",
                "https://reports.example.org/report",
                archive_base_url="https://reports.example.org/traces",
            )
            detail = (
                public / "agents" / stats_page._stage_filename(challenger)
            ).read_text()
            agents = (public / "agents/index.html").read_text()
            self.assertIn('data-filter="refuted_publish"', detail)
            self.assertIn("Approved for publication", detail)
            self.assertIn("Unassessed", detail)
            self.assertIn("https://reports.example.org/traces/", detail)
            self.assertIn(".html#challenger", detail)
            self.assertNotIn(
                "/report/" + tracking["candidates"][0]["archive_name"] + "#challenger",
                detail,
            )
            self.assertIn("&lt;script&gt;candidate&lt;/script&gt;", detail)
            self.assertNotIn("<script>candidate", detail)
            self.assertIn("Earlier discovery", detail)
            self.assertIn(stats_page._stage_filename(challenger), agents)
            self.assertIn("Refuted, then approved", agents)

    def test_daily_trends_accumulate_without_treating_missing_counts_as_zero(self):
        summary = {
            "time_series": [
                {
                    "period": "2026-10-25",
                    "reviews": 2,
                    "verified_reviews": 1,
                    "findings": 3,
                    "addressed": 0,
                },
                {
                    "period": "2026-10-26",
                    "reviews": 0,
                    "verified_reviews": 0,
                    "findings": 0,
                    "addressed": 0,
                },
                {
                    "period": "2026-10-27",
                    "reviews": 4,
                    "verified_reviews": None,
                    "findings": 5,
                    "addressed": 1,
                },
                {
                    "period": "2026-10-28",
                    "reviews": 1,
                    "verified_reviews": 1,
                    "findings": 0,
                    "addressed": 0,
                },
            ]
        }
        records = stats_page._time_series(summary)
        totals = {
            field: [total for _, total in stats_page._cumulative_series(records, field)]
            for field in ("reviews", "findings", "verified_reviews")
        }
        self.assertEqual(totals["reviews"], [2, 2, 6, 7])
        self.assertEqual(totals["findings"], [3, 3, 8, 8])
        self.assertEqual(totals["verified_reviews"], [1])
        # 25 October is a Sunday, so it has a week of its own.
        self.assertEqual(
            stats_page._weekly_series(records, "reviews"),
            [["2026-10-19", 2], ["2026-10-26", 5]],
        )
        self.assertEqual(
            stats_page._weekly_series(records, "verified_reviews"),
            [["2026-10-19", 1], ["2026-10-26", None]],
        )
        self.assertEqual(
            stats_page._weekly_series(records, "addressed"), [["2026-10-26", 1]]
        )
        self.assertIn("[&quot;2026-10-27&quot;,6]", stats_page._charts_section(summary))

    def test_token_totals_are_short_with_an_accessible_disclosure(self):
        for value, text in (
            (999, "999"),
            (12_345, "12.3K"),
            (999_999, "1M"),
            (1_234_567_890, "1.23B"),
        ):
            self.assertEqual(stats_page._compact(value), text)
        record = {
            "tokens": {"input": 12_345, "cached": None},
            "unknown_token_counts": {"input": 1},
            "request_count": 2,
        }
        self.assertEqual(
            stats_page._token_cell(record, "input"),
            '<td class="numeric"><details class="exact"><summary title="12,345 (partial)">12.3K*</summary>12,345 (partial)</details></td>',
        )
        self.assertIn("N/A", stats_page._token_cell(record, "cached"))

    def test_failed_review_status_is_separate_from_completed_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = jobs.JobStore(root / "jobs.sqlite3")
            store.enqueue(
                42, "master", "a" * 40, "opened", engine_identity={"name": "current"}
            )
            job = store.claim()
            store.save_result(
                job,
                {
                    "schema_version": 1,
                    "run": {"status": "failed"},
                    "output": {
                        "schema_version": 2,
                        "exports": {"findings": [{"severity": "minor"}]},
                    },
                },
            )
            store.complete(job)
            summary = stats.collect_stats(root, root / "reports")
        self.assertEqual(summary["reviews"][0]["status"], "complete")
        self.assertEqual(summary["reviews"][0]["review_status"], "failed")
        self.assertEqual(summary["overview"]["review_status"], {"failed": 1})
        self.assertEqual(summary["overview"]["published_findings"], 1)
        html = stats_page._reviews_table(
            summary["reviews"],
            "https://example.org/repo",
            "https://example.org/reports",
        )
        self.assertIn("failed", html)
        self.assertEqual(summary["reviews"][0]["findings"]["severities"], {"minor": 1})
        from html import unescape

        counts = json.loads(unescape(re.search(r'data-severities="([^"]+)"', html)[1]))
        self.assertEqual(summary["reviews"][0]["report_severities"], {})
        self.assertEqual(sum(counts.values()), 0)

    def test_report_counts_exclude_history_without_publication_approval(self):
        head = "a" * 40
        retained = {
            "key": "prior:1",
            "title": "Retained concern",
            "severity": "minor",
            "status": "still_present",
            "checked_head": head,
            "reason": "The failure still occurs at this revision.",
            "source_evidence": [{"path": "src/test.cpp", "line": 12, "side": "head"}],
        }
        result = {
            "schema_version": 1,
            "engine": {"name": "current"},
            "head_sha": head,
            "base_sha": "b" * 40,
            "run": {"status": "completed"},
            "output": {
                "schema_version": 2,
                "exports": {
                    "findings": [],
                    "review_memory": [
                        retained,
                        {**retained, "key": "prior:2", "checked_head": "c" * 40},
                        {
                            **retained,
                            "key": "prior:3",
                            "current_candidate_ids": ["candidate"],
                        },
                    ],
                },
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = jobs.JobStore(root / "jobs.sqlite3")
            store.enqueue(
                42, "master", head, "opened", engine_identity={"name": "current"}
            )
            job = store.claim()
            store.save_result(job, result)
            store.complete(job)
            reports = root / "reports"
            name = report.save_report(reports, 42, result, "review")
            history.save_history(reports)
            catalog = json.loads((reports / "history.json").read_text())
            summary = stats.collect_stats(root, reports)
            human = (reports / "reports" / name).read_text()
        self.assertNotIn(
            "Retained concern", human.split("<h2>Earlier concerns</h2>")[0]
        )
        self.assertNotIn(retained["reason"], human)
        self.assertEqual(catalog[0]["findings"], 0)
        self.assertEqual(summary["reviews"][0]["report_severities"], {})
        self.assertEqual(summary["reviews"][0]["findings"]["published"], 0)
        self.assertEqual(summary["overview"]["published_findings"], 0)
        rendered = stats_page._reviews_table(summary["reviews"], None, None)
        from html import unescape

        counts = json.loads(
            unescape(re.search(r'data-severities="([^"]+)"', rendered)[1])
        )
        self.assertEqual(counts["minor"], 0)
        self.assertEqual(sum(counts.values()), 0)

    def test_table_alignment_follows_column_contents(self):
        rendered = stats_page._data_table(
            ["Configuration", "Records", "Report"],
            [
                stats_page._cells(["7c7f016bff1eac0a", "1,465", "N/A"]),
                stats_page._cells(["ac72d3eb77bc9359", "Unknown", "report"]),
            ],
        )
        self.assertEqual(
            re.findall(r"<th\b[^>]*>", rendered),
            [
                '<th scope="col">',
                '<th scope="col" class="numeric">',
                '<th scope="col">',
            ],
        )
        self.assertEqual(
            re.findall(r"<td\b[^>]*>", rendered),
            ["<td>", '<td class="numeric">', "<td>"] * 2,
        )

    def test_latest_run_includes_missing_reports_per_pr(self):
        reviews = [
            {"number": 42, "job_id": 1, "report_name": "older.html"},
            {"number": 42, "job_id": 3},
            {"number": 43, "job_id": 4, "report_name": "other-pr.html"},
            {"number": 42, "job_id": 2, "report_name": "newer.html"},
        ]
        rendered = stats_page._reviews_table(
            reviews, "https://example.org/repo", "https://example.org/reports"
        )
        rows = re.findall(r"<tr\b[^>]*>.*?</tr>", rendered, flags=re.DOTALL)
        self.assertEqual(rendered.count('data-latest="1"'), 2)
        history = stats_page._reviews_html(
            {"reviews": reviews}, None, "https://example.org/reports", number=42
        )
        self.assertIn("data-back-reviews", history)
        self.assertIn('href="/traces/42/"', history)
        self.assertNotIn('class="subline"', rendered)
        self.assertIn(">Runs</th>", rendered)
        self.assertIn(
            'href="pr-42.html" aria-label="3 runs for PR #42">3</a></td></tr>', rendered
        )
        self.assertNotIn(
            ">Runs</th>", stats_page._reviews_table(reviews, None, None, per_pr=True)
        )
        for row in rows:
            if "Report unavailable" in row or "other-pr.html" in row:
                self.assertIn('data-latest="1"', row)
            if "older.html" in row or "newer.html" in row:
                self.assertIn('data-latest="0"', row)

    def test_agent_role_filter_includes_related_passes(self):
        html = stats_page._leaderboard_section(
            {
                "stages": [
                    {"stage": stage, "configured_model": "test"}
                    for stage in ("adversarial", "adversarial_2", "adversarial_claude")
                ]
            }
        )
        self.assertIn("data-role-filter", html)
        self.assertIn("data-stage-filter", html)
        self.assertEqual(html.count('data-role="adversarial"'), 3)

    def test_adversarial_comparison_groups_historical_and_multipass_by_provider(self):
        paired = stats._new_adversarial_comparison()
        for secondary in ("adversarial_gemini", "adversarial_claude"):
            debug = {
                "stages": {
                    name: {"status": "completed"} for name in ("adversarial", secondary)
                },
                "finding_attribution": [
                    {"finding_id": secondary, "raised_by": [secondary]}
                ],
            }
            stats._add_adversarial_comparison(paired, debug)
        # Current numbered passes resolve provider from model/backend.
        multipass = {
            "stages": {
                "adversarial": {"status": "completed", "model": "gpt-6.2-sol"},
                "adversarial_2": {
                    "status": "completed",
                    "model": "gemini-4-neon-high",
                    "backend": "agy",
                },
                "adversarial_3": {"status": "completed", "model": "claude-opus-5-6"},
            },
            "finding_attribution": [
                {"finding_id": "f1", "raised_by": ["adversarial"]},
                {"finding_id": "f2", "raised_by": ["adversarial_2", "adversarial_3"]},
            ],
        }
        stats._add_adversarial_comparison(paired, multipass)
        self.assertEqual(paired["completed_reviews"], 3)
        self.assertEqual(paired["sole_accepted"]["openai"], 1)
        self.assertEqual(paired["sole_accepted"]["gemini"], 1)
        self.assertEqual(paired["sole_accepted"]["claude"], 1)
        self.assertEqual(paired["shared_accepted"]["gemini"], 1)
        self.assertEqual(paired["shared_accepted"]["claude"], 1)

    def test_leaderboard_shows_raised_accept_percent_and_aligned_finding_count(self):
        summary = {
            "stages": [
                {
                    "stage": "design",
                    "configured_model": "gpt-6.2-sol",
                    "executed_runs": 100,
                    "status_counts": {"completed": 98, "failed": 2},
                    "candidate_counts": {"publish": 20, "drop": 25, "unresolved": 5},
                    "accepted_findings": 18,
                    "sole_source_findings": 7,
                    "shared_findings": 11,
                    "ledger": {"request_count": 100},
                }
            ],
            "stage_model_leaderboard": [
                {
                    "stage": "design",
                    "configured_model": "gpt-6.2-sol",
                    "accepted_findings": 18,
                    "sole_source_findings": 7,
                    "shared_findings": 11,
                    "executed_runs": 100,
                }
            ],
        }
        board = stats_page._leaderboard_section(summary)
        self.assertIn(">Runs<", board)
        self.assertIn(">Raised<", board)
        self.assertIn(">Accept %<", board)
        self.assertIn("40.0%", board)
        self.assertIn('<span class="finding-count">18</span>', board)
        agents = stats_page._agents_html(summary, None, None)
        self.assertIn(stats_page._wrap_tables(board), agents)
        self.assertNotIn("Agent leaderboard", stats_page._html(summary, None, None))

    def test_reviews_table_columns_clickable_rows_and_svg_outcome_badges(self):
        reviews = [
            {
                "repository_id": "core",
                "repository": "bitcoin/bitcoin",
                "repository_url": "https://git.fish.foo/bitcoin/bitcoin",
                "number": 37113,
                "pr_title": "Normal completed review",
                "head": "1e7899a734ddfaccc89a529d8f327e6cdf14ce20",
                "report_name": "pr-37113.html",
                "review_status": "completed",
                "report_severities": {
                    "critical": 0,
                    "major": 1,
                    "minor": 2,
                    "suggestion": 3,
                    "unknown": 4,
                },
            },
            {
                "repository_id": "core",
                "repository": "bitcoin/bitcoin",
                "repository_url": "https://git.fish.foo/bitcoin/bitcoin",
                "number": 37114,
                "pr_title": "Cyber refused review",
                "head": "d01b110204d8faccc89a529d8f327e6cdf14ce21",
                "report_name": "pr-37114.html",
                "review_status": "completed",
                "cyber_refusals": [{"stage": "adversarial", "model": "gpt-6.2-sol"}],
                "report_severities": {"critical": 0, "major": 0, "minor": 0, "suggestion": 0},
            },
            {
                "repository_id": "core",
                "repository": "bitcoin/bitcoin",
                "repository_url": "https://git.fish.foo/bitcoin/bitcoin",
                "number": 37115,
                "pr_title": "Failed review",
                "head": "95cd61bdd376faccc89a529d8f327e6cdf14ce22",
                "report_name": "pr-37115.html",
                "review_status": "failed",
                "report_severities": None,
            },
        ]
        html = stats_page._reviews_table(
            reviews,
            "https://git.fish.foo/bitcoin/bitcoin",
            "https://review.fish.foo/report",
        )
        # Expected column order without Report, Outcome, or Unclassified
        thead = html.split("<thead>", 1)[1].split("</thead>", 1)[0]
        headers = [
            "PR",
            "Title",
            "Critical",
            "Major",
            "Minor",
            "Suggestions",
            "Commit",
        ]
        positions = [thead.index(f">{h}<") for h in headers]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn(">Repository<", thead)
        self.assertIn('data-status="completed" data-warning="cyber"', html)
        self.assertIn("data-runs", html)
        self.assertNotIn(">Unclassified<", thead)
        self.assertNotIn(">Report<", thead)
        self.assertNotIn(">Outcome<", thead)
        # Whole-row clickable report link, no external commit link
        self.assertIn(
            'class="clickable-row" data-href="https://review.fish.foo/report/pr-37113.html"',
            html,
        )
        self.assertIn('href="https://review.fish.foo/report/pr-37113.html"', html)
        self.assertNotIn("/commit/1e7899a734dd", html)
        self.assertIn('data-search-text="1e7899a734ddfaccc89a529d8f327e6cdf14ce20"', html)
        # Inline SVG badges only on non-completed rows
        self.assertEqual(html.count('class="outcome-badge '), 2)
        self.assertEqual(html.count("<svg "), 2)
        self.assertIn('class="outcome-badge caution"', html)
        self.assertIn('class="outcome-badge failed"', html)
        self.assertIn('data-filter="completed"', html)
        self.assertIn('data-filter="cyber"', html)
        self.assertIn('data-filter="failed"', html)

    def test_cache_rates_require_paired_input_and_cache_counts(self):
        for model, fresh, cached, expected in (
            ("gemini-4-neon-high", 5, 100, (105, 100)),
            ("gpt-6.1-sol", 5, 100, (None, None)),
            ("gpt-6.1-sol", None, 100, (None, None)),
            ("gpt-6.1-sol", 100, None, (None, None)),
            ("gpt-6.1-sol", 100, 0, (100, 0)),
        ):
            with self.subTest(model=model, fresh=fresh, cached=cached):
                record = stats._ledger_record(
                    "openai",
                    {
                        "usage_json": json.dumps(
                            {"input_tokens": fresh, "cached_tokens": cached}
                        ),
                        "model": model,
                        "review_id": "pr:42:1:1",
                        "stage": "independent",
                        "status": "completed",
                        "http_status": 200,
                        "month": "2026-10",
                        "requested_at": 1790812800,
                        "completed_at": 1790812810,
                    },
                )
                self.assertEqual((record["cache_input"], record["cached"]), expected)

    def test_usage_keeps_missing_fields_and_model_providers_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            Ledger(root / "usage.sqlite3")
            with sqlite3.connect(root / "usage.sqlite3") as db:
                for token, model, usage in (
                    (
                        "claude",
                        "claude-opus-5-5",
                        {"input_tokens": 100, "output_tokens": 20},
                    ),
                    (
                        "gemini",
                        "gemini-4-neon-high",
                        {
                            "input_tokens": 150,
                            "output_tokens": 25,
                            "cached_tokens": 50,
                        },
                    ),
                    (
                        "openai",
                        "gpt-6.1-sol",
                        {
                            "input_tokens": 200,
                            "output_tokens": 30,
                            "cached_tokens": 100,
                            "cache_write_tokens": 0,
                            "reasoning_tokens": 10,
                            "web_search_calls": 0,
                        },
                    ),
                    ("unknown", "gpt-6.1-sol", None),
                    ("timeout", "gpt-6.1-sol", None),
                ):
                    db.execute(
                        "INSERT INTO requests (token, review_id, stage, model, month, "
                        "status, usage_json, requested_at) "
                        "VALUES (?, 'pr:42:1:1', 'independent', ?, '2026-10', 'completed', ?, 1790812800)",
                        (token, model, json.dumps(usage)),
                    )
                db.execute(
                    "INSERT INTO requests (token, review_id, stage, model, month, "
                    "status, usage_json, requested_at) "
                    "SELECT 'duplicate', review_id, stage, model, month, 'duplicate', "
                    "usage_json, requested_at FROM requests WHERE token = 'openai'"
                )
                db.execute(
                    "UPDATE requests SET status = 'failed', http_status = 429 "
                    "WHERE token = 'unknown'"
                )
                db.execute(
                    "UPDATE requests SET status = 'uncertain' WHERE token = 'timeout'"
                )
            summary = stats.collect_stats(root, root / "reports")
            totals = summary["usage"]["lifetime"]
            self.assertEqual(totals["request_count"], 6)
            self.assertEqual(
                totals["status_counts"],
                {"completed": 3, "duplicate": 1, "failed": 1, "uncertain": 1},
            )
            self.assertEqual(totals["rate_limit_count"], 1)
            self.assertEqual(totals["http_status_counts"], {"429": 1})
            self.assertEqual(totals["tokens"]["reasoning"], 10)
            self.assertEqual(totals["tokens"]["output"], 75)
            self.assertEqual(stats_page._failed_requests(totals), 2)
            self.assertIsNone(totals["providers"]["claude"]["tokens"]["cached"])
            self.assertEqual(totals["tokens"]["input"], 500)
            self.assertEqual(totals["unknown_token_counts"]["cached"], 3)
            self.assertEqual(totals["providers"]["claude"]["request_count"], 1)
            self.assertEqual(totals["providers"]["gemini"]["request_count"], 1)
            self.assertEqual(totals["providers"]["openai"]["request_count"], 4)
            self.assertFalse(summary["inventory"]["missing_sources"]["review_ledger"])
            self.assertEqual(stats_page._fmt_tokens(totals, "input"), "500 (partial)")
            self.assertEqual(stats_page._cache_rate(totals), "37.5%")
            self.assertEqual(
                stats_page._cache_rate(totals["providers"]["gemini"]), "25.0%"
            )
            self.assertEqual(
                stats_page._fmt_tokens(totals["providers"]["claude"], "cached"), "N/A"
            )
            public = root / "public"
            stats_page.save_stats(
                public,
                summary,
                "https://code.example.org/org/repo",
                "https://reports.example.org",
                archive_base_url="https://reports.example.org/traces",
            )
            html = "".join(path.read_text() for path in public.rglob("*.html"))
            self.assertNotRegex(html, r"\$\d")
            self.assertIn(">429s</th>", html)
            self.assertEqual(
                stats.collect_stats(root / "empty", root / "reports")["usage"][
                    "lifetime"
                ]["tokens"]["input"],
                None,
            )

    def test_subscription_quota_does_not_present_unavailable_accounts_as_unused(self):
        summary = {
            "subscriptions": {
                "status": "partial",
                "checked_at": "2026-10-27T10:05:00Z",
                "accounts": [
                    {
                        "provider": "codex",
                        "status": "ok",
                        "plan": "Pro <script>",
                        "observed_at": "2026-10-27T09:00:00Z",
                        "windows": [
                            {
                                "name": "Weekly",
                                "used_percent": 25,
                                "resets_at": "2026-11-01T10:00:00Z",
                            }
                        ],
                    },
                    {
                        "provider": "claude",
                        "status": "unavailable",
                        "plan": None,
                        "windows": [
                            {"name": "Weekly", "used_percent": 0, "resets_at": None}
                        ],
                    },
                ],
            },
        }
        html = stats_page._usage_html(summary)
        self.assertIn("0 current · 1 stale · 1 unknown", html)
        self.assertIn("75.0%", html)
        self.assertIn("Observed 2026-10-27 09:00 UTC · stale", html)
        self.assertNotIn("100.0%", html)
        self.assertIn("2026-10-27 10:05 UTC", html)
        self.assertIn("2026-11-01 10:00 UTC", html)
        self.assertIn("Pro &lt;script&gt;", html)
        self.assertNotIn("Pro <script>", html)
        self.assertIn("Unknown plan", html)
        self.assertIn("Remaining capacity is unknown", html)
        self.assertEqual(html.count('aria-label="Remaining quota"'), 1)

    def test_quota_timeline_positions_windows_and_omits_unknown_or_expired_data(self):
        windows = [
            {
                "name": "Fable <5>",
                "used_percent": 25,
                "window_seconds": 604800,
                "resets_at": "2026-11-01T00:00:00Z",
            },
            {
                "name": "5-hour",
                "used_percent": 60,
                "window_seconds": 18000,
                "resets_at": "2026-10-31T14:00:00Z",
            },
            {
                "name": "Missing duration",
                "used_percent": 0,
                "resets_at": "2026-11-01T00:00:00Z",
            },
            {
                "name": "Expired",
                "used_percent": 0,
                "window_seconds": 604800,
                "resets_at": "2026-10-30T00:00:00Z",
            },
        ]
        subscriptions = {
            "checked_at": "2026-10-31T12:00:00Z",
            "accounts": [{"provider": "claude", "status": "ok", "windows": windows}],
        }
        rendered = stats_page._quota_timeline(subscriptions)
        self.assertIn("<details open><summary>Weekly</summary>", rendered)
        self.assertIn("<details><summary>5-hour</summary>", rendered)
        self.assertIn("Fable &lt;5&gt;", rendered)
        self.assertNotIn("Fable <5>", rendered)
        self.assertIn("left:7.1429%;width:50.0000%", rendered)
        self.assertIn("left:20.0000%;width:50.0000%", rendered)
        self.assertIn("width:75.0000%", rendered)
        self.assertIn("width:40.0000%", rendered)
        self.assertIn("2026-10-25T00:00:00+00:00", rendered)
        self.assertIn("Nov 01 00:00 UTC", rendered)
        self.assertNotIn("Missing duration", rendered)
        self.assertNotIn("Expired", rendered)
        subscriptions["accounts"][0]["status"] = "unavailable"
        self.assertEqual(stats_page._quota_timeline(subscriptions), "")
        subscriptions["checked_at"] = "invalid"
        self.assertEqual(stats_page._quota_timeline(subscriptions), "")

    def test_dashboard_renders_collected_stats_and_escapes_untrusted_findings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            state.mkdir()
            reports = root / "reports"
            store = jobs.JobStore(state / "jobs.sqlite3")
            # One capped run, one uncapped run with the same allowance, a high
            # run with another allowance, and an older uninstrumented run.
            for index, (profile, cap, used, hit) in enumerate(
                [
                    ("default", 10, 10, True),
                    ("default", 10, 4, False),
                    ("high", 20, 10, False),
                    ("default", None, None, None),
                ]
            ):
                engine = {
                    "name": "current",
                    "code_sha256": "a" * 64,
                    "config_sha256": "b" * 64,
                    "config": {"profile": {"name": profile}},
                }
                head = "a" * 40
                store.enqueue(
                    42 + index, "master", head, "opened", engine_identity=engine
                )
                job = store.claim()
                stage = {"model": "test-model", "status": "completed"}
                if cap is not None:
                    stage.update(
                        {
                            "limits": {
                                "tool_calls": {"limit": cap, "used": used, "hit": hit},
                                "web_search_calls_per_response": {
                                    "limit": 5,
                                    "used": 5,
                                    "hit": None,
                                },
                            },
                        }
                    )
                result = {
                    "schema_version": 1,
                    "head_sha": head,
                    "engine": engine,
                    "output": {
                        "schema_version": 2,
                        "exports": {"findings": []},
                        "data": {"schema_version": 2, "stages": {"independent": stage}},
                    },
                }
                store.save_result(job, result)
                store.complete(job)
                report.save_report(
                    reports,
                    42 + index,
                    result,
                    f"{42 + index}-{head}-{job['id']}-{job['generation']}",
                )
            summary = stats.collect_stats(state, reports)
            limits = summary["limits"]
            self.assertEqual(limits["uninstrumented_stage_runs"], 1)
            tools = [
                group for group in limits["groups"] if group["name"] == "tool_calls"
            ]
            self.assertEqual(
                [(g["profile"], g["cap"], g["runs"], g["hit_runs"]) for g in tools],
                [("default", 10, 2, 1), ("high", 20, 1, 0)],
            )
            web = [
                group
                for group in limits["groups"]
                if group["name"] == "web_search_calls_per_response"
            ]
            self.assertTrue(all(g["hit_known_runs"] == 0 for g in web))
            public_report = json.loads(next(reports.glob("42-*.json")).read_text())
            self.assertTrue(
                public_report["stages"]["independent"]["limits"]["tool_calls"]["hit"]
            )
            summary["stages"] = [
                {
                    "stage": "independent",
                    "configured_model": "test-model",
                    "findings": [
                        {
                            "number": 42,
                            "candidate_id": "independent:1",
                            "title": "<script>alert('finding')</script>",
                            "disposition": "unresolved",
                            "accepted": False,
                            "report_name": "javascript:alert(1)",
                        }
                    ],
                }
            ]
            public = root / "public"
            stats_page.save_stats(
                public,
                summary,
                "https://code.example.org/org/repo",
                "https://reports.example.org/reviews",
                archive_base_url="https://reports.example.org/traces",
            )
            self.assertTrue((public / "index.html").is_file())
            json.loads((public / "stats.json").read_text())
            html = "".join(path.read_text() for path in public.rglob("*.html"))
            self.assertIn("&lt;script&gt;alert", html)
            self.assertNotIn("<script>alert", html)
            self.assertNotIn('href="javascript:', html)
            limits_html = (public / "limits/index.html").read_text()
            self.assertIn("42-" + "a" * 40, limits_html)
            self.assertIn("Unknown", limits_html)
            self.assertIn("50.0% (1/2)", limits_html)
            self.assertIn("data-model-filter", limits_html)
            self.assertIn("#stage-independent", limits_html)
            self.assertEqual(tools[0]["examples"][0]["number"], 42)


if __name__ == "__main__":
    unittest.main()
