import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from ralph_service import backfill, report, theme


class FormalBackfillTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.public = self.state / "public"
        self.head = "a" * 40
        self.prefix = f"42-{self.head}"
        (self.state / "formal").mkdir()
        with closing(sqlite3.connect(self.state / "formal/queue.sqlite3")) as db, db:
            db.execute(
                "CREATE TABLE formal_jobs(repo_id,number,head_sha,created_at,source_report_id)"
            )
            db.execute(
                "INSERT INTO formal_jobs VALUES ('core',42,?,10,NULL)", (self.head,)
            )
        with closing(sqlite3.connect(self.state / "jobs.sqlite3")) as db, db:
            db.execute(
                "CREATE TABLE jobs(repo_id,number,head,id,generation,status,review_result,completed_at)"
            )
        self.legacy = self.public / "formal/sections/core" / f"{self.prefix}.md"
        self.legacy.parent.mkdir(parents=True)
        self.legacy.write_text(
            "### Formal verification (TLA+): Bugs found\n\nA formal finding.\n"
        )

    def add_review(self, job, status="completed", completed=5, skipped=False):
        name = f"{self.prefix}-{job}-{job}"
        result = {
            "head_sha": self.head,
            "base_sha": "b" * 40,
            "run": {"status": status, "skipped": skipped},
            "engine": {"name": "current"},
            "output": {"exports": {"findings": []}},
        }
        with closing(sqlite3.connect(self.state / "jobs.sqlite3")) as db, db:
            db.execute(
                "INSERT INTO jobs VALUES ('core',42,?,?,?,'complete',?,?)",
                (self.head, job, job, json.dumps(result), completed),
            )
        report.save_report(self.public, 42, result, name)
        page = self.public / "reports" / f"{name}.html"
        page.write_text('<section id="formal-verification">Old layout</section>')
        return page

    def refresh(self, apply=False, **options):
        return backfill.backfill(
            self.state, self.public, refresh_existing=True, apply=apply, **options
        )

    def test_only_the_completed_review_before_the_audit_is_bound(self):
        old = self.add_review(1, "failed")
        page = self.add_review(2)
        self.add_review(3, skipped=True)
        self.add_review(4, completed=11)
        dest = self.legacy.with_name(page.stem + ".json")
        archive = self.public / page.name
        archive.write_text("Unchanged archive")
        dry = self.refresh()
        self.assertEqual(dry["formal_migrations"], 1)
        self.assertFalse(dest.exists())
        self.assertIn("Old layout", page.read_text())
        applied = self.refresh(True)
        self.assertEqual(applied["written"], 1)
        section = json.loads(dest.read_text())
        self.assertEqual(section["source_report_id"], page.stem)
        self.assertEqual(section["markdown"], self.legacy.read_text())
        self.assertEqual(section["status"], "Bugs found")
        self.assertIsNone(section["verification"])
        self.assertIn("A formal finding.", page.read_text())
        self.assertIn("Old layout", old.read_text())
        self.assertEqual(archive.read_text(), "Unchanged archive")
        section["markdown"] = section["markdown"].replace(
            "A formal finding.", "Newer audit."
        )
        dest.write_text(json.dumps(section))
        self.assertEqual(self.refresh(True)["formal_migrations"], 0)
        self.assertIn("Newer audit.", page.read_text())

    def test_refresh_existing_archives_and_migrate_per_report_markdown(self):
        page = self.add_review(1)
        other = self.add_review(2)
        other.unlink()
        archive = self.public / page.name
        archive.write_text("Old archive")
        slug = f"42-{self.head[:12]}-7"
        bundle = self.public / "formal" / slug
        bundle.mkdir()
        detail = bundle / "report.html"
        original = f"<body>{theme.BUTTON}<h1>Saved evidence</h1></body>"
        detail.write_text(original)
        url = f"https://example.org/formal/{slug}/report.html"
        old = self.legacy.with_name(page.stem + ".md")
        old.write_text(
            self.legacy.read_text() + f"\n[Formal verification report](<{url}>)\n"
        )
        finding = {
            "candidate_id": "a",
            "provenance": "MODEL-FOUND",
            "path": "src/a.cpp",
            "line": 7,
            "head_line": 6,
        }
        trace = {
            "number": 42,
            "repo_id": "core",
            "head_sha": self.head,
            "job_id": 7,
            "surviving_findings": [dict(finding, reason="Detailed evidence")],
        }
        trace_path = bundle / "trace.json"
        trace_path.write_text(json.dumps(dict(trace, source_report_id=other.stem)))
        skipped = self.refresh(True, refresh_archives=True)
        self.assertEqual(skipped["skipped"], 1)
        self.assertIn("Old layout", page.read_text())
        self.assertFalse(old.with_suffix(".json").exists())
        trace_path.write_text(json.dumps(trace))
        dry = self.refresh(refresh_archives=True)
        self.assertEqual(dry["archives"], 1)
        self.assertEqual(archive.read_text(), "Old archive")
        self.assertEqual(detail.read_text(), original)
        stylesheet = self.public / "report.css"
        stylesheet.write_text("old CSS")
        review_theme = page.parent / "theme.css"
        review_theme.write_text("old theme")
        self.assertEqual(self.refresh(True, refresh_archives=True)["written"], 1)
        self.assertEqual(stylesheet.read_text(), report._report_style())
        self.assertEqual(review_theme.read_text(), theme.STYLE)
        section = json.loads(old.with_suffix(".json").read_text())
        self.assertEqual(section["findings"], [finding])
        self.assertEqual(section["report_url"], url)
        self.assertIn(f"/report/{page.name}", archive.read_text())
        self.assertFalse(other.exists())
        self.assertIn(f'href="/report/{page.name}"', detail.read_text())
        self.assertIn("Saved evidence", detail.read_text())
        archive.unlink()
        self.assertEqual(self.refresh(True, refresh_archives=True)["archives"], 0)
        self.assertFalse(archive.exists())

    def test_migrate_clean_without_inferring_checks_or_trusting_unsafe_url(self):
        page = self.add_review(1)
        self.legacy.write_text(
            "### Formal verification (TLA+): Clean\n\n"
            "[Formal verification report](<javascript:evil>)"
        )
        self.assertEqual(self.refresh(True)["formal_migrations"], 1)
        section = json.loads(self.legacy.with_name(page.stem + ".json").read_text())
        self.assertEqual(section["status"], "No surviving findings")
        self.assertIsNone(section["verification"])
        self.assertIsNone(section["report_url"])

    def test_archive_refresh_requires_existing_mode(self):
        with self.assertRaises(ValueError):
            backfill.backfill(self.state, self.public, refresh_archives=True)

    def test_refresh_preserves_pages_with_unsupported_finding_fields(self):
        page = self.add_review(1)
        page.write_text("Original published text")
        path = self.public / page.with_suffix(".json").name
        snapshot = json.loads(path.read_text())
        for finding in (
            {"severity": "major", "title": "No summary"},
            {"severity": "retired", "title": "Old label", "summary": "Details"},
        ):
            with self.subTest(finding=finding):
                snapshot["findings"] = [finding]
                path.write_text(json.dumps(snapshot))
                summary = self.refresh(True)
                self.assertEqual(summary["unsupported"], 1)
                self.assertEqual(summary["unrecoverable"], 0)
                self.assertEqual(page.read_text(), "Original published text")

    def test_multiple_candidates_preserve_original_pages_on_every_refresh(self):
        pages = [self.add_review(1), self.add_review(2)]
        summary = self.refresh(True)
        self.assertEqual(summary["formal_migrations"], 0)
        self.assertEqual(summary["skipped"], 2)
        backfill.backfill(self.state, self.public, refresh=True, apply=True)
        for page in pages:
            self.assertIn("Old layout", page.read_text())
            self.assertFalse(self.legacy.with_name(page.stem + ".json").exists())
