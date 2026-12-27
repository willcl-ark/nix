import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ralph import (
    agy,
    artifacts,
    config,
    coverage,
    engine,
    model,
    pipeline,
    protocol,
    trace,
    usage,
)
from ralph.repository import snapshot_repository


def _git(directory, *args):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    return subprocess.run(
        ["git", "-C", str(directory), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()


def _make_repo(root):
    repo = Path(root) / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "new_head_only.py").write_text("secret_pr = True\n", encoding="utf-8")
    _git(repo, "add", "app.py", "new_head_only.py")
    _git(repo, "commit", "-q", "-m", "head change")
    head_sha = _git(repo, "rev-parse", "HEAD")
    return repo, base_sha, head_sha


def _write_fake_agy(directory, body):
    script = Path(directory) / "fake-agy"
    script.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


class AgyBackendTests(unittest.TestCase):
    def test_agy_review_exports_head_and_base_and_records_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha, head_sha = _make_repo(tmp)
            snapshot = snapshot_repository(repo, base_sha, head_sha)
            ledger = usage.Ledger(Path(tmp) / "usage.sqlite3")
            req_usage = usage.RequestUsage(ledger, "rev-1", capture=True)
            observed_path = Path(tmp) / "observed.json"

            fake = _write_fake_agy(
                tmp,
                f"""
import json, os, sys
from pathlib import Path
cwd = Path.cwd()
args = sys.argv[1:]
add_dir = Path(args[args.index("--add-dir") + 1])
schema_path = Path(args[args.index("--json-schema") + 1])
settings_path = Path(args[args.index("--settings") + 1])
raw_stdin = sys.stdin.read().strip()
msg = json.loads(raw_stdin)
prompt = msg["message"]["content"]
Path({str(observed_path)!r}).write_text(json.dumps({{
    "has_print_flag": "--print" in args,
    "input_format": args[args.index("--input-format") + 1],
    "stdin_event": msg["event"],
    "cwd_files": sorted(p.name for p in cwd.iterdir()),
    "add_dir_files": sorted(p.name for p in add_dir.iterdir()),
    "head_has_git": (cwd / ".git").exists(),
    "base_has_git": (add_dir / ".git").exists(),
    "head_content": (cwd / "app.py").read_text(),
    "base_content": (add_dir / "app.py").read_text(),
    "schema_loaded": "properties" in json.loads(schema_path.read_text()),
    "settings": json.loads(settings_path.read_text()),
    "prompt_has_diff": "PR DIFF" in prompt,
    "cwd_str": str(cwd),
}}))
print(json.dumps({{"event": "init", "conversation_id": "conv-123"}}))
print(json.dumps({{"event": "step_update", "step_update": {{"step_type": "tool", "tool_name": "read_file", "state": "DONE"}}}}))
print(json.dumps({{"event": "result", "result": {{
    "conversation_id": "conv-123",
    "status": "SUCCESS",
    "duration_seconds": 3.5,
    "num_turns": 2,
    "structured_output": {{"ok": True}},
    "usage": {{"input_tokens": 100, "output_tokens": 20, "thinking_tokens": 5, "cache_read_tokens": 10}},
}}}}))
""",
            )

            record = {}
            answer = agy.agy_review(
                str(fake),
                "PR DIFF",
                snapshot,
                record,
                prompt="Review this PR",
                model="gemini-4-neon-high",
                stage_name="adversarial_agy",
                usage=req_usage,
                response_schema={
                    "type": "object",
                    "properties": {"ok": {"type": "boolean"}},
                },
                timeout=30,
            )

            self.assertEqual(json.loads(answer), {"ok": True})
            observed = json.loads(observed_path.read_text())
            self.assertFalse(observed["has_print_flag"])
            self.assertEqual(observed["input_format"], "stream-json")
            self.assertEqual(observed["stdin_event"], "user")
            self.assertEqual(observed["head_content"], "x = 2\n")
            self.assertEqual(observed["base_content"], "x = 1\n")
            self.assertFalse(observed["head_has_git"])
            self.assertFalse(observed["base_has_git"])
            self.assertIn("new_head_only.py", observed["cwd_files"])
            self.assertNotIn("new_head_only.py", observed["add_dir_files"])
            self.assertTrue(observed["schema_loaded"])
            self.assertEqual(observed["settings"]["allowNonWorkspaceAccess"], False)
            self.assertEqual(
                observed["settings"]["permissions"]["allow"],
                ["command(*)"],
            )
            self.assertEqual(
                observed["settings"]["permissions"]["deny"],
                ["write_file(*)", "mcp(*)"],
            )
            self.assertTrue(observed["prompt_has_diff"])
            # Temp workspace must be cleaned up after agy_review returns.
            self.assertFalse(Path(observed["cwd_str"]).exists())

            self.assertEqual(record["tools"][0]["name"], "read_file")
            metrics = trace.request_metrics([record])
            self.assertEqual(metrics["model_turns"], 1)
            self.assertEqual(metrics["tool_calls"], 1)
            self.assertEqual(metrics["total_input_tokens"], 100)
            self.assertEqual(metrics["total_output_tokens"], 20)
            self.assertEqual(metrics["total_cached_tokens"], 10)
            self.assertEqual(metrics["total_reasoning_tokens"], 5)
            self.assertEqual(req_usage.summary()["request_count"], 1)
            with ledger._connection() as db:
                request, response = db.execute(
                    "SELECT request_sha256,response_sha256 FROM request_evidence"
                ).fetchone()
            objects = Path(tmp) / "evidence" / "objects"
            prompt = artifacts.get(objects, request)["prompt"]
            self.assertTrue(prompt.startswith("Review this PR"))
            self.assertTrue(prompt.endswith("PR DIFF"))
            captured = artifacts.get(objects, response)
            self.assertEqual(captured["answer"], answer)
            self.assertEqual(
                captured["tools"], [{"name": "read_file", "outcome": "ok"}]
            )

    def test_base_only_export_hides_pr_head_and_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha, head_sha = _make_repo(tmp)
            snapshot = snapshot_repository(repo, base_sha, head_sha)
            observed_path = Path(tmp) / "observed.json"

            fake = _write_fake_agy(
                tmp,
                f"""
import json, sys
from pathlib import Path
cwd = Path.cwd()
Path({str(observed_path)!r}).write_text(json.dumps({{
    "has_add_dir": "--add-dir" in sys.argv,
    "parent_entries": sorted(p.name for p in cwd.parent.iterdir()),
    "cwd_files": sorted(p.name for p in cwd.iterdir()),
    "app_content": (cwd / "app.py").read_text(),
}}))
print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "structured_output": {{"ok": True}}}}}}))
""",
            )

            agy.agy_review(
                str(fake),
                "Neutral problem",
                snapshot,
                {},
                prompt="Propose alternatives",
                model="gemini-4-neon-high",
                base_only=True,
                timeout=30,
            )

            observed = json.loads(observed_path.read_text())
            self.assertFalse(observed["has_add_dir"])
            self.assertNotIn("head", observed["parent_entries"])
            self.assertNotIn("new_head_only.py", observed["cwd_files"])
            self.assertEqual(observed["app_content"], "x = 1\n")

    def test_nonzero_exit_records_detail_for_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha, head_sha = _make_repo(tmp)
            snapshot = snapshot_repository(repo, base_sha, head_sha)
            fake = _write_fake_agy(
                tmp,
                'import sys; sys.stderr.write("OAuth token expired\\n"); sys.exit(1)',
            )
            record = {"model": "gemini-4-neon-high", "turns": [], "tools": []}
            ledger = usage.Ledger(Path(tmp) / "usage.sqlite3")
            req_usage = usage.RequestUsage(ledger, "rev-cli-fail")
            with self.assertRaises(agy.AgyError) as ctx:
                agy.agy_review(
                    str(fake),
                    "diff",
                    snapshot,
                    record,
                    prompt="Review",
                    model="gemini-4-neon-high",
                    usage=req_usage,
                    timeout=30,
                )
            self.assertEqual(ctx.exception.exit_code, 1)
            self.assertIn("OAuth token expired", ctx.exception.detail)
            self.assertEqual(req_usage.summary()["status_counts"], {"failed": 1})
            record["status"] = "failed"
            record["error_type"] = "AgyError"
            summary = coverage.summarize({"stages": {"adversarial_agy": record}})
            self.assertEqual(coverage.lost_stages(summary), ["adversarial_agy"])
            self.assertIn("OAuth token expired", summary["issues"][0]["reason"])

    def test_empty_result_records_stderr_detail_and_fails_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha, head_sha = _make_repo(tmp)
            snapshot = snapshot_repository(repo, base_sha, head_sha)
            fake = _write_fake_agy(
                tmp,
                """
import json, sys
sys.stderr.write("jetski: no output produced — tool auto-denied\\n")
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": ""}}))
""",
            )
            record = {"model": "gemini-4-neon-high", "turns": [], "tools": []}
            ledger = usage.Ledger(Path(tmp) / "usage.sqlite3")
            req_usage = usage.RequestUsage(ledger, "rev-empty")
            with self.assertRaises(agy.AgyError) as ctx:
                agy.agy_review(
                    str(fake),
                    "diff",
                    snapshot,
                    record,
                    prompt="Review",
                    model="gemini-4-neon-high",
                    usage=req_usage,
                    timeout=30,
                )
            self.assertIn("tool auto-denied", ctx.exception.detail)
            self.assertIn("tool auto-denied", record["error_detail"])
            self.assertEqual(req_usage.summary()["status_counts"], {"uncertain": 1})

    def test_timeout_cleans_up_workspace_and_records_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha, head_sha = _make_repo(tmp)
            snapshot = snapshot_repository(repo, base_sha, head_sha)
            cwd_file = Path(tmp) / "cwd.txt"
            fake = _write_fake_agy(
                tmp,
                f"import time; from pathlib import Path; Path({str(cwd_file)!r}).write_text(str(Path.cwd())); time.sleep(30)",
            )
            record = {}
            with self.assertRaises(agy.AgyError) as ctx:
                agy.agy_review(
                    str(fake),
                    "diff",
                    snapshot,
                    record,
                    prompt="Review",
                    model="gemini-4-neon-high",
                    timeout=1,
                )
            self.assertIn("Timed out", ctx.exception.detail)
            self.assertIn("Timed out", record["error_detail"])
            self.assertFalse(Path(cwd_file.read_text()).exists())

    def test_cancellation_raises_stale_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha, head_sha = _make_repo(tmp)
            snapshot = snapshot_repository(repo, base_sha, head_sha)
            fake = _write_fake_agy(tmp, "import time; time.sleep(30)")
            calls = 0

            def cancelled():
                nonlocal calls
                calls += 1
                return calls > 1

            with self.assertRaises(model.StaleReview):
                agy.agy_review(
                    str(fake),
                    "diff",
                    snapshot,
                    {},
                    prompt="Review",
                    model="gemini-4-neon-high",
                    is_cancelled=cancelled,
                    timeout=30,
                )

    def test_current_engine_preserves_identity_without_agy_executable(self):
        saved = engine.load().config
        self.assertNotIn("agy_executable", saved)
        with_agy = engine.load(config={"agy_executable": "/nix/store/fake/bin/agy"})
        self.assertEqual(with_agy.config["agy_executable"], "/nix/store/fake/bin/agy")

    def test_adversarial_agy_failure_is_nonfatal_in_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha, head_sha = _make_repo(tmp)
            snapshot = snapshot_repository(repo, base_sha, head_sha)
            fake = _write_fake_agy(
                tmp,
                'import sys; sys.stderr.write("quota exhausted\\n"); sys.exit(1)',
            )
            case = engine.ReviewCase(review="diff", snapshot=snapshot)
            runtime = engine.Runtime(case=case, api_key="key")
            runtime.agy_executable = str(fake)
            prompts = config.PromptConfig.load(profile="default")

            def fake_http_review(*args, **kwargs):
                stage = kwargs["stage_name"]
                if stage == "verifier":
                    return json.dumps(
                        {
                            "coverage": {"status": "complete", "limitations": []},
                            "decisions": [],
                        }
                    )
                if stage == "challenger":
                    return json.dumps({"challenges": []})
                if stage == "judge":
                    return json.dumps(
                        {
                            "coverage": {"status": "complete", "limitations": []},
                            "summary": "No issues.",
                            "decisions": [],
                        }
                    )
                return json.dumps(
                    {
                        "coverage": {"status": "complete", "limitations": []},
                        "requires_sensitive_review": False,
                        "findings": [],
                    }
                )

            plan = {
                "tier": "sensitive",
                "audits": [],
                "profiles": ["consensus"],
                "evidence": [],
                "historical_research": {
                    "mode": "none",
                    "queries": [],
                    "reason": "none",
                },
            }
            with (
                patch.object(model, "openai_review", side_effect=fake_http_review),
                patch.object(pipeline.routing, "plan_review", return_value=plan),
            ):
                result = pipeline.review_with_independent_passes(
                    case, runtime, prompts, routing_mode="enabled"
                )

            self.assertIsInstance(result.content, str)
            agy_stage = runtime.debug["stages"]["adversarial_agy"]
            self.assertEqual(agy_stage["status"], "failed")
            self.assertEqual(agy_stage["error_type"], "AgyError")
            self.assertIn("quota exhausted", agy_stage["error_detail"])
            self.assertEqual(
                coverage.lost_stages(runtime.debug["coverage"]), ["adversarial_agy"]
            )

    def test_design_agy_and_alternatives_agy_run_in_parallel_with_base_only_isolation(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha, head_sha = _make_repo(tmp)
            snapshot = snapshot_repository(repo, base_sha, head_sha)
            log_path = Path(tmp) / "stages.jsonl"
            fake = _write_fake_agy(
                tmp,
                f"""
import json, os, sys
from pathlib import Path
stage = os.environ.get("RALPH_AGY_STAGE")
cwd = Path.cwd()
entry = {{
    "stage": stage,
    "has_add_dir": "--add-dir" in sys.argv,
    "cwd_files": sorted(p.name for p in cwd.iterdir()),
}}
with open({str(log_path)!r}, "a", encoding="utf-8") as handle:
    handle.write(json.dumps(entry) + "\\n")
if stage == "alternatives_agy":
    output = {{
        "coverage": {{"status": "complete", "limitations": []}},
        "alternatives": [{{
            "name": "Neon blind option",
            "concept": "Use a simpler table",
            "benefit": "Less state",
            "cost": "Extra lookup",
            "unresolved": "None",
            "provenance": "agent_inference",
            "citations": [],
        }}],
    }}
elif stage == "archaeologist":
    output = {{
        "coverage": {{"status": "complete", "limitations": []}},
        "assessment": {{
            "goal": "Simplify app",
            "problem": "Complex state",
            "baseline": "x = 1",
            "delivered_benefit": "Smaller diff",
            "relevant_history": "None",
            "recommendation": "Proceed",
            "assessment": "worth_pursuing",
            "proposed_review": "continue",
            "review_reason": "Clear",
            "decisive_question": "None",
            "technical_assumptions": [],
            "citations": [],
            "alternatives": [],
        }},
    }}
else:
    output = {{
        "coverage": {{"status": "complete", "limitations": []}},
        "requires_sensitive_review": False,
        "findings": [],
    }}
print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "structured_output": output}}}}))
""",
            )
            case = engine.ReviewCase(
                review="diff",
                snapshot=snapshot,
                source={"kind": "pull_request", "url": "https://example.invalid/pr/1"},
            )
            runtime = engine.Runtime(case=case, api_key="key")
            runtime.agy_executable = str(fake)
            prompts = config.PromptConfig.load(profile="default")
            seen_blind = []

            def fake_http_review(*args, **kwargs):
                stage = kwargs["stage_name"]
                if stage == "archaeologist":
                    return json.dumps(
                        {
                            "coverage": {"status": "complete", "limitations": []},
                            "assessment": {
                                "goal": "Simplify app",
                                "problem": "Complex state",
                                "baseline": "x = 1",
                                "delivered_benefit": "Smaller diff",
                                "relevant_history": "None",
                                "recommendation": "Proceed",
                                "assessment": "worth_pursuing",
                                "proposed_review": "continue",
                                "review_reason": "Clear",
                                "decisive_question": "None",
                                "technical_assumptions": [],
                                "citations": [],
                                "alternatives": [],
                            },
                        }
                    )
                if stage == "alternatives":
                    return json.dumps(
                        {
                            "coverage": {"status": "complete", "limitations": []},
                            "alternatives": [
                                {
                                    "name": "GPT blind option",
                                    "concept": "Keep inline",
                                    "benefit": "Zero indirection",
                                    "cost": "Duplication",
                                    "unresolved": "None",
                                    "provenance": "agent_inference",
                                    "citations": [],
                                }
                            ],
                        }
                    )
                if stage == "concept_verifier":
                    payload = json.loads(
                        args[1].split("Concept verification input:\n")[1]
                    )
                    seen_blind.extend(payload["blind_alternatives"])
                    return json.dumps(
                        {
                            "coverage": {"status": "complete", "limitations": []},
                            "disposition": "drop",
                            "reason": "No objection",
                            "summary": "",
                            "citations": [],
                            "alternatives": [
                                {
                                    "source": "blind_alternatives",
                                    "index": idx,
                                    "disposition": "drop",
                                    "reason": "Not needed",
                                }
                                for idx in range(len(payload["blind_alternatives"]))
                            ],
                        }
                    )
                if stage == "verifier":
                    return json.dumps(
                        {
                            "coverage": {"status": "complete", "limitations": []},
                            "decisions": [],
                        }
                    )
                if stage == "challenger":
                    return json.dumps({"challenges": []})
                if stage == "judge":
                    return json.dumps(
                        {
                            "coverage": {"status": "complete", "limitations": []},
                            "summary": "No issues.",
                            "decisions": [],
                        }
                    )
                return json.dumps(
                    {
                        "coverage": {"status": "complete", "limitations": []},
                        "requires_sensitive_review": False,
                        "findings": [],
                    }
                )

            plan = {
                "tier": "standard",
                "audits": ["design"],
                "profiles": [],
                "evidence": [],
                "historical_research": {
                    "mode": "none",
                    "queries": [],
                    "reason": "none",
                },
            }
            with (
                patch.object(model, "openai_review", side_effect=fake_http_review),
                patch.object(pipeline.routing, "plan_review", return_value=plan),
            ):
                pipeline.review_with_independent_passes(
                    case,
                    runtime,
                    prompts,
                    routing_mode="enabled",
                    blind_alternatives=True,
                    archaeology=True,
                )

            logged = {
                entry["stage"]: entry
                for entry in (
                    json.loads(line)
                    for line in log_path.read_text(encoding="utf-8").splitlines()
                )
            }
            self.assertIn("design_agy", logged)
            self.assertTrue(logged["design_agy"]["has_add_dir"])
            self.assertIn("new_head_only.py", logged["design_agy"]["cwd_files"])
            self.assertIn("alternatives_agy", logged)
            self.assertFalse(logged["alternatives_agy"]["has_add_dir"])
            self.assertNotIn(
                "new_head_only.py", logged["alternatives_agy"]["cwd_files"]
            )
            self.assertEqual(
                [item["name"] for item in seen_blind],
                ["GPT blind option", "Neon blind option"],
            )
            self.assertEqual(
                runtime.debug["stages"]["design_agy"]["status"], "completed"
            )
            self.assertEqual(
                runtime.debug["stages"]["alternatives_agy"]["status"], "completed"
            )

    def test_discovery_schema_rewrites_and_resolves_anchors(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha, head_sha = _make_repo(tmp)
            snapshot = snapshot_repository(repo, base_sha, head_sha)
            schema_seen = Path(tmp) / "schema.json"
            fake = _write_fake_agy(
                tmp,
                f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
schema_path = Path(args[args.index("--json-schema") + 1])
Path({str(schema_seen)!r}).write_text(schema_path.read_text(), encoding="utf-8")
output = {{
    "coverage": {{"status": "complete", "limitations": []}},
    "requires_sensitive_review": False,
    "findings": [
        {{
            "kind": "defect",
            "path": "head/app.py",
            "side": "head",
            "line": 1,
            "title": "Valid head finding",
            "claim": "x changed to 2",
            "consequence": "breaks callers",
            "evidence": "app.py:1",
            "correction": "keep 1",
            "uncertainty": "",
        }},
        {{
            "kind": "design",
            "path": "../base/app.py",
            "side": "base",
            "line": 1,
            "title": "Valid base finding",
            "claim": "base value",
            "consequence": "behavior shift",
            "evidence": "base/app.py:1",
            "correction": "",
            "uncertainty": "",
        }},
        {{
            "kind": "defect",
            "path": "app.py",
            "side": "head",
            "line": 999,
            "title": "Out of bounds line",
            "claim": "bad line",
            "consequence": "none",
            "evidence": "app.py:999",
            "correction": "",
            "uncertainty": "",
        }},
        {{
            "kind": "defect",
            "path": "missing.py",
            "side": "head",
            "line": 1,
            "title": "Missing file",
            "claim": "bad path",
            "consequence": "none",
            "evidence": "missing.py:1",
            "correction": "",
            "uncertainty": "",
        }},
    ],
}}
print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "structured_output": output}}}}))
""",
            )
            answer = agy.agy_review(
                str(fake),
                "PR DIFF",
                snapshot,
                {},
                prompt="Review",
                model="gemini-4-neon-high",
                response_schema=protocol.DISCOVERY_SCHEMA,
                timeout=30,
            )
            # Original schema must not be mutated.
            self.assertIn(
                "anchor_id",
                protocol.DISCOVERY_SCHEMA["properties"]["findings"]["items"][
                    "properties"
                ],
            )
            sent = json.loads(schema_seen.read_text(encoding="utf-8"))
            sent_props = sent["properties"]["findings"]["items"]["properties"]
            self.assertNotIn("anchor_id", sent_props)
            self.assertTrue({"path", "side", "line"} <= set(sent_props))

            parsed = protocol.discovery(answer, "adversarial_agy", snapshot)
            self.assertEqual(len(parsed["findings"]), 2)
            self.assertEqual(len(parsed["rejected_findings"]), 2)
            self.assertEqual(parsed["findings"][0]["path"], "app.py")
            self.assertEqual(parsed["findings"][0]["side"], "head")
            self.assertEqual(parsed["findings"][0]["line"], 1)
            self.assertEqual(parsed["findings"][1]["path"], "app.py")
            self.assertEqual(parsed["findings"][1]["side"], "base")
            self.assertEqual(parsed["findings"][1]["line"], 1)

    def test_rephrase_refused_prompt_runs_no_tools_agy_and_returns_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = usage.Ledger(Path(tmp) / "usage.sqlite3")
            req_usage = usage.RequestUsage(ledger, "rev-rephrase")
            observed_path = Path(tmp) / "observed.json"
            fake = _write_fake_agy(
                tmp,
                f"""
