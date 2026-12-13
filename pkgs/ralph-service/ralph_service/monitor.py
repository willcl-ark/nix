"""Durable Telegram notifications and UTC monitoring summaries."""

import argparse
import json
import logging
import shlex
import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urljoin

from . import commands, config, post_mortem, report, telegram

LOGGER = logging.getLogger(__name__)
LOGIN_MESSAGES = {
    "ok": "login restored\nReviews that failed meanwhile are not retried. "
    "Request them again with /review.",
    "overdue": "login is not refreshing\nLog in to CLIProxyAPI again before its "
    "access token expires and reviews start failing.",
    "failed": "login has failed\nReviews fail until you log in to CLIProxyAPI again.",
}
WEEK = timedelta(days=7)
# A rate taken over the first hours of a window mostly reflects one review burst.
QUOTA_MIN_ELAPSED = timedelta(days=1)


def _readonly(path):
    return sqlite3.connect(f"file:{quote(str(path), safe='/:')}?mode=ro", uri=True)


def migrate_notification_repositories(path, legacy_repo_id="core"):
    """Preserve existing commands as high reviews during the stopped migration."""
    path = Path(path)
    if not path.exists():
        return False
    with closing(sqlite3.connect(path)) as db, db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(review_requests)")}
        if {"repo_id", "profile"} <= columns:
            return False
        db.execute("BEGIN IMMEDIATE")
        db.execute("ALTER TABLE review_requests RENAME TO legacy_review_requests")
        db.execute(
            "CREATE TABLE review_requests (id INTEGER PRIMARY KEY, repo_id TEXT NOT NULL, "
            "number INTEGER NOT NULL, profile TEXT NOT NULL CHECK(profile IN ('default', 'high')), "
            "processed INTEGER NOT NULL DEFAULT 0)"
        )
        repository = "repo_id" if "repo_id" in columns else "?"
        profile = "profile" if "profile" in columns else "'high'"
        db.execute(
            f"INSERT INTO review_requests SELECT id, {repository}, number, {profile}, processed FROM legacy_review_requests",
            () if "repo_id" in columns else (legacy_repo_id,),
        )
        db.execute("DROP TABLE legacy_review_requests")
    return True


