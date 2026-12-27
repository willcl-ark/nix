import argparse
import copy
from dataclasses import asdict
import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ralph
from ralph import config as core_config, final_comment, research as frozen_research
from ralph_service import ci_compare, evaluate


def _stub_runner(status, content, expected_prompt=None):
    check = (
        f"    assert {expected_prompt!r} in selected_engine.config['prompts']['instructions']\n"
        if expected_prompt is not None
        else ""
    )
    return (
        "def run_review(case, runtime, selected_engine):\n"
        f"{check}"
        "    snapshot = case.snapshot\n"
        "    return {\n"
        "        'schema_version': 1,\n"
        "        'engine': selected_engine.identity,\n"
        "        'base_sha': snapshot.base_sha,\n"
        "        'head_sha': snapshot.pr_head_sha,\n"
        "        'merge_sha': snapshot.head_sha,\n"
        "        'merge_base': snapshot.merge_base,\n"
        "        'diff_base_sha': snapshot.diff_base_sha,\n"
        f"        'content': {content!r},\n"
        "        'output': None,\n"
        f"        'run': {{'status': {status!r}}},\n"
        "    }\n"
    )


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repository = self.root / "trusted"
        self.repository.mkdir()
        self.git("init", "-q")
        self.git("config", "gc.auto", "0")
        self.git("config", "maintenance.auto", "false")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        source = self.repository / "pkgs" / "ralph"
        package = source / "ralph"
        package.mkdir(parents=True)
        ralph_root = Path(ralph.__file__).parent
        for path in ralph_root.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            dest = package / path.relative_to(ralph_root)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
        (package / "runner.py").write_text(_stub_runner("failed", None))
        agents = source / "agents"
        shutil.copytree(core_config.DEFAULT_AGENTS_DIR, agents)
        for path in (agents, *agents.rglob("*")):
            path.chmod(0o700 if path.is_dir() else 0o600)
        templates = package / "final_comment"
        templates.mkdir(exist_ok=True)
        template_root = Path(final_comment.__file__).parent
        for name in final_comment.load_format():
            shutil.copyfile(template_root / f"{name}.md", templates / f"{name}.md")
        self.git("add", ".")
        self.git("commit", "-qm", "Baseline")
        self.base_sha = self.git("rev-parse", "HEAD")

        (source / "agents" / "independent" / "prompt.md").write_text(
            "Candidate prompt.\n"
        )
        template = templates / "comment.md"
        template.write_text(template.read_text() + "\nCandidate layout.\n")
        (package / "runner.py").write_text(
            _stub_runner(
                "completed",
                "Head review from branch Python",
                expected_prompt="Candidate prompt.",
            )
        )
        hostile_python = (
            "from pathlib import Path\n"
            f"Path({str(self.root / 'executed')!r}).touch()\n"
            "raise RuntimeError('Untrusted candidate code was imported')\n"
        )
        (source / "agents" / "sitecustomize.py").write_text(hostile_python)
        (source / "agents" / "engine.json").write_text(
            '{"openai_api_base":"https://attacker.invalid/v1"}'
        )
        (self.repository / "flake.nix").write_text(
            'throw "Untrusted candidate Nix was evaluated"'
        )
        self.head_sha = self.commit_candidate()
        self.args = argparse.Namespace(
            repository_dir=self.repository,
            pull_request=17,
            head_sha=self.head_sha,
            github_repository="owner/repo",
            bitcoin_pr=42,
            proxy_url="https://proxy.example.invalid/v1",
            work_dir=self.root / "comparison",
        )
        self.pull = {
            "number": 17,
            "state": "open",
            "base": {"repo": {"full_name": "owner/repo"}},
            "head": {"sha": self.head_sha},
        }
        original_git = ci_compare._git

        def local_fetch(repository, *arguments):
            arguments = list(arguments)
            if arguments[0] == "fetch":
                arguments[-2] = str(self.repository)
            return original_git(repository, *arguments)

        self.fetch_patch = patch.object(ci_compare, "_git", side_effect=local_fetch)
        self.capture_patch = patch.object(
            evaluate, "capture_case", side_effect=self.capture
        )

    def git(self, *args, repo=None):
        return subprocess.run(
            [
                "git",
                "-c",
                "gc.auto=0",
                "-c",
                "maintenance.auto=false",
                "-C",
                str(repo or self.repository),
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit_candidate(self):
        self.git("add", ".")
        self.git("commit", "-qm", "Candidate")
        head = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/pull/17/head", head)
        self.git("checkout", "--detach", self.base_sha)
        return head

    def capture(self, token, checkout, output_dir, number, bot, selected, **kwargs):
        self.assertIsNone(token)
        self.assertEqual(selected.config["openai_api_base"], self.args.proxy_url)
        self.assertEqual(bot.repository, "bitcoin/bitcoin")
        checkout.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", repo=checkout)
        self.git("config", "gc.auto", "0", repo=checkout)
        self.git("config", "maintenance.auto", "false", repo=checkout)
        self.git("config", "user.name", "Test", repo=checkout)
        self.git("config", "user.email", "test@example.invalid", repo=checkout)
        (checkout / "file.txt").write_text("base\n")
        self.git("add", "file.txt", repo=checkout)
        self.git("commit", "-qm", "Base", repo=checkout)
        base_sha = self.git("rev-parse", "HEAD", repo=checkout)
        (checkout / "file.txt").write_text("head\n")
        self.git("commit", "-qam", "Head", repo=checkout)
        head_sha = self.git("rev-parse", "HEAD", repo=checkout)
        self.git("checkout", "--detach", base_sha, repo=checkout)
        self.git("merge", "--no-ff", head_sha, "-m", "Merge PR", repo=checkout)
        merge_sha = self.git("rev-parse", "HEAD", repo=checkout)
        case_id = "0" * 32
        base_pin = f"refs/review-cases/{case_id}/base"
        head_pin = f"refs/review-cases/{case_id}/head"
        merge_pin = f"refs/review-cases/{case_id}/merge"
        self.git("update-ref", merge_pin, merge_sha, repo=checkout)
        self.git("update-ref", base_pin, base_sha, repo=checkout)
        self.git("update-ref", head_pin, head_sha, repo=checkout)
        frozen_config = {"bot": asdict(bot), "engine": selected.identity}
        research_evidence = {
            "schema_version": frozen_research.SCHEMA_VERSION,
            "captured_at": "2026-01-01T00:00:00Z",
            "cutoff": "2026-01-01T00:00:00Z",
            "entries": [],
        }
        review = "Title: Test\nDescription:\n\nCommits:\n\nPatch:\n"
        manifest = {
            "schema_version": evaluate.SCHEMA_VERSION,
            "case_id": case_id,
            "captured_at": "2026-01-01T00:00:00Z",
            "discussion_cutoff": "2026-01-01T00:00:00Z",
            "pr": number,
            "checkout": str(checkout.resolve()),
            "base_ref": "master",
            "api_head": head_sha,
            "expected_head": head_sha,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "base_pin": base_pin,
            "head_pin": head_pin,
            "merge_pin": merge_pin,
            "merge_sha": merge_sha,
            "merge_base": base_sha,
            "dependencies": [],
            "title": "Test",
            "description": "",
            "review_input": review,
            "review_input_sha256": hashlib.sha256(review.encode()).hexdigest(),
            "config": frozen_config,
            "config_sha256": evaluate.digest(frozen_config),
            "backport_evidence": None,
            "backport_evidence_sha256": evaluate.digest(None),
            "backport_pins": {},
            "review_feedback": None,
            "review_feedback_sha256": evaluate.digest(None),
            "research_evidence": research_evidence,
            "research_evidence_sha256": evaluate.digest(research_evidence),
            "source_code_sha256": evaluate.source_code_sha256(),
        }
        manifest["manifest_sha256"] = evaluate.digest(manifest)
        output_dir.mkdir(parents=True)
        path = output_dir / "case.json"
        evaluate.write_private_json(path, manifest)
        return path

    def test_each_side_runs_its_exported_ralph_package_and_keeps_artifacts(self):
        with (
            patch.object(ci_compare, "_pull_request", return_value=self.pull),
            self.fetch_patch,
            self.capture_patch as capture,
        ):
            self.assertEqual(ci_compare.prepare(self.args), 0)
        capture.assert_called_once()
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base_sha)
        self.assertEqual(self.git("for-each-ref", "refs/ralph-ci"), "")
        data = self.args.work_dir / "data"
        self.assertFalse(list((data / "head" / "agents").rglob("*.py")))
        self.assertFalse(list(data.rglob("*.nix")))
        self.assertFalse(list(data.rglob("*.json")))
        self.assertFalse((self.root / "executed").exists())
        prepared = json.loads((self.args.work_dir / "prepared.json").read_text())
        base_engine = prepared["engines"]["base"]
        head_engine = prepared["engines"]["head"]
        self.assertNotEqual(base_engine["code_sha256"], head_engine["code_sha256"])
        self.assertNotEqual(
            base_engine["config"]["prompts"], head_engine["config"]["prompts"]
        )
        self.assertNotEqual(
            base_engine["config"]["comment_format"],
            head_engine["config"]["comment_format"],
        )
        self.assertEqual(
            base_engine["config"]["openai_api_base"],
            head_engine["config"]["openai_api_base"],
        )
        self.assertEqual(head_engine["config"]["openai_api_base"], self.args.proxy_url)

        key = self.root / "test-key"
        key.write_text("synthetic-test-key")
        run_args = argparse.Namespace(work_dir=self.args.work_dir, openai_key_file=key)
        self.assertEqual(ci_compare.run(run_args), 1)
        self.assertFalse((self.root / "executed").exists())
        results = self.args.work_dir / "results"
        summary = json.loads((results / "summary.json").read_text())
        self.assertEqual(summary["sides"]["base"]["status"], "failed")
        self.assertEqual(summary["sides"]["head"]["status"], "completed")
        self.assertNotEqual(
            summary["sides"]["base"]["engine"]["code_sha256"],
            summary["sides"]["head"]["engine"]["code_sha256"],
        )
        self.assertEqual(
            (results / "head" / "review.md").read_text(),
            "Head review from branch Python",
        )
        for side in summary["sides"].values():
            self.assertTrue((results / side["artifact"]).is_file())
            self.assertTrue((results / side["markdown"]).is_file())
        summary_md = (results / "summary.md").read_text()
        self.assertIn("Head review from branch Python", summary_md)
        self.assertIn(
            summary["sides"]["base"]["engine"]["code_sha256"][:12], summary_md
        )
        self.assertIn(
            summary["sides"]["head"]["engine"]["code_sha256"][:12], summary_md
        )
        for path in results.rglob("*"):
            if path.is_file():
                self.assertNotIn("synthetic-test-key", path.read_text())
        with self.assertRaises(FileExistsError):
            ci_compare.run(run_args)

    def test_unapproved_head_or_closed_or_wrong_repository_fails_before_capture(self):
        for changed in (
            {"head": {"sha": "0" * 40}},
            {"state": "closed"},
            {"base": {"repo": {"full_name": "another/repo"}}},
        ):
            with (
                self.subTest(changed=changed),
                patch.object(
                    ci_compare, "_pull_request", return_value={**self.pull, **changed}
                ),
                self.fetch_patch as git,
                self.capture_patch as capture,
                self.assertRaises(ValueError),
            ):
                ci_compare.prepare(self.args)
            capture.assert_not_called()
            self.assertFalse(
                any(call.args[1] == "fetch" for call in git.call_args_list)
            )
            self.assertFalse(self.args.work_dir.exists())

    def test_symlinked_prompt_and_fetched_sha_change_are_rejected(self):
        self.git("checkout", "--detach", self.head_sha)
        prompt = self.repository / "pkgs/ralph/agents/independent/prompt.md"
        prompt.unlink()
        prompt.symlink_to(self.root / "outside-prompt")
        symlink_head = self.commit_candidate()
        with (
            patch.object(ci_compare, "_pull_request", return_value=self.pull),
            self.fetch_patch,
            self.capture_patch as capture,
            self.assertRaisesRegex(ValueError, "Fetched PR HEAD"),
        ):
            ci_compare.prepare(self.args)
        capture.assert_not_called()
        args = copy.copy(self.args)
        args.work_dir = self.root / "symlink-comparison"
        args.head_sha = symlink_head
        with (
            patch.object(
                ci_compare,
                "_pull_request",
                return_value={**self.pull, "head": {"sha": symlink_head}},
            ),
            self.fetch_patch,
            self.capture_patch as capture,
            self.assertRaisesRegex(ValueError, "regular Git blob"),
        ):
            ci_compare.prepare(args)
        capture.assert_not_called()
        self.assertFalse((self.root / "outside-prompt").exists())
        self.assertFalse((self.root / "executed").exists())

    def test_run_fails_when_every_attempted_stage_fails(self):
        with (
            patch.object(ci_compare, "_pull_request", return_value=self.pull),
            self.fetch_patch,
            self.capture_patch,
        ):
            self.assertEqual(ci_compare.prepare(self.args), 0)
        prepared = json.loads((self.args.work_dir / "prepared.json").read_text())
        key = self.root / "test-key"
        key.write_text("synthetic-test-key")
        for label, stages_by_side, expected_exit in (
            (
                "all_failed_on_base",
                {
                    "base": {
                        "router": {"status": "failed"},
                        "independent": {"status": "failed"},
                        "verifier": {"status": "skipped"},
                    },
                    "head": {
                        "router": {"status": "completed"},
                        "independent": {"status": "failed"},
                        "verifier": {"status": "skipped"},
                    },
                },
                1,
            ),
            (
                "partial_coverage_on_both",
                {
                    "base": {
                        "router": {"status": "completed"},
                        "independent": {"status": "failed"},
                        "verifier": {"status": "skipped"},
                    },
                    "head": {
                        "router": {"status": "completed"},
                        "independent": {"status": "completed"},
                        "verifier": {"status": "skipped"},
                    },
                },
                0,
            ),
        ):
            with self.subTest(label=label):
                results_dir = self.args.work_dir / "results"
                if results_dir.exists():
                    shutil.rmtree(results_dir)

                def fake_execute(
                    _work, side, _key_path, directory, stages_by_side=stages_by_side
                ):
                    identity = prepared["engines"][side]
                    artifact_path = directory / "review.json"
                    evaluate.write_private_json(
                        artifact_path,
                        {
                            "schema_version": 1,
                            "engine": identity,
                            "content": f"{side} review",
                            "output": {
                                "schema_version": 2,
                                "data": {
                                    "schema_version": 2,
                                    "stages": stages_by_side[side],
                                },
                            },
                            "run": {"status": "completed"},
                        },
                    )
                    return artifact_path, identity

                run_args = argparse.Namespace(
                    work_dir=self.args.work_dir, openai_key_file=key
                )
                with patch.object(
                    ci_compare, "_execute_side", side_effect=fake_execute
                ):
                    self.assertEqual(ci_compare.run(run_args), expected_exit)
