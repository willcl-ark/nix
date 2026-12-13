import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ralph import model
from ralph_service import commands, formal, monitor


def _git(repo, *args):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()


def _make_bitcoin_repo(root):
    repo = Path(root) / "bitcoin-src"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src").mkdir()
    (repo / "src" / "txmempool.cpp").write_text("int mempool() { return 1; }\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "src" / "txmempool.cpp").write_text("int mempool() { return 2; }\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "pr change")
    head_sha = _git(repo, "rev-parse", "HEAD")
    return repo, base_sha, head_sha


def _make_formal_repo(root):
    repo = Path(root) / "fm-src"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "models" / "mempool" / "specs").mkdir(parents=True)
    (repo / "models" / "mempool" / "scope").write_text(
        "linked txmempool.cpp CTxMemPool::Apply\n"
    )
    (repo / "models" / "mempool" / "specs" / "Mempool.tla").write_text(
        "---- MODULE Mempool ----\n====\n"
    )
    # Lean-only model without specs/ should be skipped while Lean is disabled.
    (repo / "models" / "leanonly" / "lean").mkdir(parents=True)
    (repo / "models" / "leanonly" / "scope").write_text("lean txmempool.cpp Foo\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial models")
    return repo


class FormalVerificationTests(unittest.TestCase):
    def test_match_models_matches_tla_scope_and_skips_lean_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            fm = _make_formal_repo(tmp)
            self.assertEqual(
                formal.match_models(fm, ["src/txmempool.cpp"]), ["mempool"]
            )
            self.assertEqual(formal.match_models(fm, ["src/unrelated.cpp"]), [])

    def test_queue_enforces_single_worker_and_supersedes_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = formal.FormalQueue(Path(tmp) / "queue.sqlite3")
            j1 = q.enqueue(
                repo_id="core",
                number=100,
                head_sha="a" * 40,
                base_sha="0" * 40,
                pr_title="PR 100",
                matched_models=["mempool"],
            )
            j2 = q.enqueue(
                repo_id="core",
                number=100,
                head_sha="b" * 40,
                base_sha="0" * 40,
                pr_title="PR 100 v2",
                matched_models=["mempool"],
            )
            j3 = q.enqueue(
                repo_id="core",
                number=200,
                head_sha="c" * 40,
                base_sha="0" * 40,
                pr_title="PR 200",
                matched_models=["mempool"],
            )
            self.assertEqual(q.get(j1)["status"], "superseded")
            claimed = q.claim_next()
            self.assertEqual(claimed["id"], j2)
            # Single-worker invariant: cannot claim j3 while j2 is running.
            self.assertIsNone(q.claim_next())
            q.complete(j2, verdict="CLEAN", report_relpath="100/report.html")
            next_job = q.claim_next()
            self.assertEqual(next_job["id"], j3)

    def test_run_manifest_executes_pass1_and_pass2_and_writes_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            btc, base_sha, head_sha = _make_bitcoin_repo(root)
            fm_src = _make_formal_repo(root)
            state_dir = root / "state"
            report_dir = root / "reports"
            (state_dir / "formal" / "runs").mkdir(parents=True)
            key_file = root / "api.key"
            key_file.write_text("test-key\n")

            fake_agy = root / "fake-agy"
            fake_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "msg = json.loads(sys.stdin.read().strip())\n"
                "assert msg['event'] == 'user'\n"
                "assert os.environ['TLAC_THREADS'] == '4'\n"
                "assert os.environ['NIX_ENFORCE_PURITY'] == '0'\n"
                "assert os.environ['TLAC_BFS_MAX_STATES'] == '50000'\n"
                "assert os.environ['TMPDIR'] not in ('', '/tmp')\n"
                "Path('models/mempool/specs/Mempool.tla').write_text("
                "'---- MODULE Mempool ----\\n\\\\* updated\\n====\\n')\n"
                "out = {\n"
                "  'models_updated': ['mempool'],\n"
                "  'verification_summary': [{'model': 'mempool', 'check_all': '1 fail', "
                "'link': '0 mismatches', 'bfs_link': 'crash', 'fuzz_tlac': 'n/a', "
                "'dos': 'n/a', 'notes': 'caught bug'}],\n"
                "  'candidates': [{\n"
                "    'id': 'c1', 'title': 'Return mismatch', 'severity': 'must_fix',\n"
                "    'provenance': 'MODEL-FOUND', 'path': 'src/txmempool.cpp', 'line': 1,\n"
                "    'model': 'mempool', 'trigger': 'call mempool()', 'impact': 'wrong value',\n"
                "    'fix': 'return 1'\n"
                "  }],\n"
                "  'notes': 'done'\n"
                "}\n"
                "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', "
                "'structured_output': out, 'usage': {'input_tokens': 50, 'output_tokens': 10}}}))\n"
            )
            fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IXUSR)

            queue = formal.FormalQueue(state_dir / "formal" / "queue.sqlite3")
            job_id = queue.enqueue(
                repo_id="core",
                number=36572,
                head_sha=head_sha,
                base_sha=base_sha,
                pr_title="Fix mempool",
                matched_models=["mempool"],
            )
            queue.claim_next()

            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "job_id": job_id,
                        "repo_id": "core",
                        "number": 36572,
                        "head_sha": head_sha,
                        "base_sha": base_sha,
                        "pr_title": "Fix mempool",
                        "matched_models": ["mempool"],
                        "state_dir": str(state_dir),
                        "report_dir": str(report_dir),
                        "report_base_url": "https://review.fish.foo/formal",
                        "formal_repo_url": str(fm_src),
                        "bitcoin_source_repo": str(btc),
                        "openai_key_file": str(key_file),
                        "openai_api_base": "http://127.0.0.1:8317/v1",
                        "agy_executable": str(fake_agy),
                        "formal_shell": None,
                    }
                )
            )

            pass2_response = json.dumps(
                {
                    "decisions": [
                        {
                            "candidate_id": "c1",
                            "disposition": "must_fix",
                            "provenance": "MODEL-FOUND",
                            "reason": "Verified reachable on PR head",
                            "path": "src/txmempool.cpp",
                            "line": 1,
                            "trigger": "call mempool()",
                            "impact": "wrong value",
                            "fix": "return 1",
                        }
                    ],
                    "summary": "1 candidate survived hostile audit.",
                }
            )
            with patch.object(model, "openai_review", return_value=pass2_response):
                trace = formal.run_manifest(manifest)

            self.assertEqual(trace["verdict"], "BUGS FOUND")
            self.assertEqual(len(trace["surviving_findings"]), 1)
            bundle = report_dir / "formal" / f"36572-{head_sha[:12]}-{job_id}"
            self.assertTrue((bundle / "report.html").is_file())
            self.assertTrue((bundle / "trace.json").is_file())
            patch_text = (bundle / "model.patch").read_text(encoding="utf-8")
            self.assertIn("Mempool.tla", patch_text)
            self.assertIn("+\\* updated", patch_text)
            self.assertTrue((report_dir / "formal" / "index.html").is_file())

    def test_telegram_formal_command_queues_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = monitor.NotificationStore(Path(tmp) / "telegram.sqlite3")
            bot = {"id": 99, "username": "ralphbot"}
            post = {
                "chat": {"id": -1001, "type": "channel"},
                "text": "/formal core 36572",
            }
            repos = {"core": {"repository": "bitcoin/bitcoin"}}
            with (
                patch.object(
                    commands.telegram,
                    "api_request",
                    side_effect=[
                        [{"update_id": 10, "channel_post": post}],
                        [{"user": {"id": 99}, "can_post_messages": True}],
                    ],
                ),
            ):
                replies = commands.poll_commands(
                    store,
                    "tok",
                    "-1001",
                    bot,
                    tmp,
                    tmp,
                    "https://review.fish.foo/report",
                    repositories=repos,
                )
            self.assertEqual(replies, 1)
            with closing(sqlite3.connect(store.path)) as db:
                rows = db.execute(
                    "SELECT repo_id, number, processed FROM formal_requests"
                ).fetchall()
            self.assertEqual(rows, [("core", 36572, 0)])

    def test_git_auth_env_encodes_token_via_git_config_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            tok = Path(tmp) / "tok"
            tok.write_text("ghp_secret123\n", encoding="utf-8")
            env = formal._git_auth_env(tok)
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
            self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
            self.assertEqual(
                env["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraHeader"
            )
            self.assertTrue(
                env["GIT_CONFIG_VALUE_0"].startswith("AUTHORIZATION: basic ")
            )
            self.assertNotIn("ghp_secret123", env["GIT_CONFIG_VALUE_0"])

    def test_pass1_allows_all_commands_and_surfaces_stderr_on_empty_result(self):
        self.assertEqual(
            formal._FORMAL_AGY_SETTINGS["permissions"]["allow"],
            ["write_file(*)", "command(*)"],
        )
        self.assertEqual(
            formal._FORMAL_AGY_SETTINGS["permissions"]["deny"],
            ["mcp(*)"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fm_wt = root / "fm"
            btc = root / "btc"
            fm_wt.mkdir()
            btc.mkdir()
            fake_agy = root / "fake-agy"
            fake_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "sys.stdin.read()\n"
                "sys.stderr.write('permission check failed: denied\\n')\n"
                "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': ''}}))\n"
            )
            fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IXUSR)
            with self.assertRaises(Exception) as ctx:
                formal.run_pass1_agy(
                    agy_executable=fake_agy,
                    formal_shell=None,
                    fm_worktree=fm_wt,
                    bitcoin_slot=btc,
                    ccache_dir=root / "ccache",
                    tlac_disk_dir=root / "tlac",
                    prompt="test",
                    timeout=30,
                )
            self.assertIn("permission check failed: denied", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