class NotificationStore:
    def __init__(self, path):
        self.path = Path(path)
        with closing(self._connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS outbox (
                    key TEXT PRIMARY KEY, text TEXT NOT NULL,
                    sent INTEGER NOT NULL DEFAULT 0,
                    next_attempt REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS observed_jobs (
                    id INTEGER NOT NULL, generation INTEGER NOT NULL,
                    status TEXT NOT NULL, PRIMARY KEY (id, generation)
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER NOT NULL, generation INTEGER NOT NULL,
                    status TEXT NOT NULL, day TEXT NOT NULL,
                    PRIMARY KEY (id, generation, status)
                );
                CREATE TABLE IF NOT EXISTS review_requests (
                    id INTEGER PRIMARY KEY, repo_id TEXT NOT NULL, number INTEGER NOT NULL,
                    profile TEXT NOT NULL CHECK(profile IN ('default', 'high')),
                    processed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS formal_requests (
                    id INTEGER PRIMARY KEY, repo_id TEXT NOT NULL, number INTEGER NOT NULL,
                    processed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
            """)
            if not {"repo_id", "profile"} <= {
                row[1] for row in db.execute("PRAGMA table_info(review_requests)")
            }:
                raise RuntimeError(
                    "notification database needs explicit repository migration"
                )

    def _connect(self):
        return sqlite3.connect(self.path, timeout=30)

    def observe(
        self,
        state_dir,
        report_base_url,
        repositories,
        *,
        archive_base_url,
        report_dir=None,
        now=None,
    ):
        """Observe jobs and enqueue alerts in one transaction, without changing jobs."""
        now = time.time() if now is None else now
        period_day = (datetime.fromtimestamp(now, UTC) - timedelta(hours=21)).date()
        with (
            closing(_readonly(Path(state_dir) / "jobs.sqlite3")) as jobs,
            closing(self._connect()) as db,
            db,
        ):
            # Results total gigabytes; read only those of newly completed jobs.
            rows = jobs.execute(
                "SELECT id, generation, number, status, review_result IS NOT NULL, "
                "head, repo_id FROM jobs ORDER BY id"
            ).fetchall()
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT value FROM metadata WHERE key = 'period_day'"
            ).fetchone()
            failed = []
            for job_id, generation, number, status, has_result, head, repo_id in rows:
                if repo_id not in repositories:
                    continue
                repository = repositories[repo_id]
                repository_url = repository["repository_url"]
                old = db.execute(
                    "SELECT status FROM observed_jobs WHERE id = ? AND generation = ?",
                    (job_id, generation),
                ).fetchone()
                if (
                    previous
                    and (old is None or old[0] != status)
                    and (status == "failed" or (status == "complete" and has_result))
                ):
                    if status == "complete":
                        row = jobs.execute(
                            "SELECT review_result FROM jobs WHERE id = ? "
                            "AND generation = ? AND status = ? "
                            "AND review_result IS NOT NULL",
                            (job_id, generation, status),
                        ).fetchone()
                        if row is None:
                            # It changed since the listing; observe it next scan.
                            continue
                    db.execute(
                        "INSERT OR IGNORE INTO events VALUES (?, ?, ?, ?)",
                        (job_id, generation, status, str(period_day)),
                    )
                    if status == "failed":
                        failed.append(
                            (job_id, generation, number, repo_id, repository_url)
                        )
                    else:
                        result = json.loads(row[0])
                        if not result.get("run", {}).get("report_url"):
                            try:
                                filename = report.save_report(
                                    report_dir,
                                    number,
                                    result,
                                    f"{number}-{head}-{job_id}-{generation}",
                                    repository_id=repo_id,
                                    repository=repository["repository"],
                                    repository_url=repository_url,
                                    github_repository=repository.get(
                                        "github_repository"
                                    ),
                                    report_base_url=report_base_url,
                                    archive_base_url=archive_base_url,
                                )
                            except (OSError, ValueError, TypeError):
                                LOGGER.warning(
                                    "Telegram review report unavailable; will retry"
                                )
                                continue
                            result.setdefault("run", {})["report_url"] = (
                                report_base_url.rstrip("/") + "/" + filename
                            )
                        db.execute(
                            "INSERT OR IGNORE INTO outbox (key, text) VALUES (?, ?)",
                            (
                                f"review:{job_id}:{generation}",
                                telegram.review_message(
                                    repository_url,
                                    number,
                                    result,
                                    repository_id=repo_id,
                                ),
                            ),
                        )
                db.execute(
                    "INSERT OR REPLACE INTO observed_jobs VALUES (?, ?, ?)",
                    (job_id, generation, status),
                )
            if failed:
                key = "failures:" + ",".join(f"{j}:{g}" for j, g, *_ in failed)
                db.execute(
                    "INSERT OR IGNORE INTO outbox (key, text) VALUES (?, ?)",
                    (key, _failure_message(failed)),
                )
            if previous and previous[0] < str(period_day):
                completed_day = period_day - timedelta(days=1)
                counts = dict(
                    db.execute(
                        "SELECT status, count(*) FROM events WHERE day = ? GROUP BY status",
                        (str(completed_day),),
                    )
                )
                pending = sum(row[3] in {"pending", "retry"} for row in rows)
                running = sum(row[3] == "running" for row in rows)
                text = (
                    f"Ralph daily digest, all repositories: {completed_day} 21:00 to {period_day} 21:00 UTC\n"
                    f"Reviews completed: {counts.get('complete', 0)}\n"
                    f"Terminal failures: {counts.get('failed', 0)}\n"
                    f"Queue now: {pending} pending, {running} running\n"
                    "Counts use the period when this monitor observed completion.\n"
                    + _daily_usage(Path(state_dir), completed_day)
                )
                text += "\n" + _stage_losses(report_dir, now)
                if report_base_url:
                    text += "\nReports: " + report_base_url.rstrip("/")
                db.execute(
                    "INSERT OR IGNORE INTO outbox (key, text) VALUES (?, ?)",
                    (f"digest:{completed_day}", telegram.truncate_message(text)),
                )
            db.execute(
                "INSERT OR REPLACE INTO metadata VALUES ('period_day', ?)",
                (str(period_day),),
            )

    def observe_feedback(self, state_dir, *, now=None):
        """Remind maintainers once per UTC calendar week when feedback is pending."""
        path = Path(state_dir) / "feedback.sqlite3"
        if not path.exists():
            return
        with closing(_readonly(path)) as feedback:
            pending = feedback.execute(
                "SELECT count(*) FROM feedback WHERE reviewed_at IS NULL"
            ).fetchone()[0]
        if not pending:
            return
        now = time.time() if now is None else now
        year, week, _ = datetime.fromtimestamp(now, UTC).isocalendar()
        text = (
            "Ralph weekly feedback reminder\n"
            f"Unreviewed feedback entries: {pending}\n"
            "Triage on the service host:\n"
            f"ralph-feedback --state-dir {shlex.quote(str(state_dir))} list\n"
            "Explanations are private; inspect them locally."
        )
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO outbox (key, text) VALUES (?, ?)",
                (f"feedback:{year}-W{week:02}", text),
            )

    def observe_lessons(self, state_dir, *, now=None):
        """Post each pending lesson, and remind weekly until decided."""
        path = Path(state_dir) / post_mortem.DIRECTORY / post_mortem.DATABASE
        if not path.exists():
            return
        now = time.time() if now is None else now
        with closing(_readonly(path)) as saved:
            saved.row_factory = sqlite3.Row
            lessons = saved.execute(
                "SELECT * FROM lessons WHERE status = 'pending' ORDER BY id"
            ).fetchall()
            messages = []
            for lesson in lessons:
                cases = [
                    case
                    for case_id in json.loads(lesson["case_ids"])[:4]
                    for case in saved.execute(
                        "SELECT id, point, url FROM cases WHERE id = ?", (case_id,)
                    )
                ]
                messages.append(
                    (
                        f"lesson:{lesson['id']}",
                        post_mortem.lesson_message(lesson, cases),
                    )
                )
            # A lesson sent in the last week needs no separate reminder.
            waiting = [
                str(lesson["id"])
                for lesson in lessons
                if now - lesson["created_at"] >= post_mortem.WEEK
            ]
            run = saved.execute(
                "SELECT id, summary FROM runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if waiting:
            year, week, _ = datetime.fromtimestamp(now, UTC).isocalendar()
            messages.append(
                (
                    f"lesson-reminder:{year}-W{week:02}",
                    "Ralph lessons awaiting your decision: "
                    + ", ".join(waiting)
                    + "\n/lessons lists them; /approve <lesson> or /reject <lesson> [reason] "
                    "decides, /veto <case> removes evidence.",
                )
            )
        if run:
            summary = json.loads(run["summary"])
            cases = summary.pop("cases", [])
            text = "Ralph post-mortem\n" + "\n".join(
                f"{name.replace('_', ' ')}: {value}" for name, value in summary.items()
            )
            if cases:
                text += "\nConfirmed cases (/veto <case> removes one):\n"
                text += "\n".join(cases)
            messages.append((f"post-mortem:{run['id']}", text))
        with closing(self._connect()) as db, db:
            db.executemany(
                "INSERT OR IGNORE INTO outbox (key, text) VALUES (?, ?)",
                [(key, telegram.truncate_message(text)) for key, text in messages],
            )

    def observe_health(self, report_dir, archive_base_url, *, now=None):
        """Enqueue incident transitions from fresh stats without rescanning traces."""
        now = time.time() if now is None else now
        health = _fresh_health(report_dir, now)
        if health is None:
            return
        groups = health["groups"]
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for group in groups:
                key = "health:" + group["key"]
                previous = db.execute(
                    "SELECT value FROM metadata WHERE key = ?", (key,)
                ).fetchone()
                incident = json.loads(previous[0]) if previous else None
                runs = group["runs"]
                if not runs:
                    continue
                if incident and incident["active"]:
                    fresh = [
                        run for run in runs if run["timestamp"] > incident["since"]
                    ]
                    if len(fresh) < 3 or any(run["reasons"] for run in fresh[:3]):
                        continue
                    incident["active"] = False
                    transition = "recovered"
                    detail = "Three fresh consecutive runs returned usable results."
                elif group["alert"]:
                    incident = {
                        "active": True,
                        "since": runs[0]["timestamp"],
                        "id": runs[0]["id"],
                    }
                    transition = "alert"
                    detail = (
                        f"{group['affected']}/5 recent runs affected within 24 hours.\n"
                    )
                    detail += ", ".join(
                        f"{reason}: {count}"
                        for reason, count in group["reasons"].items()
                    )
                else:
                    continue
                text = (
                    f"Ralph review health {transition}: {group['repository_id']} / "
                    f"{group['stage']} / {group['model']}\n{detail}"
                )
                for run in [run for run in runs if run["reasons"]][:2]:
                    name = run.get("archive_name")
                    if name:
                        text += (
                            "\nExample: "
                            + archive_base_url.rstrip("/")
                            + "/"
                            + quote(name, safe="")
                        )
                text += "\nHealth: " + urljoin(
                    archive_base_url.rstrip("/"), "stats/health/"
                )
                db.execute(
                    "INSERT OR IGNORE INTO outbox (key, text) VALUES (?, ?)",
                    (
                        f"{key}:{incident['id']}:{transition}",
                        telegram.truncate_message(text),
                    ),
                )
                db.execute(
                    "INSERT OR REPLACE INTO metadata VALUES (?, ?)",
                    (key, json.dumps(incident)),
                )

    def observe_logins(self, report_dir, *, now=None):
        """Enqueue subscription login transitions from fresh stats."""
        now = time.time() if now is None else now
        summary = _fresh_stats(report_dir, now)
        if summary is None:
            return
        severity = list(LOGIN_MESSAGES)
        logins = {}
        for account in summary.get("subscriptions", {}).get("accounts", []):
            provider, login = account["provider"], account.get("login")
            if login in LOGIN_MESSAGES:
                logins[provider] = max(
                    logins.get(provider, "ok"), login, key=severity.index
                )
        with closing(self._connect()) as db, db:
            for provider, login in logins.items():
                key = "login:" + provider
                row = db.execute(
                    "SELECT value FROM metadata WHERE key = ?", (key,)
                ).fetchone()
                previous = row[0] if row else "ok"
                # A proxy restart forgets a failure until its next refresh attempt.
                if login == previous or (previous, login) == ("failed", "overdue"):
                    continue
                db.execute(
                    "INSERT OR IGNORE INTO outbox (key, text) VALUES (?, ?)",
                    (
                        f"{key}:{login}:{summary['generated_at']}",
                        f"Ralph: {provider.title()} {LOGIN_MESSAGES[login]}",
                    ),
                )
                db.execute(
                    "INSERT OR REPLACE INTO metadata VALUES (?, ?)", (key, login)
                )

    def observe_quotas(self, report_dir, *, now=None):
        """Warn once per weekly window whose average rate exhausts it before reset."""
        now = time.time() if now is None else now
        summary = _fresh_stats(report_dir, now)
        if summary is None:
            return
        with closing(self._connect()) as db, db:
            for account in summary.get("subscriptions", {}).get("accounts", []):
                for window in account.get("windows", []):
                    exhausted = _quota_exhaustion(account, window)
                    # A stale observation can project a time that has already passed.
                    if exhausted is None or exhausted.timestamp() <= now:
                        continue
                    reset = datetime.fromisoformat(window["resets_at"])
                    hours = (reset - exhausted) / timedelta(hours=1)
                    db.execute(
                        "INSERT OR IGNORE INTO outbox (key, text) VALUES (?, ?)",
                        (
                            f"quota:{account['provider']}:{window['name']}:"
                            f"{window['resets_at']}",
                            f"Ralph: {account['provider'].title()} {window['name']} "
                            "quota will run out before it resets\n"
                            f"{window['used_percent']:.0f}% used. At this window's "
                            f"average rate it runs out around "
                            f"{exhausted:%a %H:%M} UTC, {hours:.0f} hours before "
                            f"the reset at {reset:%a %H:%M} UTC.",
                        ),
                    )

    def deliver(self, token, chat_id, *, now=None, commands_only=False):
        """Prioritize command replies while honoring backoff across all messages."""
        now = time.time() if now is None else now
        with closing(self._connect()) as db:
            backoff = db.execute(
                "SELECT max(next_attempt) FROM outbox WHERE sent = 0"
            ).fetchone()[0]
            if backoff is not None and backoff > now:
                return
            row = db.execute(
                "SELECT key, text FROM outbox WHERE sent = 0 "
                "AND (? = 0 OR key LIKE 'command:%') "
                "ORDER BY (key LIKE 'command:%') DESC, rowid LIMIT 1",
                (commands_only,),
            ).fetchone()
        if row is None:
            return
        try:
            telegram.send_message(token, chat_id, row[1])
        except telegram.TelegramError as exc:
            # Exception strings from HTTP clients may contain the bot token URL.
            LOGGER.warning("Telegram delivery failed; notification remains queued")
            delay = getattr(exc, "retry_after", 60)
            if not isinstance(delay, (int, float)) or delay < 1:
                delay = 60
            with closing(self._connect()) as db, db:
                db.execute(
                    "UPDATE outbox SET next_attempt = ? WHERE key = ?",
                    (now + max(60, delay), row[0]),
                )
        else:
            with closing(self._connect()) as db, db:
                db.execute("UPDATE outbox SET sent = 1 WHERE key = ?", (row[0],))


def _fresh_stats(report_dir, now):
    """Read saved statistics, or None when missing or over ten minutes old."""
    try:
        summary = json.loads((Path(report_dir) / "stats/stats.json").read_text())
        generated = datetime.fromisoformat(summary["generated_at"]).timestamp()
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return summary if 0 <= now - generated <= 600 else None


def _quota_exhaustion(account, window):
    """Return when a weekly window runs out at its average rate, if before reset."""
    try:
        observed = datetime.fromisoformat(account["observed_at"])
        reset = datetime.fromisoformat(window["resets_at"])
        used = float(window["used_percent"])
    except (KeyError, TypeError, ValueError):
        return None
    if window.get("window_seconds") != WEEK.total_seconds() or used <= 0:
        return None
    elapsed = observed - (reset - WEEK)
    if elapsed < QUOTA_MIN_ELAPSED:
        return None
    exhausted = observed + elapsed * (100 - used) / used
    return exhausted if exhausted < reset else None


def _fresh_health(report_dir, now):
    summary = _fresh_stats(report_dir, now)
    try:
        health = summary["health"]
        return health if isinstance(health["groups"], list) else None
    except (KeyError, TypeError):
        return None


def _stage_losses(report_dir, now):
    health = _fresh_health(report_dir, now)
    if health is None or "stage_losses" not in health:
        return "Stage results lost: unknown"
    lost = [stage for stage in health["stage_losses"] if stage["lost"]]
    total = sum(stage["runs"] for stage in health["stage_losses"])
    text = f"Stage results lost: {sum(stage['lost'] for stage in lost)} of {total}"
    if lost:
        text += (
            " ("
            + ", ".join(
                f"{stage['stage']} {stage['lost']}/{stage['runs']}" for stage in lost
            )
            + ")"
        )
    return text


def _failure_message(failed):
    text = f"Ralph: {len(failed)} terminal review failure(s)\n"
    for index, (_, _, number, repo_id, repository_url) in enumerate(failed):
        line = (
            f"\n{repo_id}#{number}: {config.pull_request_url(repository_url, number)}"
        )
        remainder = f"\n…and {len(failed) - index} more."
        if telegram.message_length(text + line + remainder) > 4096:
            return text + remainder
        text += line
    return text


def _daily_usage(state_dir, day):
    from .status import recorded_usage

    end = datetime.combine(day, datetime.min.time(), UTC) + timedelta(days=1, hours=21)
    return "\n".join(recorded_usage(state_dir, end, include_month=False))


def run_monitor(
    state_dir,
    report_dir,
    report_base_url,
    repositories,
    token,
    chat_id,
    stop_event=None,
    *,
    archive_base_url,
):
    """Observe reviews and poll commands independently of the review daemon."""
    stop_event = stop_event or threading.Event()
    store = None
    bot = None
    next_scan = 0
    while not stop_event.is_set():
        if store is None:
            try:
                store = NotificationStore(Path(state_dir) / "telegram.sqlite3")
            except (OSError, sqlite3.Error):
                LOGGER.warning("Telegram notification state unavailable; will retry")
                stop_event.wait(30)
                continue
        if time.monotonic() >= next_scan:
            try:
                store.observe(
                    state_dir,
                    report_base_url,
                    repositories,
                    report_dir=report_dir,
                    archive_base_url=archive_base_url,
                )
            except (OSError, sqlite3.Error):
                LOGGER.warning("Telegram monitor could not read state; will retry")
            try:
                store.observe_feedback(state_dir)
            except (OSError, sqlite3.Error):
                LOGGER.warning("Telegram feedback state unavailable; will retry")
            try:
                store.observe_lessons(state_dir)
            except (OSError, sqlite3.Error):
                LOGGER.warning("Telegram lesson state unavailable; will retry")
            try:
                store.observe_logins(report_dir)
                store.observe_quotas(report_dir)
                store.observe_health(report_dir, archive_base_url)
                store.deliver(token, chat_id)
            except (OSError, sqlite3.Error):
                LOGGER.warning("Telegram notification state unavailable; will retry")
            next_scan = time.monotonic() + 30
        try:
            if bot is None:
                bot = telegram.api_request(token, "getMe", {})
            replies = commands.poll_commands(
                store,
                token,
                chat_id,
                bot,
                state_dir,
                report_dir,
                report_base_url,
                timeout=max(1, min(20, int(next_scan - time.monotonic()))),
                repositories=repositories,
            )
            for _ in range(replies):
                store.deliver(token, chat_id, commands_only=True)
        except telegram.TelegramError as exc:
            LOGGER.warning("Telegram command polling failed; will retry")
            delay = exc.retry_after
            stop_event.wait(
                delay if isinstance(delay, (int, float)) and delay > 0 else 60
            )
        except (OSError, sqlite3.Error):
            LOGGER.warning("Telegram command state unavailable; will retry")
            stop_event.wait(5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--report-dir", type=Path, required=True)
    parser.add_argument("--report-base-url", required=True)
    parser.add_argument("--archive-base-url", required=True)
    parser.add_argument("--repositories", type=Path, required=True)
    parser.add_argument("--telegram-token-file", type=Path, required=True)
    parser.add_argument("--telegram-chat-id", required=True)
    args = parser.parse_args()
    try:
        token = args.telegram_token_file.read_text().strip()
    except (OSError, UnicodeError):
        parser.error("could not read Telegram token file")
    if not token or not args.telegram_chat_id.strip():
        parser.error("Telegram token and chat ID must not be empty")
    args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    run_monitor(
        args.state_dir,
        args.report_dir,
        args.report_base_url.rstrip("/"),
        config.load_repositories(args.repositories),
        token,
        args.telegram_chat_id,
        archive_base_url=args.archive_base_url.rstrip("/"),
    )
