import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from ralph_service import backfill, report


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

    def refresh(self, apply=False):
        return backfill.backfill(
            self.state, self.public, refresh_existing=True, apply=apply
        )

    def test_only_the_completed_review_before_the_audit_is_bound(self):
        old = self.add_review(1, "failed")
        page = self.add_review(2)
        self.add_review(3, skipped=True)
        self.add_review(4, completed=11)
        dest = self.legacy.with_name(page.stem + ".md")
        archive = self.public / page.name
        archive.write_text("Unchanged archive")
        dry = self.refresh()
        self.assertEqual(dry["formal_migrations"], 1)
        self.assertFalse(dest.exists())
        self.assertIn("Old layout", page.read_text())
        applied = self.refresh(True)
        self.assertEqual(applied["written"], 1)
        self.assertEqual(dest.read_bytes(), self.legacy.read_bytes())
        self.assertIn("A formal finding.", page.read_text())
        self.assertIn("Old layout", old.read_text())
        self.assertEqual(archive.read_text(), "Unchanged archive")
        dest.write_text("### Formal verification (TLA+): Clean\n\nNewer audit.")
        self.assertEqual(self.refresh(True)["formal_migrations"], 0)
        self.assertIn("Newer audit.", page.read_text())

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
            self.assertFalse(self.legacy.with_name(page.stem + ".md").exists())
