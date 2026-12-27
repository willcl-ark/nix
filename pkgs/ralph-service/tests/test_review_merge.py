"""Integration checks for local PR merges and pinned retries."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from ralph.repository import git, release_review_refs

from ralph_service import repository


class ReviewMergeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.checkout = root / "checkout"
        self.origin = root / "origin"
        self.config = SimpleNamespace(origin=str(self.origin))
        git(root, "init", "-q", "-b", "master", str(self.origin))
        git(self.origin, "config", "user.name", "Test")
        git(self.origin, "config", "user.email", "test@example.com")
        self.ancestor = self.commit("code", "original")
        git(self.origin, "switch", "-qc", "feature")
        self.head = self.commit("code", "authored")
        git(self.origin, "update-ref", "refs/pull/1/head", self.head)
        git(self.origin, "switch", "-q", "master")
        self.base = self.commit("other", "target")

    def commit(self, path, text):
        (self.origin / path).write_text(text + "\n")
        git(self.origin, "add", path)
        git(self.origin, "commit", "-qm", text)
        return git(self.origin, "rev-parse", "HEAD").strip()

    def collect(self, base_ref="master", **kwargs):
        return repository.collect_review(
            self.checkout,
            1,
            base_ref,
            self.head,
            "Title",
            "Body",
            self.config,
            **kwargs,
        )

    def test_merge_retains_target_and_reviews_author_changes(self):
        base, head, merge, review, skip = self.collect()
        self.assertIsNone(skip)
        self.assertEqual((base, head), (self.base, self.head))
        self.assertEqual(
            git(self.checkout, "show", "-s", "--format=%P", merge).strip(),
            f"{base} {head}",
        )
        self.assertEqual(git(self.checkout, "show", f"{merge}:other"), "target\n")
        self.assertEqual(git(self.checkout, "show", f"{merge}:code"), "authored\n")
        commits, patch = review.split("Commits:")[1].split("Patch:")
        self.assertIn(head, commits)
        self.assertNotIn(merge, commits)
        self.assertNotIn(base, commits)
        self.assertIn("+authored", patch)
        self.assertNotIn("other", patch)
        self.assertEqual(self.collect()[2], merge)
        release_review_refs(self.checkout, "refs/ralph")
        git(self.checkout, "gc", "--prune=now")
        self.assertEqual(
            git(self.checkout, "rev-parse", f"refs/ralph/merges/{merge}").strip(), merge
        )

    def test_retry_reuses_retained_merge_but_new_review_tracks_target(self):
        base, head, merge, review, skip = self.collect()
        release_review_refs(self.checkout, "refs/ralph")
        target = self.commit("other", "new target")
        self.assertEqual(
            self.collect(pinned_merge=(base, merge)), (base, head, merge, review, skip)
        )
        fresh = self.collect()
        self.assertEqual(fresh[0], target)
        self.assertNotEqual(fresh[2], merge)
        with self.assertRaises(ValueError):
            self.collect(pinned_merge=(target, merge))
        git(self.origin, "update-ref", "refs/pull/1/head", target)
        self.assertEqual(
            self.collect(pinned_merge=(base, merge))[1:4], (target, None, None)
        )

    def test_conflict_skips_review_and_historical_base_can_still_merge(self):
        self.commit("code", "conflicting")
        _, _, merge, review, skip = self.collect()
        self.assertIsNone(merge)
        self.assertIsNone(review)
        self.assertIn("conflict", skip)
        base, head, merge, _, skip = self.collect(f"sha:{self.ancestor}")
        self.assertIsNone(skip)
        self.assertEqual(base, self.ancestor)
        self.assertNotEqual(merge, head)