import json, sys
from pathlib import Path
cwd = Path.cwd()
args = sys.argv[1:]
settings_path = Path(args[args.index("--settings") + 1])
msg = json.loads(sys.stdin.read().strip())
Path({str(observed_path)!r}).write_text(json.dumps({{
    "model": args[args.index("--model") + 1],
    "effort": args[args.index("--effort") + 1],
    "has_schema": "--json-schema" in args,
    "cwd_files": list(p.name for p in cwd.iterdir()),
    "cwd_str": str(cwd),
    "settings": json.loads(settings_path.read_text()),
    "prompt": msg["message"]["content"],
}}))
print(json.dumps({{"event": "result", "result": {{
    "conversation_id": "conv-rephrase",
    "status": "SUCCESS",
    "duration_seconds": 1.2,
    "response": "  Rephrased defensive review prompt.  ",
    "usage": {{"input_tokens": 50, "output_tokens": 15}},
}}}}))
""",
            )
            rewritten = agy.rephrase_refused_prompt(
                str(fake),
                "Inspect trust boundaries and untrusted peer inputs.",
                stage_name="adversarial",
                failure_kind="cyber_refusal",
                error_message="Flagged for possible cybersecurity risk",
                usage=req_usage,
            )
            self.assertEqual(rewritten, "Rephrased defensive review prompt.")
            observed = json.loads(observed_path.read_text())
            self.assertEqual(observed["model"], agy.REPHRASE_MODEL)
            self.assertEqual(observed["effort"], agy.REPHRASE_REASONING_EFFORT)
            self.assertEqual(observed["model"], "gemini-4-neon-medium")
            self.assertEqual(observed["effort"], "medium")
            self.assertFalse(observed["has_schema"])
            self.assertEqual(observed["cwd_files"], [])
            self.assertFalse(Path(observed["cwd_str"]).exists())
            self.assertEqual(observed["settings"]["permissions"]["allow"], [])
            self.assertIn("command(*)", observed["settings"]["permissions"]["deny"])
            self.assertIn("adversarial", observed["prompt"])
            self.assertIn("cyber_refusal", observed["prompt"])
            self.assertIn("Bitcoin Core pull requests", observed["prompt"])
            self.assertIn("NOT doing vulnerability research", observed["prompt"])
            self.assertIn(
                "Inspect trust boundaries and untrusted peer inputs.",
                observed["prompt"],
            )


if __name__ == "__main__":
    unittest.main()
