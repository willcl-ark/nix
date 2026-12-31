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

from ralph import model, usage
from ralph_service import (
    commands,
    config,
    evidence,
    forgejo,
    formal,
    monitor,
    report,
    stats,
    stats_page,
    status,
)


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


def _make_merge(btc, base_sha, head_sha):
    _git(btc, "checkout", "-b", "target", base_sha)
    (btc / "target").write_text("target change")
    _git(btc, "add", ".")
    _git(btc, "commit", "-m", "target")
    base_sha = _git(btc, "rev-parse", "HEAD")
    _git(btc, "merge", "--no-edit", head_sha)
    merge_sha = _git(btc, "rev-parse", "HEAD")
    _git(btc, "update-ref", f"refs/ralph/merges/{merge_sha}", merge_sha)
    _git(btc, "checkout", "main")
    _git(btc, "branch", "-D", "target")
    return base_sha, merge_sha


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
    (repo / "components" / "mempool" / "specs").mkdir(parents=True)
    (repo / "components" / "mempool" / "scope").write_text("linked txmempool.cpp Other\n")
    (repo / "lean" / "leanonly" / "lean").mkdir(parents=True)
    (repo / "lean" / "leanonly" / "scope").write_text("lean txmempool.cpp Foo\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial models")
    return repo


