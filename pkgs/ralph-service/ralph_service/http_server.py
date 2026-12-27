"""HTTP server for webhooks, PR status badges, and finding feedback."""

from http.server import BaseHTTPRequestHandler
import json
import logging
from pathlib import Path
import re
import sqlite3
import urllib.parse

from ralph import trace as core_trace

from . import badge, evidence, finding_feedback


def _safe_log_value(value):
    return "".join(char for char in value if char.isprintable())[:200] or "-"


def _webhook_headers(headers, provider):
    """Select the event and signature headers for the configured forge provider."""
    if provider == "github":
        return (
            headers.get("X-GitHub-Event"),
            headers.get("X-Hub-Signature-256"),
        )
    return (
        headers.get("X-Forgejo-Event"),
        headers.get("X-Forgejo-Signature"),
    )


def _serve_badge(handler, jobs, bot_config, pr_number):
    try:
        result = jobs.latest_completed_result(pr_number)
    except (sqlite3.Error, evidence.EvidenceError):
        logging.error("Could not read review badge status")
        handler.send_error(503)
        return
    debug = core_trace.current_diagnostics(result) if result else {}
    if result is not None and core_trace.unresolved_memory(result):
        image = badge.ORANGE
    elif result is None or debug.get("skip") or "decisions" not in debug:
        image = badge.GREY
    elif any(
        decision.get("disposition") == "publish"
        for decision in debug.get("decisions", [])
    ) or core_trace.published_concept_concern(debug):
        image = badge.ORANGE
    else:
        image = badge.GREY
    handler.send_response(200)
    handler.send_header("Content-Type", "image/png")
    handler.send_header("Content-Length", str(len(image)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(image)


def _handle_webhook(handler, repo_id, ctx, scoped_jobs, body, *, payload=None):
    from . import service

    bot_config = ctx["bot"]
    provider = getattr(bot_config, "provider", "forgejo")
    event_name, signature = _webhook_headers(handler.headers, provider)
    if not service.valid_signature(body, signature, ctx["secret"]):
        handler.send_error(401)
        return
    try:
        parsed_payload = json.loads(body) if payload is None else payload
        job = service.parse_event(bot_config, event_name, parsed_payload)
    except (ValueError, TypeError, AttributeError):
        handler.send_error(400)
        return
    if job:
        number, base_ref, head_sha, action, force = job
        engine_identity = (
            ctx["engine"].identity
            if ctx.get("engine") is not None
            else ctx.get("engine_identity")
        )
        try:
            accepted = scoped_jobs.reconcile_hint(
                number,
                base_ref,
                action,
                force,
                engine_identity=engine_identity,
            )
        except Exception:
            logging.exception("Could not persist webhook job for PR %d", number)
            handler.send_error(503)
            return
        logging.debug(
            "review hint repo=%s pr=%d action=%s head=%s force=%s accepted=%s",
            bot_config.repository,
            number,
            action,
            service.short_sha(head_sha),
            force,
            accepted,
        )
    handler.send_response(202)
    handler.end_headers()


def make_handler(contexts, jobs):
    """Build the multi-repository coordinator HTTP handler."""
    from . import service

    feedback = finding_feedback.FeedbackStore(
        Path(jobs.path).with_name("feedback.sqlite3")
    )
    badge_patterns = [
        (
            repo_id,
            ctx["bot"],
            re.compile(
                rf"/assets/{re.escape(ctx['bot'].repository)}/([1-9][0-9]{{0,18}})\.png"
            ),
        )
        for repo_id, ctx in contexts.items()
    ]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if finding_feedback.handle_request(self, contexts, feedback):
                return
            request_path = urllib.parse.urlsplit(self.path).path
            for repo_id, bot_config, pattern in badge_patterns:
                match = pattern.fullmatch(request_path)
                if match is not None and int(match[1]) <= 2**63 - 1:
                    _serve_badge(
                        self, jobs.for_repository(repo_id), bot_config, int(match[1])
                    )
                    return
            self.send_error(404)

        def do_POST(self):
            if finding_feedback.handle_request(self, contexts, feedback):
                return
            request_path = urllib.parse.urlsplit(self.path).path
            if request_path not in {
                "/webhooks/forgejo",
                "/webhooks/github",
            } and not request_path.startswith(
                ("/webhooks/forgejo/", "/webhooks/github/")
            ):
                self.send_error(404)
                return
            size = self.headers.get("Content-Length", "")
            if not size.isdecimal() or int(size) > service.MAX_BODY:
                self.send_error(413)
                return
            body = self.rfile.read(int(size))
            try:
                payload = json.loads(body)
                source = payload["repository"]
                matches = [
                    key
                    for key, ctx in contexts.items()
                    if source.get("full_name") == ctx["bot"].repository
                    and source.get("html_url", "").rstrip("/")
                    == ctx["bot"].repository_url
                ]
            except (ValueError, KeyError, TypeError, AttributeError):
                self.send_error(400)
                return
            if len(matches) != 1:
                self.send_error(404)
                return
            repo_id = matches[0]
            provider = getattr(contexts[repo_id]["bot"], "provider", "forgejo")
            if request_path not in {
                f"/webhooks/{provider}",
                f"/webhooks/{provider}/{repo_id}",
            }:
                self.send_error(404)
                return
            _handle_webhook(
                self,
                repo_id,
                contexts[repo_id],
                jobs.for_repository(repo_id),
                body,
                payload=payload,
            )

        def log_message(self, format, *args):
            logging.debug("Webhook request: %s", format % args)

    return Handler


def make_single_repo_handler(secret, jobs, bot_config, engine_identity=None):
    """Build a single-repository webhook and badge handler."""
    from . import service

    badge_pattern = re.compile(
        rf"/assets/{re.escape(bot_config.repository)}/([1-9][0-9]{{0,18}})\.png"
    )
    ctx = {
        "secret": secret,
        "bot": bot_config,
        "engine": None,
        "engine_identity": engine_identity,
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            request_path = urllib.parse.urlsplit(self.path).path
            match = badge_pattern.fullmatch(request_path)
            if match is None or int(match[1]) > 2**63 - 1:
                self.send_error(404)
                return
            _serve_badge(self, jobs, bot_config, int(match[1]))

        def do_POST(self):
            request_path = urllib.parse.urlsplit(self.path).path
            if request_path != "/webhooks/forgejo":
                event_name, signature = _webhook_headers(
                    self.headers, getattr(bot_config, "provider", "forgejo")
                )
                logging.warning(
                    "webhook rejected reason=unexpected_path path=%s host=%s event=%s signature_present=%s",
                    _safe_log_value(request_path),
                    _safe_log_value(self.headers.get("Host", "")),
                    _safe_log_value(event_name or ""),
                    bool(signature),
                )
                self.send_error(404)
                return
            size = self.headers.get("Content-Length", "")
            if not size.isdecimal() or int(size) > service.MAX_BODY:
                self.send_error(413)
                return
            body = self.rfile.read(int(size))
            _handle_webhook(self, bot_config.repo_id, ctx, jobs, body)

        def log_message(self, format, *args):
            log = logging.debug if self.command == "GET" else logging.info
            message = (format % args).replace(
                self.path, urllib.parse.urlsplit(self.path).path
            )
            log("Webhook request: %s", message)

    return Handler
