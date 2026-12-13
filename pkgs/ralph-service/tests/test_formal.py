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
from ralph_service import commands, config, forgejo, formal, monitor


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
            self.assertEqual(queue.get(job_id)["matched_models"], ["mempool"])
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

    def test_merge_and_update_forgejo_formal_section_lifecycle(self):
        bot_cfg = config.BotConfig(
            origin="http://127.0.0.1:3000/bitcoin/bitcoin.git",
            repository="bitcoin/bitcoin",
            forgejo_api="http://127.0.0.1:3000/api/v1/repos/bitcoin/bitcoin",
            repository_url="https://git.fish.foo/bitcoin/bitcoin",
            github_repository="bitcoin/bitcoin",
            comment_marker="<!-- forgejo-review-bot:bitcoin/bitcoin -->",
        )
        head_sha = "532ffaa26d0557c149d7efee544f163fdcf84006"
        base_sha = "f739c7876b81aaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        initial = forgejo.review_body(
            bot_cfg,
            base_sha,
            head_sha,
            "No issues found.",
            source_base_sha=base_sha,
            report_url="https://review.fish.foo/traces/36149.html",
        )
        pending_md = formal.render_formal_pending_section(bot_cfg, head_sha)
        with_pending = formal.merge_formal_section(initial, pending_md)
        self.assertTrue(forgejo.comment_matches_head({"body": with_pending}, head_sha))
        self.assertIn("triggered a formal verification round", with_pending)
        self.assertLess(
            with_pending.index(formal.FORMAL_SECTION_END),
            with_pending.index("Reviewed:"),
        )

        job = {
            "id": 3,
            "repo_id": "core",
            "number": 36149,
            "head_sha": head_sha,
            "matched_models": ["chainselect"],
            "status": "complete",
            "verdict": "BUGS FOUND",
            "report_relpath": "36149-532ffaa26d05-3/report.html",
        }
        trace_data = {
            "pass1": {
                "output": {
                    "candidates": [{"id": "CS-1", "title": "nSequenceId renumbering"}]
                }
            },
            "surviving_findings": [
                {
                    "candidate_id": "CS-1",
                    "disposition": "should_fix",
                    "provenance": "MODEL-FOUND",
                    "path": "src/validation.cpp",
                    "line": 3824,
                    "reason": "Reachable on PR head.",
                    "trigger": "Re-receive pruned block",
                    "fix": "Guard nSequenceId assignment",
                }
            ],
        }
        final_md = formal.render_formal_completed_section(
            bot_cfg,
            job,
            trace_data=trace_data,
            report_base_url="https://review.fish.foo/formal",
            has_patch=True,
        )
        with_final = formal.merge_formal_section(with_pending, final_md)
        self.assertNotIn("triggered a formal verification round", with_final)
        self.assertIn("### Formal verification (TLA+): Bugs found", with_final)
        self.assertIn(
            f"https://github.com/bitcoin/bitcoin/blob/{head_sha}/src/validation.cpp#L3824",
            with_final,
        )
        self.assertIn(
            "https://review.fish.foo/formal/36149-532ffaa26d05-3/model.patch",
            with_final,
        )
        self.assertEqual(with_final.count(formal.FORMAL_SECTION_START), 1)
        self.assertEqual(with_final.count("\n---\n"), 2)

        with tempfile.TemporaryDirectory() as tmp:
            tok = Path(tmp) / "tok"
            tok.write_text("secret-token\n", encoding="utf-8")
            repo_entry = {
                "origin": bot_cfg.origin,
                "repository": bot_cfg.repository,
                "forgejo_api": bot_cfg.forgejo_api,
                "repository_url": bot_cfg.repository_url,
                "github_repository": bot_cfg.github_repository,
                "comment_marker": bot_cfg.comment_marker,
                "forgejo_token_file": str(tok),
                "bot_login": "ralph",
            }
            patched = []

            def fake_request(_cfg, _tok, path, method="GET", payload=None):
                patched.append((method, path, payload))
                return {"id": 42}

            with (
                patch.object(
                    forgejo,
                    "find_comment",
                    return_value={"id": 42, "body": with_pending},
                ),
                patch.object(forgejo, "forgejo_request", side_effect=fake_request),
            ):
                self.assertTrue(
                    formal.update_forgejo_formal_section(
                        repo_entry, "core", 36149, head_sha, final_md
                    )
                )
            self.assertEqual(len(patched), 1)
            self.assertEqual(patched[0][0], "PATCH")
            self.assertEqual(patched[0][1], "/issues/comments/42")

            # Must not overwrite a comment belonging to a newer commit.
            patched.clear()
            with (
                patch.object(
                    forgejo,
                    "find_comment",
                    return_value={"id": 42, "body": with_pending},
                ),
                patch.object(forgejo, "forgejo_request", side_effect=fake_request),
            ):
                self.assertFalse(
                    formal.update_forgejo_formal_section(
                        repo_entry, "core", 36149, "0" * 40, final_md
                    )
                )
            self.assertEqual(patched, [])

    def test_baseline_check_alerts_on_drift_dedups_and_notifies_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            btc, _, _ = _make_bitcoin_repo(root)
            fm_src = _make_formal_repo(root)
            # Add two link build scripts: one normal TLA+ model, one IPC-only model.
            (fm_src / "models" / "mempool" / "link").mkdir(parents=True)
            (fm_src / "models" / "mempool" / "link" / "build.sh").write_text(
                "#!/bin/sh\nexit 0\n"
            )
            (fm_src / "models" / "libmultiprocess" / "specs").mkdir(parents=True)
            (fm_src / "models" / "libmultiprocess" / "link").mkdir(parents=True)
            (fm_src / "models" / "libmultiprocess" / "link" / "build.sh").write_text(
                "#!/bin/sh\necho $SCHED_BUILD\n"
            )
            (fm_src / "tools" / "dos").mkdir(parents=True)
            (fm_src / "tools" / "dos" / "check_manifest.py").write_text("# stub\n")
            _git(fm_src, "add", ".")
            _git(fm_src, "commit", "-q", "-m", "add link build scripts")

            self.assertEqual(formal.discover_link_models(fm_src), ["mempool"])

            state_dir = root / "state"
            state_dir.mkdir()
            store = monitor.NotificationStore(state_dir / "telegram.sqlite3")
            repos_file = root / "repos.json"
            repos_file.write_text(
                json.dumps(
                    {
                        "core": {
                            "origin": str(btc),
                            "repository": "bitcoin/bitcoin",
                            "forgejo_api": "http://127.0.0.1:3000/api/v1/repos/bitcoin/bitcoin",
                        }
                    }
                )
            )

            def fail_link(_shell, args, **_kwargs):
                if args == ["just", "core"] or args == ["just", "dos-manifest"]:
                    return subprocess.CompletedProcess(args, 0, "", "")
                return subprocess.CompletedProcess(
                    args, 1, "", "link.cpp:42: error: no member named Apply\n"
                )

            def pass_all(_shell, args, **_kwargs):
                return subprocess.CompletedProcess(args, 0, "", "")

            with patch.object(formal, "_run_shell_cmd", side_effect=fail_link):
                res1 = formal.run_baseline_check(
                    state_dir=state_dir,
                    repositories_file=repos_file,
                    formal_repo_url=str(fm_src),
                )
                self.assertFalse(res1["ok"])
                self.assertIn("mempool", res1["failed_models"])

                # Same breakage immediately repeated should not spam Telegram.
                res2 = formal.run_baseline_check(
                    state_dir=state_dir,
                    repositories_file=repos_file,
                    formal_repo_url=str(fm_src),
                )
                self.assertFalse(res2["ok"])

            with closing(sqlite3.connect(store.path)) as db:
                notices = [
                    r[0] for r in db.execute("SELECT text FROM outbox ORDER BY rowid")
                ]
            self.assertEqual(len(notices), 1)
            self.assertIn("Formal baseline drift detected", notices[0])
            self.assertIn("mempool", notices[0])

            # Recovery sends one healthy notice.
            with patch.object(formal, "_run_shell_cmd", side_effect=pass_all):
                res3 = formal.run_baseline_check(
                    state_dir=state_dir,
                    repositories_file=repos_file,
                    formal_repo_url=str(fm_src),
                )
                self.assertTrue(res3["ok"])

            with closing(sqlite3.connect(store.path)) as db:
                notices = [
                    r[0] for r in db.execute("SELECT text FROM outbox ORDER BY rowid")
                ]
            self.assertEqual(len(notices), 2)
            self.assertIn("Formal baseline healthy", notices[1])


if __name__ == "__main__":
    unittest.main()