class FormalVerificationTests(unittest.TestCase):
    def test_match_models_matches_tla_and_lean_scopes(self):
        with tempfile.TemporaryDirectory() as tmp:
            fm = _make_formal_repo(tmp)
            self.assertEqual(
                formal.match_models(fm, ["src/txmempool.cpp"]),
                ["components/mempool", "lean/leanonly", "models/mempool"],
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
                merge_sha="1" * 40,
                source_report_id="review-1",
                pr_title="PR 100",
                matched_models=["mempool"],
            )
            j2 = q.enqueue(
                repo_id="core",
                number=100,
                head_sha="a" * 40,
                base_sha="1" * 40,
                merge_sha="2" * 40,
                source_report_id="review-2",
                pr_title="PR 100 v2",
                matched_models=["mempool"],
            )
            j3 = q.enqueue(
                repo_id="core",
                number=200,
                head_sha="c" * 40,
                base_sha="0" * 40,
                merge_sha="3" * 40,
                source_report_id="review-3",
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

    def test_old_pending_jobs_cannot_run_without_a_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "queue.sqlite3"
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript("""
                    CREATE TABLE formal_jobs (
                        id, repo_id, number, head_sha, status, completed_at, error
                    );
                    INSERT INTO formal_jobs(status) VALUES ('pending'), ('complete');
                """)
            formal.FormalQueue(path)
            with closing(sqlite3.connect(path)) as db:
                rows = db.execute(
                    "SELECT status, error FROM formal_jobs ORDER BY rowid"
                ).fetchall()
                self.assertEqual(rows[0][0], "failed")
                self.assertIn("No pinned merge", rows[0][1])
                self.assertEqual(rows[1], ("complete", None))

    def test_pollers_use_the_completed_review_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = formal.FormalQueue(root / "queue.sqlite3")
            queue.set_meta("last_observed_job_id", 0)
            fm = _make_formal_repo(root)
            btc, ancestor, head = _make_bitcoin_repo(root)
            # One added file is already present on the target. Only the
            # target-to-merge diff excludes that part of the PR.
            (btc / "target").write_text("target change")
            _git(btc, "add", ".")
            _git(btc, "commit", "-m", "also on target")
            head = _git(btc, "rev-parse", "HEAD")
            base, merge = _make_merge(btc, ancestor, head)
            checkout = config.repository_state_dir(root, "core") / "checkout"
            checkout.parent.mkdir(parents=True, exist_ok=True)
            btc.rename(checkout)
            result = {
                "schema_version": 1,
                "engine": {"name": "current"},
                "base_sha": base,
                "merge_base": ancestor,
                "head_sha": head,
                "merge_sha": merge,
                "run": {
                    "report_id": f"12-{head}-1-3",
                    "review_id": "pr:core:12:1:3",
                    "repository_id": "core",
                    "status": "completed",
                    "attempt_id": "a",
                    "pr_title": "Canonical title",
                },
                "output": {"schema_version": 2, "data": {"schema_version": 2}},
            }
            ledger = root / "usage.sqlite3"
            usage.Ledger(ledger)
            evidence.save(ledger, "a", result)
            with closing(sqlite3.connect(root / "jobs.sqlite3")) as db, db:
                db.execute(
                    "CREATE TABLE jobs(id, repo_id, number, generation, head, status, review_result)"
                )
                db.execute(
                    "INSERT INTO jobs VALUES(1, 'core', 12, 3, ?, 'complete', ?)",
                    (head, json.dumps(evidence.receipt(result))),
                )
                db.execute(
                    "INSERT INTO jobs VALUES(2, 'core', 13, 1, ?, 'complete', ?)",
                    (head, json.dumps(evidence.receipt(result))),
                )
            with (
                patch.object(
                    formal.queue, "match_models_for_diff", return_value=["mempool"]
                ) as match,
                self.assertLogs(formal.queue.LOGGER, level="WARNING"),
            ):
                (auto,) = formal._poll_completed_reviews(root, queue, "core", fm)
            match.assert_called_once()
            self.assertEqual(
                match.call_args.args[1].strip(),
                _git(checkout, "diff", "-U0", f"{base}..{merge}"),
            )
            store = monitor.NotificationStore(root / "telegram.sqlite3")
            with closing(sqlite3.connect(store.path)) as db, db:
                db.execute(
                    "INSERT INTO formal_requests (id, repo_id, number) "
                    "VALUES (1, 'core', 13), (2, 'core', 12)"
                )
            with self.assertLogs(formal.queue.LOGGER, level="WARNING"):
                (manual,) = formal._poll_manual_requests(root, queue, {}, fm)
            with closing(sqlite3.connect(store.path)) as db:
                self.assertEqual(
                    db.execute(
                        "SELECT processed FROM formal_requests ORDER BY id"
                    ).fetchall(),
                    [(0,), (1,)],
                )
            for job in (auto, manual):
                self.assertEqual(job["source_report_id"], f"12-{head}-1-3")
                self.assertEqual(job["pr_title"], "Canonical title")
                self.assertEqual(job["head_sha"], head)
                self.assertEqual(job["base_sha"], base)
                self.assertEqual(job["merge_sha"], merge)

    def test_run_manifest_executes_pass1_and_pass2_and_writes_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            btc, base_sha, head_sha = _make_bitcoin_repo(root)
            base_sha, merge_sha = _make_merge(btc, base_sha, head_sha)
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
                "assert (Path(os.environ['BITCOIN_CORE']) / 'target').is_file()\n"
                "assert msg['event'] == 'user'\n"
                "assert os.environ['ALLOW_CORE_REV_MISMATCH'] == '1'\n"
                "Path('components/mempool/new.tla').touch()\n"
                "assert os.environ['TLAC_THREADS'] == '4'\n"
                "assert os.environ['NIX_ENFORCE_PURITY'] == '0'\n"
                "assert os.environ['TLAC_BFS_MAX_STATES'] == '50000'\n"
                "assert os.environ['TMPDIR'] not in ('', '/tmp')\n"
                "Path('models/mempool/specs/Mempool.tla').write_text("
                "'---- MODULE Mempool ----\\n\\\\* updated\\n====\\n')\n"
                "out = {\n"
                "  'models_updated': ['mempool'],\n"
                "  'verification_summary': [{'model': 'mempool', 'kind': 'check', "
                "'status': 'failed', 'detail': '1 unexpected mismatch'}],\n"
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
                merge_sha=merge_sha,
                source_report_id="review-id",
                pr_title="Fix mempool",
                matched_models=["mempool"],
            )
            job = queue.claim_next()

            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "job_id": job_id,
                        **job,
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
                            "reason": "Verified reachable on the merge",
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
            with patch.object(
                model, "openai_review", return_value=pass2_response
            ) as audit:
                trace = formal.run_manifest(manifest)

            snapshot = audit.call_args.args[2]
            self.assertEqual(snapshot.diff_base_sha, base_sha)
            self.assertEqual(snapshot.head_sha, merge_sha)
            self.assertEqual(snapshot.pr_head_sha, head_sha)
            self.assertEqual(trace["merge_sha"], merge_sha)
            self.assertEqual(trace["head_sha"], head_sha)
            self.assertEqual(trace["source_report_id"], "review-id")
            self.assertEqual(trace["surviving_findings"][0]["head_line"], 1)
            self.assertEqual(trace["verdict"], "BUGS FOUND")
            self.assertFalse(trace["verification"]["complete"])
            self.assertEqual(trace["verification"]["checked"], ["mempool"])
            self.assertEqual(len(trace["surviving_findings"]), 1)
            self.assertEqual(queue.get(job_id)["matched_models"], ["mempool"])
            with closing(
                sqlite3.connect(state_dir / "formal" / "usage.sqlite3")
            ) as udb:
                stages = [
                    r[0]
                    for r in udb.execute(
                        "SELECT stage FROM requests WHERE review_id = ?",
                        (f"formal:core:36572:{job_id}",),
                    )
                ]
            self.assertIn("formal_pass1", stages)
            self.assertFalse((state_dir / "usage.sqlite3").exists())
            bundle = report_dir / "formal" / f"36572-{head_sha[:12]}-{job_id}"
            self.assertTrue((bundle / "report.html").is_file())
            self.assertTrue((bundle / "trace.json").is_file())
            patch_text = (bundle / "model.patch").read_text(encoding="utf-8")
            self.assertIn("Mempool.tla", patch_text)
            self.assertIn("components/mempool/new.tla", patch_text)
            self.assertIn("+\\* updated", patch_text)
            self.assertTrue((report_dir / "formal" / "index.html").is_file())

    def test_failed_build_keeps_log_private_and_reports_compiler_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            btc, base, head = _make_bitcoin_repo(root)
            base, merge = _make_merge(btc, base, head)
            fm = _make_formal_repo(root)
            (fm / "justfile").write_text("core:\n")
            _git(fm, "add", "justfile")
            _git(fm, "commit", "-qm", "prebuild")
            shell = root / "shell"
            shell.write_text(
                f"#!{sys.executable}\n"
                "import os, sys\n"
                "assert sys.argv[1:] == ['just', 'core']\n"
                "print('private build output', flush=True)\n"
                "print(os.environ['BITCOIN_SRC'] + '/txmempool.h:332:44: "
                "\\x1b[31merror:\\x1b[0m undefined template token=private', flush=True)\n"
                "print('next.cpp:2: error: second failure', flush=True)\n"
                "print('error: recipe core failed on line 17', file=sys.stderr)\n"
                "sys.exit(1)\n"
            )
            shell.chmod(0o700)
            state = root / "state"
            formal_dir = state / "formal"
            (formal_dir / "runs").mkdir(parents=True)
            queue = formal.FormalQueue(formal_dir / "queue.sqlite3")
            job_id = queue.enqueue(
                repo_id="core",
                number=31989,
                pr_title="Test build",
                head_sha=head,
                base_sha=base,
                merge_sha=merge,
                source_report_id="review-id",
                matched_models=["mempool"],
            )
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        **queue.claim_next(),
                        "job_id": job_id,
                        "state_dir": str(state),
                        "report_dir": str(root / "reports"),
                        "formal_repo_url": str(fm),
                        "bitcoin_source_repo": str(btc),
                        "formal_shell": str(shell),
                    }
                )
            )
            with self.assertLogs(level="ERROR"), self.assertRaises(RuntimeError):
                formal.run_manifest(manifest)
            job = queue.get(job_id)
            self.assertEqual(job["status"], "failed")
            self.assertIsNone(job["verdict"])
            self.assertIn(
                "src/txmempool.h:332:44: error: undefined template", job["error"]
            )
            log = formal_dir / "build-logs" / f"{job_id}.log"
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)
            self.assertIn("private build output", log.read_text())
            self.assertIn("recipe core failed", log.read_text())
            self.assertIn("token=private", log.read_text())
            with patch.object(formal.report, "enqueue_telegram_notice") as send:
                formal.report._notify_finished_job(state, job, "")
            message = send.call_args.args[2]
            self.assertIn("Core build failed", message)
            self.assertIn("undefined template", message)
            index = (root / "reports/formal/index.html").read_text()
            for unexpected in (
                "private",
                "second failure",
                str(root),
                "recipe core",
                "\x1b",
            ):
                self.assertNotIn(unexpected, message + index)

    def test_cmake_diagnostic_includes_first_message_without_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "build.log"
            log.write_text(
                "CMake Error at CMakeLists.txt:34 (message):\n"
                "  Could not fetch https://user:pass@example.org/pkg\n"
                "  More details\n"
            )
            self.assertEqual(
                formal.runner._build_diagnostic(log, tmp),
                "CMake Error at CMakeLists.txt:34 (message): "
                "Could not fetch https://[redacted]@example.org/pkg",
            )

    def test_index_separates_findings_and_incomplete_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "run").mkdir()
            (root / "run/trace.json").write_text('{"verification":{"complete":false}}')
            job = {
                "id": 1,
                "number": 2,
                "repo_id": "core",
                "pr_title": "Test",
                "report_relpath": "run/report.html",
                "status": "complete",
            }
            formal.write_formal_index(root, [dict(job, verdict="CLEAN"), job])
            page = (root / "index.html").read_text()
            self.assertIn("Verification incomplete", page)
            self.assertIn("Verdict unavailable", page)
            self.assertEqual(page.count("No surviving findings"), 1)

    def test_formal_infrastructure_failure_is_not_a_finding(self):
        job = {
            "id": 1,
            "repo_id": "core",
            "number": 42,
            "pr_title": "Example",
            "status": "failed",
            "error": "Interrupted by service restart",
        }
        with patch.object(formal.report, "enqueue_telegram_notice") as send:
            formal.report._notify_finished_job(None, job, "")
        self.assertIn("infrastructure", send.call_args.args[2].lower())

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
        merge_sha = "d" * 40
        report_id = f"36149-{head_sha}-7-1"
        initial = forgejo.review_body(
            bot_cfg,
            base_sha,
            head_sha,
            "No issues found.",
            merge_sha=merge_sha,
            report_id=report_id,
            report_url="https://review.fish.foo/traces/36149.html",
        )
        pending_md = formal.render_formal_pending_section(
            bot_cfg, head_sha, base_sha, merge_sha
        )
        with_pending = formal.merge_formal_section(initial, pending_md)
        self.assertTrue(forgejo.comment_matches_head({"body": with_pending}, head_sha))
        self.assertIn("triggered a formal verification round", with_pending)
        self.assertLess(
            with_pending.index(formal.FORMAL_SECTION_END),
            with_pending.index("No issues found."),
        )

        job = {
            "id": 3,
            "repo_id": "core",
            "number": 36149,
            "head_sha": head_sha,
            "base_sha": base_sha,
            "merge_sha": merge_sha,
            "source_report_id": report_id,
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
                    "line": 3825,
                    "head_line": 3824,
                    "reason": "Reachable on the merge.",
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
        self.assertIn(
            "https://review.fish.foo/formal/36149-532ffaa26d05-3/report.html#finding-CS-1",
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
                        repo_entry,
                        "core",
                        36149,
                        head_sha,
                        final_md,
                        merge_sha=merge_sha,
                        source_report_id=report_id,
                    )
                )
            self.assertEqual(len(patched), 1)
            self.assertEqual(patched[0][0], "PATCH")
            self.assertEqual(patched[0][1], "/issues/comments/42")

            # Must not overwrite a comment belonging to a newer review of the same commit.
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
                        repo_entry,
                        "core",
                        36149,
                        head_sha,
                        final_md,
                        merge_sha=merge_sha,
                        source_report_id=f"36149-{head_sha}-8-1",
                    )
                )
            self.assertEqual(patched, [])

            # A different review of the same head must keep its own status.
            reports = Path(tmp) / "reports"
            report.save_report(
                reports,
                36149,
                {
                    "head_sha": head_sha,
                    "base_sha": base_sha,
                    "merge_sha": merge_sha,
                    "content": "No issues found.",
                    "engine": {"name": "current"},
                    "output": {"exports": {"findings": []}},
                    "run": {"status": "completed", "attempt": {}},
                },
                report_id,
            )
            other_id = f"36149-{head_sha}-8-1"
            report.save_report(
                reports,
                36149,
                {"head_sha": head_sha, "base_sha": "a" * 40, "merge_sha": "b" * 40},
                other_id,
            )
            page = reports / "reports" / f"{report_id}.html"
            urls = {
                "report_base_url": "https://review.fish.foo/report",
                "archive_base_url": "https://review.fish.foo/traces",
            }
            repositories = {"core": repo_entry}
            with patch.object(
                formal.report, "update_forgejo_formal_section", return_value=True
            ) as publish:
                formal.report._publish_formal_pending(
                    repositories, job, reports, review_urls=urls
                )
                self.assertIn("Formal verification: In progress", page.read_text())
                formal.report._publish_formal_finished(
                    repositories,
                    {**job, "verdict": "CLEAN"},
                    reports,
                    "https://review.fish.foo/formal",
                    review_urls=urls,
                )
                self.assertIn("Check coverage unavailable", publish.call_args.args[4])
                self.assertNotIn("Models checked", publish.call_args.args[4])
                self.assertNotIn("model.patch", publish.call_args.args[4])
            self.assertNotIn(
                "Formal verification",
                (reports / "reports" / f"{other_id}.html").read_text(),
            )
            self.assertNotIn(
                f"{other_id}.html#formal-verification",
                (reports / "36149" / "index.html").read_text(),
            )
            html_text = page.read_text()
            self.assertNotIn("In progress", html_text)
            self.assertIn(
                "<h2>Formal verification: No surviving findings</h2>", html_text
            )
            self.assertIn('href="#formal-verification"', html_text)
            self.assertIn(
                f'{report_id}.html#formal-verification">No surviving findings</a>',
                (reports / "36149" / "index.html").read_text(),
            )
            self.assertIn(
                f"Target <code>{base_sha[:12]}</code> · merge <code>{merge_sha[:12]}</code>",
                (reports / "36149" / "index.html").read_text(),
            )
            self.assertIn("https://review.fish.foo/traces/36149/", html_text)
            report.save_report(reports, 36149, {}, report_id, refresh=True)
            self.assertIn(
                "Formal verification: No surviving findings", page.read_text()
            )

    def test_baseline_check_alerts_on_drift_dedups_and_notifies_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            btc, _, _ = _make_bitcoin_repo(root)
            fm_src = _make_formal_repo(root)
            commands = {
                "components/mempool": [
                    "bash", "tools/fuzz_tlac.sh", "bfs", "components/mempool"
                ],
                "lean/mempool": ["bash", "lean/mempool/link/fuzz_build.sh"],
                "models/mempool": ["bash", "tools/fuzz_tlac.sh", "bfs", "models/mempool"],
            }
            for model in commands:
                link = fm_src / model / "link"
                link.mkdir(parents=True)
                script = (
                    "fuzz_build.sh" if model.startswith("lean/") else "fuzz_tlac_build.sh"
                )
                (link / script).write_text("#!/bin/sh\nexit 0\n")
            _git(fm_src, "add", ".")
            _git(fm_src, "commit", "-q", "-m", "add link build scripts")

            self.assertEqual(formal.discover_link_models(fm_src), sorted(commands))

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
                if args == ["just", "core"]:
                    return subprocess.CompletedProcess(args, 0, "", "")
                return subprocess.CompletedProcess(
                    args, 1, "", "link.cpp:42: error: no member named Apply\n"
                )

            def pass_all(_shell, args, **_kwargs):
                return subprocess.CompletedProcess(args, 0, "", "")

            with patch.object(formal.baseline, "_run_shell_cmd", side_effect=fail_link):
                res1 = formal.run_baseline_check(
                    state_dir=state_dir,
                    repositories_file=repos_file,
                    formal_repo_url=str(fm_src),
                )
                self.assertFalse(res1["ok"])
                self.assertEqual(sorted(res1["failed_models"]), sorted(commands))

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
            with patch.object(
                formal.baseline, "_run_shell_cmd", side_effect=pass_all
            ) as run:
                res3 = formal.run_baseline_check(
                    state_dir=state_dir,
                    repositories_file=repos_file,
                    formal_repo_url=str(fm_src),
                )
                self.assertTrue(res3["ok"])
                self.assertEqual(res3["models_checked"], 3)
                self.assertEqual(
                    [c.args[1] for c in run.call_args_list[1:]], list(commands.values())
                )
                for call in run.call_args_list[1:]:
                    self.assertEqual(call.kwargs["env"]["ALLOW_CORE_REV_MISMATCH"], "1")
                    self.assertEqual(call.kwargs["env"]["FUZZ_TLAC_BUILD_ONLY"], "1")

            with closing(sqlite3.connect(store.path)) as db:
                notices = [
                    r[0] for r in db.execute("SELECT text FROM outbox ORDER BY rowid")
                ]
            self.assertEqual(len(notices), 2)
            self.assertIn("Formal baseline healthy", notices[1])

    def test_baseline_fails_when_no_harnesses_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            btc, _, _ = _make_bitcoin_repo(root)
            fm_src = _make_formal_repo(root)
            repos_file = root / "repos.json"
            repos_file.write_text(json.dumps({"core": {"origin": str(btc)}}))
            with patch.object(formal.baseline, "_run_shell_cmd") as run:
                run.return_value = subprocess.CompletedProcess([], 0, "", "")
                result = formal.run_baseline_check(
                    state_dir=root / "state",
                    repositories_file=repos_file,
                    formal_repo_url=str(fm_src),
                )
            self.assertFalse(result["ok"])
            self.assertEqual(result["models_checked"], 0)
            self.assertIn("No link harnesses", result["discovery_error"])

    def test_match_models_for_diff_filters_comments_and_unrelated_symbols(self):
        with tempfile.TemporaryDirectory() as tmp:
            fm = _make_formal_repo(tmp)
            comment_only = (
                "diff --git a/src/txmempool.cpp b/src/txmempool.cpp\n"
                "--- a/src/txmempool.cpp\n"
                "+++ b/src/txmempool.cpp\n"
                "@@ -1 +1 @@ void CTxMemPool::Apply()\n"
                "+// harmless comment\n"
            )
            self.assertEqual(formal.match_models_for_diff(fm, comment_only), [])

            unrelated_fn = (
                "diff --git a/src/txmempool.cpp b/src/txmempool.cpp\n"
                "--- a/src/txmempool.cpp\n"
                "+++ b/src/txmempool.cpp\n"
                "@@ -10 +10 @@ void CTxMemPool::Unrelated()\n"
                "+int x = 1;\n"
            )
            self.assertEqual(formal.match_models_for_diff(fm, unrelated_fn), [])

            scoped_fn = (
                "diff --git a/src/txmempool.cpp b/src/txmempool.cpp\n"
                "--- a/src/txmempool.cpp\n"
                "+++ b/src/txmempool.cpp\n"
                "@@ -1 +1 @@ void CTxMemPool::Apply()\n"
                "+return 2;\n"
            )
            self.assertEqual(
                formal.match_models_for_diff(fm, scoped_fn), ["models/mempool"]
            )

    def test_queue_prioritizes_telegram_and_cleanup_sweeps_orphaned_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            formal_dir = Path(tmp) / "formal"
            q = formal.FormalQueue(formal_dir / "queue.sqlite3")
            j_auto = q.enqueue(
                repo_id="core",
                number=101,
                head_sha="a" * 40,
                base_sha="0" * 40,
                merge_sha="4" * 40,
                source_report_id="review-4",
                pr_title="Auto PR",
                matched_models=["mempool"],
                source="auto",
            )
            j_tg = q.enqueue(
                repo_id="core",
                number=102,
                head_sha="b" * 40,
                base_sha="0" * 40,
                merge_sha="5" * 40,
                source_report_id="review-5",
                pr_title="Manual PR",
                matched_models=[],
                source="telegram",
                force=True,
            )
            orphan = formal_dir / "runs" / "formal-99-stale"
            baseline_run = formal_dir / "runs" / "formal-baseline-keep"
            orphan.mkdir(parents=True)
            baseline_run.mkdir(parents=True)

            self.assertEqual(formal.cleanup_orphaned_runs(formal_dir, q), 1)
            self.assertFalse(orphan.exists())
            self.assertTrue(baseline_run.exists())

            claimed = q.claim_next()
            self.assertEqual(claimed["id"], j_tg)
            # Must not sweep while a job is running.
            active_run = formal_dir / "runs" / f"formal-{j_tg}-live"
            active_run.mkdir(parents=True)
            self.assertEqual(formal.cleanup_orphaned_runs(formal_dir, q), 0)
            self.assertTrue(active_run.exists())
            q.complete(j_tg, verdict="CLEAN", report_relpath="102/report.html")
            self.assertEqual(q.claim_next()["id"], j_auto)

    def test_run_manifest_records_usage_and_stats_status_integration(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            formal_dir = state_dir / "formal"
            q = formal.FormalQueue(formal_dir / "queue.sqlite3")
            j1 = q.enqueue(
                repo_id="core",
                number=36149,
                head_sha="532ffaa26d05" + "0" * 28,
                base_sha="1" * 40,
                merge_sha="6" * 40,
                source_report_id="review-6",
                pr_title="Fix nSequenceId",
                matched_models=["chainselect"],
                source="telegram",
            )
            q.claim_next()
            q.complete(
                j1,
                verdict="BUGS FOUND",
                report_relpath="36149-532ffaa26d05-1/report.html",
                matched_models=["chainselect"],
            )
            q.enqueue(
                repo_id="core",
                number=36200,
                head_sha="2" * 40,
                base_sha="1" * 40,
                merge_sha="7" * 40,
                source_report_id="review-7",
                pr_title="Queued PR",
                matched_models=["mempool"],
            )
            (formal_dir / "baseline-status.json").write_text(
                json.dumps({"ok": True, "models_checked": 45}), encoding="utf-8"
            )

            lines = status._formal(state_dir)
            text = "\n".join(lines)
            self.assertIn("Formal verification", text)
            self.assertIn("Queued (1): core#36200", text)
            self.assertIn("1 bugs found", text)
            self.assertIn("Baseline: healthy (45 harnesses)", text)

            self.assertEqual(stats._review_repository("formal:core:36149:1"), "core")
            runs = stats._formal_runs(formal_dir / "queue.sqlite3")
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["models"], ["chainselect"])

            html_page = stats_page._reviews_html(
                {
                    "generated_at": "2026-12-13T17:00:00Z",
                    "reviews": [],
                    "formal_runs": runs,
                },
                "https://git.fish.foo/bitcoin/bitcoin",
                "https://review.fish.foo/report",
                number=36149,
            )
            self.assertIn("Formal verification", html_page)
            self.assertIn(
                "https://review.fish.foo/formal/36149-532ffaa26d05-1/report.html",
                html_page,
            )

    def test_prepare_lean_package_caches_populates_once_and_cleans_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            formal_dir = root / "formal"
            stale = formal_dir / "lean-cache" / "secp256k1-oldhash"
            stale.mkdir(parents=True)
            fm1 = root / "fm1"
            lean1 = fm1 / "lean" / "secp256k1" / "lean"
            lean1.mkdir(parents=True)
            manifest = json.dumps({"packages": [{"name": "mathlib", "rev": "abc"}]})
            (lean1 / "lake-manifest.json").write_text(manifest, encoding="utf-8")
            (lean1 / "lean-toolchain").write_text(
                "leanprover/lean4:v4.36.0\n", encoding="utf-8"
            )

            calls = []

            def fake_cmd(_shell, args, **kwargs):
                calls.append(args)
                return subprocess.CompletedProcess(args, 0, "", "")

            with patch.object(formal.runner, "_run_shell_cmd", side_effect=fake_cmd):
                res1 = formal.prepare_lean_package_caches(formal_dir, fm1)
                self.assertIn("secp256k1", res1)
                self.assertEqual(calls, [["lake", "exe", "cache", "get"]])
                self.assertTrue((lean1 / ".lake" / "packages").is_symlink())
                self.assertFalse(stale.exists())

                # Second worktree reuses warm cache without invoking lake again.
                fm2 = root / "fm2"
                lean2 = fm2 / "lean" / "secp256k1" / "lean"
                lean2.mkdir(parents=True)
                (lean2 / "lake-manifest.json").write_text(manifest, encoding="utf-8")
                (lean2 / "lean-toolchain").write_text(
                    "leanprover/lean4:v4.36.0\n", encoding="utf-8"
                )
                res2 = formal.prepare_lean_package_caches(formal_dir, fm2)
                self.assertEqual(res2, res1)
                self.assertEqual(len(calls), 1)
                self.assertTrue((lean2 / ".lake" / "packages").is_symlink())

    def test_prepare_lean_package_caches_skips_path_only_and_uses_lake_env_for_non_mathlib_git(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            formal_dir = root / "formal"
            fm = root / "fm"
            path_only = fm / "lean" / "args" / "lean"
            path_only.mkdir(parents=True)
            (path_only / "lake-manifest.json").write_text(
                json.dumps(
                    {
                        "packages": [
                            {"type": "path", "name": "common", "dir": "../../common"}
                        ]
                    }
                ),
                encoding="utf-8",
            )
            git_non_mathlib = fm / "lean" / "other" / "lean"
            git_non_mathlib.mkdir(parents=True)
            (git_non_mathlib / "lake-manifest.json").write_text(
                json.dumps(
                    {
                        "packages": [
                            {"type": "path", "name": "common", "dir": "../../common"},
                            {"type": "git", "name": "batteries", "rev": "def"},
                        ]
                    }
                ),
                encoding="utf-8",
            )

            calls = []

            def fake_cmd(_shell, args, **kwargs):
                calls.append((Path(kwargs["cwd"]).parent.name, args))
                return subprocess.CompletedProcess(args, 0, "", "")

            with patch.object(formal.runner, "_run_shell_cmd", side_effect=fake_cmd):
                res = formal.prepare_lean_package_caches(formal_dir, fm)

            self.assertNotIn("args", res)
            self.assertIn("other", res)
            self.assertEqual(calls, [("other", ["lake", "env", "true"])])
            self.assertFalse((path_only / ".lake").exists())
            self.assertTrue((git_non_mathlib / ".lake" / "packages").is_symlink())

    def test_poll_manual_requests_missing_review_queues_notice_without_deadlock(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            store = monitor.NotificationStore(state_dir / "telegram.sqlite3")
            with closing(sqlite3.connect(store.path)) as db, db:
                db.execute(
                    "INSERT INTO formal_requests (id, repo_id, number) VALUES (?, ?, ?)",
                    (1, "core", 99999),
                )
            # Empty jobs DB so PR #99999 has no completed review.
            from ralph_service import jobs

            jobs.JobStore(state_dir / "jobs.sqlite3")
            queue = formal.FormalQueue(state_dir / "formal" / "queue.sqlite3")
            enqueued = formal._poll_manual_requests(state_dir, queue, {}, state_dir)
            self.assertEqual(enqueued, [])
            with closing(sqlite3.connect(store.path)) as db:
                processed = db.execute(
                    "SELECT processed FROM formal_requests"
                ).fetchall()
                notices = [r[0] for r in db.execute("SELECT text FROM outbox")]
            self.assertEqual(processed, [(1,)])
            self.assertEqual(len(notices), 1)
            self.assertIn("core#99999", notices[0])

    def test_reconcile_running_jobs_preserves_live_units_and_cleans_finished_attempts(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            formal_dir = Path(tmp) / "formal"
            queue = formal.FormalQueue(formal_dir / "queue.sqlite3")
            job_id = queue.enqueue(
                repo_id="core",
                number=36149,
                head_sha="a" * 40,
                base_sha="b" * 40,
                merge_sha="8" * 40,
                source_report_id="review-8",
                pr_title="Live formal job",
                matched_models=["chainselect"],
            )
            queue.claim_next()
            instance = f"{job_id}-{'c' * 32}"
            attempt_dir = formal_dir / "attempts" / instance
            attempt_dir.mkdir(parents=True)
            live_run = formal_dir / "runs" / f"formal-{job_id}-live"
            live_run.mkdir(parents=True)

            # Live systemd unit must not be failed or swept.
            with patch.object(formal.job_units, "unit_state", return_value="live"):
                recovered, live = formal.reconcile_running_jobs(
                    formal_dir, queue, use_systemd=True
                )
                self.assertEqual(recovered, [])
                self.assertEqual(live, [job_id])
                self.assertEqual(queue.get(job_id)["status"], "running")
                self.assertEqual(formal.cleanup_orphaned_runs(formal_dir, queue), 0)
                self.assertEqual(
                    formal.cleanup_finished_attempts(
                        formal_dir, queue, use_systemd=True
                    ),
                    0,
                )
                self.assertTrue(live_run.exists())
                self.assertTrue(attempt_dir.exists())

            # Systemd query failure pauses recovery instead of marking live job dead.
            with patch.object(
                formal.job_units, "unit_state", side_effect=RuntimeError("bus down")
            ):
                recovered, live = formal.reconcile_running_jobs(
                    formal_dir, queue, use_systemd=True
                )
                self.assertEqual(recovered, [])
                self.assertEqual(live, [job_id])
                self.assertEqual(queue.get(job_id)["status"], "running")

            # Stopped unit is recovered and its attempt/run directories are cleaned up.
            with patch.object(formal.job_units, "unit_state", return_value="stopped"):
                recovered, live = formal.reconcile_running_jobs(
                    formal_dir, queue, use_systemd=True
                )
                self.assertEqual(recovered, [job_id])
                self.assertEqual(live, [])
                self.assertEqual(queue.get(job_id)["status"], "failed")
                self.assertEqual(formal.cleanup_orphaned_runs(formal_dir, queue), 1)
                self.assertEqual(
                    formal.cleanup_finished_attempts(
                        formal_dir, queue, use_systemd=True
                    ),
                    1,
                )
                self.assertFalse(live_run.exists())
                self.assertFalse(attempt_dir.exists())


if __name__ == "__main__":
    unittest.main()
