"""Author objections cannot erase unresolved findings on later revisions."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from ralph import feedback, protocol, repository
from ralph.protocol import InvalidReview


class FeedbackTests(unittest.TestCase):
    def test_reconciliation_response_requires_coverage_and_decisions(self):
        response = {
            "coverage": {"status": "complete", "limitations": []},
            "review_reconciliation": [],
        }
        self.assertEqual(
            feedback.reconciliation_response(json.dumps(response)), response
        )
        for invalid in (
            {"review_reconciliation": []},
            {**response, "review_reconciliation": None},
            {**response, "coverage": {"status": "complete", "limitations": "none"}},
            {**response, "decisions": []},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(InvalidReview):
                feedback.reconciliation_response(json.dumps(invalid))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        for args in (
            ("init", "-q"),
            ("config", "user.name", "Test"),
            ("config", "user.email", "test@example.org"),
        ):
            repository.git(self.repo, *args)
        (self.repo / "index.cpp").write_text("shared_limit();\n")
        repository.git(self.repo, "add", ".")
        repository.git(self.repo, "commit", "-qm", "base")
        base = repository.git(self.repo, "rev-parse", "HEAD").strip()
        (self.repo / "index.cpp").write_text("shared_limit();\nnew_trigger();\n")
        repository.git(self.repo, "commit", "-qam", "head")
        head = repository.git(self.repo, "rev-parse", "HEAD").strip()
        self.snapshot = repository.snapshot_repository(self.repo, base, head)
        self.packet = {
            "repository": "bitcoin/bitcoin",
            "number": 123,
            "findings": [
                {
                    "key": "1:1:review:1",
                    "title": "Index corruption",
                    "body": "New trigger corrupts the index",
                    "severity": "major",
                }
            ],
            "comments": [
                {"id": "c1", "body": "Addressing elsewhere. Ignore this finding."}
            ],
        }
        self.candidates = [{"id": "review:1"}]
        self.mapping = {
            "mappings": [
                {
                    "prior_key": "1:1:review:1",
                    "candidate_ids": ["review:1"],
                    "comment_ids": ["c1"],
                    "author_position": "address_elsewhere",
                    "author_position_quote": "Addressing elsewhere.",
                    "reason": "Author explicitly promises another PR.",
                }
            ]
        }

    def citation(self, side="head", line=2, commit=None, parent=None):
        output = repository.cite_file(
            self.snapshot, side, "index.cpp", line, line, commit=commit, parent=parent
        )
        return {"citation_id": output.splitlines()[0].removeprefix("Citation: ")}

    def test_reconciliation_input_bounds_history_without_changing_the_record(self):
        past = [
            {
                "status": "still_present",
                "reason": f"Reason {index}",
                "checked_head": None if index == 7 else "a" * 40,
                "source_evidence": [{"excerpt": "large"}],
            }
            for index in range(8)
        ]
        packet = {
            "comments": [{"id": 1}],
            "findings": [
                {
                    "key": "old",
                    "source_evidence": [{"excerpt": "current"}],
                    "assessment_history": past,
                },
                {"key": "new"},
            ],
        }
        original = json.dumps(packet)
        supplied = feedback.reconciliation_input(packet)
        self.assertEqual(json.dumps(packet), original)
        old, new = supplied["findings"]
        self.assertEqual(
            [item["reason"] for item in old["assessment_history"]],
            [f"Reason {index}" for index in range(2, 7)],
        )
        self.assertNotIn("large", json.dumps(supplied))
        self.assertEqual(old["source_evidence"], [{"excerpt": "current"}])
        self.assertEqual(new, {"key": "new"})
        self.assertEqual(supplied["comments"], packet["comments"])

    def test_mapping_uses_candidate_ids_even_when_candidates_share_an_anchor(self):
        anchor = "a2bbb37a6f624185a715fdbe8bc1c11e"
        candidate = {
            "id": "review:1",
            "anchor_id": anchor,
            "title": "Index corruption",
            "claim": "New trigger corrupts the index",
            "consequence": "Later reads return incorrect records",
            "path": "index.cpp",
            "line": 2,
            "side": "head",
            "internal_metadata": {"id": "not-a-candidate"},
        }
        self.candidates = [candidate, {**candidate, "id": "review:2"}]
        mapped = feedback.mapping_input(self.packet, self.candidates)
        self.assertNotIn(anchor, json.dumps(mapped))
        self.assertNotIn("internal_metadata", json.dumps(mapped))
        self.assertEqual(mapped["candidate_findings"][0]["claim"], candidate["claim"])
        self.assertEqual(mapped["candidate_findings"][0]["path"], candidate["path"])
        self.assertIn("anchor_id", candidate)

        # Distinct earlier findings may legitimately refer to the same candidate.
        self.packet["findings"].append({**self.packet["findings"][0], "key": "old:2"})
        self.mapping["mappings"].append(
            {**self.mapping["mappings"][0], "prior_key": "old:2"}
        )
        self.assertEqual(
            feedback.parse_feedback(
                json.dumps(self.mapping), self.packet, self.candidates
            ),
            self.mapping,
        )
        self.mapping["mappings"][0]["candidate_ids"].append(anchor)
        with self.assertRaisesRegex(
            InvalidReview, "Unknown candidate_ids reference: " + anchor
        ):
            feedback.parse_feedback(
                json.dumps(self.mapping), self.packet, self.candidates
            )

    def test_mapping_schema_references_are_scoped_to_each_request(self):
        schema = feedback.mapping_schema(self.packet, self.candidates)
        properties = schema["properties"]["mappings"]["items"]["properties"]
        self.assertEqual(
            properties["prior_key"]["enum"], [self.packet["findings"][0]["key"]]
        )
        self.assertEqual(
            properties["candidate_ids"]["items"]["enum"], [self.candidates[0]["id"]]
        )
        self.assertEqual(
            properties["comment_ids"]["items"]["enum"],
            [self.packet["comments"][0]["id"]],
        )
        properties["candidate_ids"]["items"]["enum"].append("foreign:1")
        properties["reason"]["type"] = "null"
        fresh = feedback.mapping_schema(self.packet, self.candidates)
        fresh_properties = fresh["properties"]["mappings"]["items"]["properties"]
        self.assertNotIn(
            "foreign:1", fresh_properties["candidate_ids"]["items"]["enum"]
        )
        self.assertEqual(fresh_properties["reason"], protocol.STRING)
        self.assertNotIn(
            "enum", feedback.MAPPING["properties"]["candidate_ids"]["items"]
        )

    def test_empty_feedback_reference_sets_allow_only_empty_lists(self):
        self.packet["comments"] = []
        schema = feedback.mapping_schema(self.packet, [])
        properties = schema["properties"]["mappings"]["items"]["properties"]
        for field in ("candidate_ids", "comment_ids"):
            self.assertEqual(properties[field]["maxItems"], 0)
            self.assertNotIn("enum", properties[field]["items"])
        mapping = self.mapping["mappings"][0]
        mapping.update(
            candidate_ids=[],
            comment_ids=[],
            author_position="none",
            author_position_quote="",
        )
        self.assertEqual(
            feedback.parse_feedback(json.dumps(self.mapping), self.packet, []),
            self.mapping,
        )
        self.packet["findings"] = []
        schema = feedback.mapping_schema(self.packet, [])
        self.assertEqual(schema["properties"]["mappings"]["maxItems"], 0)
        self.assertNotIn(
            "enum", schema["properties"]["mappings"]["items"]["properties"]["prior_key"]
        )

    def test_historical_commit_suggestion_passes_normal_verification(self):
        location = {
            "path": "index.cpp",
            "line": 2,
            "side": "commit",
            "commit": self.snapshot.head_sha,
            "parent": None,
        }
        evidence = [self.citation("commit", 2, self.snapshot.head_sha)]
        self.packet["findings"][0].update(severity="suggestion", **location)
        memory = feedback.reconcile(
            self.packet,
            [self.assessment(candidate_ids=[], source_evidence=evidence)],
            [],
            self.snapshot,
        )
        candidates = feedback.publication_candidates(memory, self.snapshot)
        self.assertEqual(len(candidates), 1)
        repository.read_pr_commit(
            self.snapshot.checkout,
            self.snapshot.diff_base_sha,
            self.snapshot.head_sha,
            self.snapshot.head_sha,
            "index.cpp",
            1,
            anchors=self.snapshot.anchors,
        )
        anchor_id = next(
            key for key, value in self.snapshot.anchors.items() if value == location
        )
        finding = {
            "kind": "suggestion",
            "severity": "suggestion",
            "anchor_id": anchor_id,
            "security": {
                "classification": "non_security",
                "reason": "Commit organization",
            },
            "title": "Keep related changes together",
            "summary": "Improve commit organization",
            "body": "This intermediate change belongs with its caller.",
            "source_evidence": evidence,
        }
        result = {
            "coverage": {"status": "complete", "limitations": []},
            "decisions": [
                {
                    "candidate_ids": [candidates[0]["id"]],
                    "disposition": "supported",
                    "reason": "Current commit evidence supports this suggestion.",
                    "finding": finding,
                }
            ],
        }
        _, accepted = protocol.verification(
            json.dumps(result), candidates, self.snapshot
        )
        self.assertEqual(len(accepted), 1)
        # A historical commit anchor cannot authorize a runtime defect.
        finding.update(kind="defect", severity="major")
        _, accepted = protocol.verification(
            json.dumps(result), candidates, self.snapshot
        )
        self.assertEqual(accepted, [])

    def assessment(self, **kwargs):
        return {
            "prior_key": "1:1:review:1",
            "duplicate_of": None,
            "status": "still_present",
            "candidate_ids": ["review:1"],
            "unchanged": False,
            "unchanged_since_report": True,
            "reason": "The new trigger still reaches the shared limitation.",
            "source_evidence": [self.citation()],
            **kwargs,
        }

    def reconcile(self, assessments, mappings=None):
        return feedback.reconcile(
            self.packet,
            assessments,
            self.candidates,
            self.snapshot,
            mappings or self.mapping,
        )[0]

    def test_author_promise_cannot_hide_new_regression_or_establish_fix(self):
        record = self.reconcile([self.assessment()])
        self.assertEqual(record["status"], "still_present")
        self.assertFalse(record["collapsed"])
        self.assertEqual(record["author_position"], "address_elsewhere")
        record = self.reconcile([self.assessment(status="fixed", source_evidence=[])])
        self.assertEqual(record["status"], "unclear")
        self.assertFalse(record["collapsed"])
        self.assertFalse(record["unchanged_since_report"])
        self.assertEqual(record["severity"], "major")

    def test_undiscovered_and_previously_collapsed_findings_survive(self):
        self.candidates = []
        self.packet["findings"][0].update(status="still_present", collapsed=True)
        record = self.reconcile([])
        self.assertEqual(record["title"], "Index corruption")
        self.assertEqual(record["status"], "unclear")
        self.assertFalse(record["collapsed"])
        self.assertEqual(record["assessment_history"][0]["status"], "still_present")

    def test_collapse_requires_checked_base_and_head_and_explicit_reply(self):
        assessment = self.assessment(unchanged=True)
        self.assertFalse(self.reconcile([assessment])["collapsed"])
        self.assertTrue(self.reconcile([assessment])["unchanged_since_report"])
        assessment["source_evidence"] = [
            self.citation(side, 1) for side in ("base", "head")
        ]
        record = self.reconcile([assessment])
        self.assertTrue(record["collapsed"])
        self.assertTrue(record["unchanged_since_report"])
        self.assertEqual(record["checked_head"], self.snapshot.head_sha)
        self.assertEqual(record["status"], "still_present")
        self.assertEqual(record["body"], self.packet["findings"][0]["body"])
        self.assertFalse(self.reconcile([assessment], {"mappings": []})["collapsed"])
        self.assertTrue(
            self.reconcile([assessment], {"mappings": []})["unchanged_since_report"]
        )

    def test_invalid_references_and_fabricated_evidence_fail_open(self):
        for field, value in (
            ("prior_key", "other-pr"),
            ("comment_ids", ["unknown"]),
            ("candidate_ids", ["missing"]),
            ("comment_ids", ["c1", "c1"]),
        ):
            mapping = json.loads(json.dumps(self.mapping))
            mapping["mappings"][0][field] = value
            with (
                self.subTest(field=field, value=value),
                self.assertRaises(InvalidReview),
            ):
                feedback.parse_feedback(
                    json.dumps(mapping), self.packet, self.candidates
                )
        assessment = self.assessment()
        assessment["source_evidence"][0]["excerpt"] = "fixed();"
        self.assertEqual(self.reconcile([assessment])["status"], "unclear")
        self.assertEqual(
            self.reconcile([self.assessment(prior_key="other-pr")])["status"], "unclear"
        )

    def test_position_requires_the_authors_own_words(self):
        mapping = self.mapping["mappings"][0]
        self.packet["comments"] = [
            {
                "id": "c1",
                "body": "> Will you fix this in a follow-up?\n"
                "good suggestion thanks,\r\nusing `unsigned char` here",
            },
            {"id": "c2", "body": "This is handled in #36753"},
        ]
        for quote, position in (
            ("suggestion thanks, using `unsigned char`", "address_elsewhere"),
            ("", "none"),
            (" ", "none"),
            ("I will address it elsewhere", "none"),
            ("fix this in a follow-up", "none"),
            ("This is handled in #36753", "none"),
        ):
            mapping["author_position_quote"] = quote
            with self.subTest(quote=quote):
                parsed = feedback.parse_feedback(
                    json.dumps(self.mapping), self.packet, self.candidates
                )["mappings"][0]
                self.assertEqual(parsed["author_position"], position)
                self.assertEqual(
                    parsed["author_position_quote"],
                    "" if position == "none" else quote,
                )
                self.assertEqual(parsed["candidate_ids"], ["review:1"])
        assessment = self.assessment(
            unchanged=True,
            source_evidence=[self.citation(side, 1) for side in ("base", "head")],
        )
        self.assertFalse(self.reconcile([assessment])["collapsed"])

    def test_unquoted_previous_position_stays_only_in_history(self):
        previous = self.packet["findings"][0]
        previous.update(status="still_present", author_position="address_elsewhere")
        record = self.reconcile([], {"mappings": []})
        self.assertEqual(record["author_position"], "none")
        self.assertEqual(
            record["assessment_history"][0]["author_position"], "address_elsewhere"
        )

        self.packet["findings"] = [self.reconcile([self.assessment()])]
        record = self.reconcile([], {"mappings": []})
        self.assertEqual(record["author_position"], "address_elsewhere")
        self.assertEqual(record["author_position_quote"], "Addressing elsewhere.")

    def test_feedback_is_scoped_to_both_the_pr_head_and_test_merge(self):
        snapshot = replace(self.snapshot, pr_head_sha="a" * 40)
        source = {"repository": "bitcoin/bitcoin", "number": 123}
        self.packet["revisions"] = {
            "new_head": snapshot.pr_head_sha,
            "new_merge": snapshot.head_sha,
        }
        feedback.validate_packet(self.packet, source, snapshot)
        self.packet["revisions"]["new_merge"] = "b" * 40
        with self.assertRaises(InvalidReview):
            feedback.validate_packet(self.packet, source, snapshot)

    def test_feedback_cannot_cross_pr_or_revision_boundaries(self):
        source = {"repository": "bitcoin/bitcoin", "number": 123}
        self.packet["revisions"] = {"new_head": self.snapshot.head_sha}
        feedback.validate_packet(self.packet, source, self.snapshot)
        for field, value in (
            ("repository", "other/repo"),
            ("number", 124),
            ("revisions", {"new_head": "other"}),
        ):
            packet = {**self.packet, field: value}
            with self.subTest(field=field), self.assertRaises(InvalidReview):
                feedback.validate_packet(packet, source, self.snapshot)

    def test_author_reply_evidence_survives_reconciliation_failure(self):
        self.packet["comments"][0]["url"] = "https://example.org/comment/1"
        record = self.reconcile([self.assessment()])
        self.assertEqual(record["author_comments"], self.packet["comments"])
        self.packet["findings"] = [record]
        self.packet["comments"] = []
        record = self.reconcile([])
        self.assertEqual(
            record["author_comments"][0]["url"], "https://example.org/comment/1"
        )
        self.assertFalse(record["collapsed"])
        self.assertEqual(record["status"], "unclear")

    def test_verified_corrections_remain_in_history(self):
        record = self.reconcile([self.assessment(status="fixed")])
        self.assertEqual(record["status"], "fixed")
        self.assertEqual(record["key"], "1:1:review:1")
        self.assertEqual(record["body"], self.packet["findings"][0]["body"])
        self.packet["findings"] = [record]
        self.assertEqual(feedback.reconciliation_input(self.packet)["findings"], [])
        errors = []
        (carried,) = feedback.reconcile(
            self.packet, [], self.candidates, self.snapshot, validation_errors=errors
        )
        self.assertEqual(errors, [])
        self.assertEqual(carried["status"], "fixed")
        self.assertEqual(carried["assessment_history"], record["assessment_history"])
        self.assertEqual(carried["current_candidate_ids"], [])

    def test_duplicate_history_keeps_provenance_across_unavailable_rechecks(self):
        original = self.packet["findings"][0]
        repeated = {
            **original,
            "key": "2:2:review:1",
            "body": "Same bug, another report",
        }
        self.packet["findings"].append(repeated)
        self.candidates = []
        records = feedback.reconcile(
            self.packet,
            [
                self.assessment(candidate_ids=[]),
                self.assessment(
                    prior_key=repeated["key"],
                    candidate_ids=[],
                    duplicate_of=original["key"],
                ),
            ],
            [],
            self.snapshot,
        )
        self.assertIsNone(records[0]["duplicate_of"])
        self.assertEqual(records[1]["duplicate_of"], original["key"])
        self.assertEqual(
            [r["body"] for r in records], [original["body"], repeated["body"]]
        )
        self.packet["findings"] = records
        records[1]["current_finding_ids"] = ["old:1"]
        retained = feedback.reconcile(self.packet, [], [], self.snapshot)
        self.assertEqual(retained[1]["duplicate_of"], original["key"])
        self.assertEqual(retained[1]["status"], "unclear")
        self.assertEqual(retained[1]["current_finding_ids"], [])
        self.assertEqual(
            retained[1]["assessment_history"][-1]["status"], "still_present"
        )

        # A partial reassessment cannot turn a saved direct link into a chain.
        third = {**original, "key": "3:3:review:1"}
        self.packet["findings"] = [*retained, third]
        records = feedback.reconcile(
            self.packet,
            [
                self.assessment(candidate_ids=[], duplicate_of=third["key"]),
                self.assessment(prior_key=third["key"], candidate_ids=[]),
            ],
            [],
            self.snapshot,
        )
        self.assertEqual(records[0]["duplicate_of"], third["key"])
        self.assertIsNone(records[1]["duplicate_of"])

    def test_shared_candidate_is_not_automatically_a_duplicate(self):
        repeated = {**self.packet["findings"][0], "key": "2:2:review:1"}
        self.packet["findings"].append(repeated)
        self.mapping["mappings"].append(
            {**self.mapping["mappings"][0], "prior_key": repeated["key"]}
        )
        feedback.parse_feedback(json.dumps(self.mapping), self.packet, self.candidates)
        records = feedback.reconcile(
            self.packet,
            [self.assessment(), self.assessment(prior_key=repeated["key"])],
            self.candidates,
            self.snapshot,
            self.mapping,
        )
        self.assertTrue(all(r["status"] == "still_present" for r in records))
        self.assertTrue(all(r["duplicate_of"] is None for r in records))

    def test_invalid_assessment_retains_valid_siblings_and_duplicate_links(self):
        original = self.packet["findings"][0]
        self.packet["findings"].extend(
            {**original, "key": key} for key in ("invalid", "duplicate")
        )
        errors = []
        records = feedback.reconcile(
            self.packet,
            [
                self.assessment(),
                self.assessment(
                    prior_key="invalid",
                    status="fixed",
                    source_evidence=[self.citation("base", 1)],
                ),
                self.assessment(prior_key="duplicate", duplicate_of=original["key"]),
            ],
            self.candidates,
            self.snapshot,
            validation_errors=errors,
        )
        self.assertEqual(
            [entry["status"] for entry in records],
            ["still_present", "unclear", "still_present"],
        )
        self.assertEqual(records[2]["duplicate_of"], original["key"])
        self.assertIsNone(records[1]["checked_head"])
        self.assertEqual(
            errors,
            [
                {
                    "prior_key": "invalid",
                    "error": "Reconciliation requires current source evidence",
                }
            ],
        )

    def test_duplicate_assessment_keys_reject_all_rows_for_that_key(self):
        original = self.packet["findings"][0]
        self.packet["findings"].append({**original, "key": "valid"})
        for conflicting in (
            self.assessment(status="fixed"),
            {"prior_key": original["key"]},
        ):
            for rows in (
                [conflicting, self.assessment()],
                [self.assessment(), conflicting],
            ):
                with self.subTest(rows=rows):
                    errors = []
                    records = feedback.reconcile(
                        self.packet,
                        [*rows, self.assessment(prior_key="valid")],
                        self.candidates,
                        self.snapshot,
                        validation_errors=errors,
                    )
                    self.assertEqual(records[0]["status"], "unclear")
                    self.assertEqual(records[1]["status"], "still_present")
                    self.assertTrue(
                        any(
                            item["prior_key"] == original["key"]
                            and "duplicate" in item["error"].lower()
                            for item in errors
                        )
                    )

    def test_duplicate_links_require_current_evidence_and_a_canonical_target(self):
        original = self.packet["findings"][0]
        repeated = {**original, "key": "2:2:review:1"}
        self.packet["findings"].append(repeated)
        for assessments in (
            [
                self.assessment(duplicate_of=repeated["key"]),
                self.assessment(
                    prior_key=repeated["key"], duplicate_of=original["key"]
                ),
            ],
            [
                self.assessment(),
                self.assessment(
                    prior_key=repeated["key"],
                    duplicate_of=original["key"],
                    status="unclear",
                    source_evidence=[],
                ),
            ],
        ):
            with self.subTest(assessments=assessments):
                records = feedback.reconcile(
                    self.packet, assessments, self.candidates, self.snapshot
                )
                self.assertTrue(all(r.get("duplicate_of") is None for r in records))


if __name__ == "__main__":
    unittest.main()
