"""Formal verification HTML rendering, Forgejo comment updates, and Telegram notices."""

import html
import json
import logging
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from .. import config, db as db_util, delivery, forgejo, theme
from .. import report as review_report

LOGGER = logging.getLogger(__name__)

FORMAL_SECTION_START = "<!-- ralph-formal:start -->"
FORMAL_SECTION_END = "<!-- ralph-formal:end -->"


def render_formal_report_html(trace_data, model_patch):
    verdict = trace_data["verdict"]
    badge_cls = "bug" if verdict == "BUGS FOUND" else "clean"
    pr = trace_data["number"]
    title = html.escape(trace_data["pr_title"])
    head = html.escape(trace_data["head_sha"][:12])
    base = html.escape(trace_data["base_sha"][:12])
    surviving = trace_data["surviving_findings"]
    dropped = trace_data["dropped_candidates"]
    verification = trace_data["pass1"]["output"].get("verification_summary") or []

    def _finding_cards(items, *, show_disposition=True):
        if not items:
            return "<p>None.</p>"
        blocks = []
        for item in items:
            disp = html.escape(item.get("disposition", ""))
            prov = html.escape(item.get("provenance", ""))
            loc = html.escape(f"{item.get('path', '')}:{item.get('line', '')}")
            header = (
                f"[{disp}] [{prov}] {loc}" if show_disposition else f"[{prov}] {loc}"
            )
            blocks.append(
                "<article class='card'>"
                f"<h3>{header}</h3>"
                f"<p><strong>Reason:</strong> {html.escape(item.get('reason', ''))}</p>"
                f"<p><strong>Trigger:</strong> {html.escape(item.get('trigger', ''))}</p>"
                f"<p><strong>Impact:</strong> {html.escape(item.get('impact', ''))}</p>"
                f"<p><strong>Fix:</strong> {html.escape(item.get('fix', ''))}</p>"
                "</article>"
            )
        return "\n".join(blocks)

    ver_rows = "\n".join(
        "<tr>"
        f"<td><code>{html.escape(row.get('model', ''))}</code></td>"
        f"<td>{html.escape(row.get('check_all', ''))}</td>"
        f"<td>{html.escape(row.get('link', ''))}</td>"
        f"<td>{html.escape(row.get('bfs_link', ''))}</td>"
        f"<td>{html.escape(row.get('fuzz_tlac', ''))}</td>"
        f"<td>{html.escape(row.get('dos', ''))}</td>"
        f"<td>{html.escape(row.get('notes', ''))}</td>"
        "</tr>"
        for row in verification
    )
    ver_table = (
        "<table><thead><tr><th>Model</th><th>check-all</th><th>link</th>"
        "<th>bfs-link</th><th>fuzz-tlac</th><th>dos</th><th>Notes</th></tr></thead>"
        f"<tbody>{ver_rows}</tbody></table>"
        if ver_rows
        else "<p>No verification rows reported.</p>"
    )

    patch_section = (
        "<details><summary>Show model.patch "
        f"({len(model_patch.splitlines())} lines)</summary>"
        f"<pre>{html.escape(model_patch)}</pre></details>"
        if model_patch.strip()
        else "<p>No model files modified.</p>"
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Formal verification: PR #{pr}</title>
<link rel="stylesheet" href="../theme.css">
<link rel="stylesheet" href="../formal.css">
<script src="../theme.js" defer></script>
</head>
<body>
  {theme.BUTTON}
  <p><a href="../">All formal verification runs</a> · <a href="model.patch">Download model.patch</a> · <a href="trace.json">trace.json</a></p>
  <h1>PR #{pr}: {title}</h1>
  <p><span class="badge {badge_cls}">{html.escape(verdict)}</span> · <code>{base}..{head}</code> · Pass 1: <code>{html.escape(trace_data["pass1_model"])}</code> ({trace_data["pass1"]["elapsed_seconds"]}s, {trace_data["pass1"]["tool_calls"]} tools) · Pass 2: <code>{html.escape(trace_data["pass2_model"])}</code> ({trace_data["pass2"]["elapsed_seconds"]}s)</p>
  <h2>Surviving findings ({len(surviving)})</h2>
  {_finding_cards(surviving)}
  <h2>Hostile audit summary</h2>
  <p>{html.escape(trace_data["pass2"]["output"].get("summary", ""))}</p>
  <h2>Discarded candidates ({len(dropped)})</h2>
  {_finding_cards(dropped)}
  <h2>Verification matrix</h2>
  {ver_table}
  <h2>Model patch</h2>
  {patch_section}
</body>
</html>
"""


_FORMAL_CSS = """body { margin: 2rem auto; max-width: 72rem; padding: 0 1rem; font-size: 16px; overflow-wrap: anywhere; }
.badge { display: inline-block; padding: .15rem .55rem; font-weight: 700; border: 1px solid var(--border); }
.bug { color: var(--bg); background: var(--red); border-color: var(--red); }
.clean { color: var(--bg); background: var(--accent); border-color: var(--accent); }
.card { border: 1px solid var(--border); background: var(--raised); padding: .9rem 1rem; margin: .8rem 0; }
th, td { vertical-align: top; }
pre { overflow-x: auto; background: var(--raised); border: 1px solid var(--border); padding: 1rem; font-size: .85rem; }
"""


def write_formal_index(formal_report_dir, recent_jobs):
    formal_report_dir = Path(formal_report_dir)
    formal_report_dir.mkdir(parents=True, exist_ok=True)
    theme.save_assets(formal_report_dir)
    review_report._write_public_file(
        formal_report_dir / "formal.css", _FORMAL_CSS, skip_unchanged=True
    )
    rows = []
    for job in recent_jobs:
        ts = (
            datetime.fromtimestamp(job["completed_at"], UTC).strftime(
                "%Y-%m-%d %H:%M UTC"
            )
            if job.get("completed_at")
            else ""
        )
        verdict = job.get("verdict") or job.get("status", "")
        link = (
            f'<a href="{html.escape(job["report_relpath"])}">report</a>'
            if job.get("report_relpath")
            else html.escape(job.get("error") or "")
        )
        models = ", ".join(job.get("matched_models") or [])
        rows.append(
            "<tr>"
            f"<td>{job['id']}</td>"
            f"<td>{html.escape(job['repo_id'])}#{job['number']}</td>"
            f"<td>{html.escape(job['pr_title'])}</td>"
            f"<td><code>{html.escape(models)}</code></td>"
            f"<td><strong>{html.escape(verdict)}</strong></td>"
            f"<td>{link}</td>"
            f"<td>{ts}</td>"
            "</tr>"
        )
    content = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<title>Ralph formal verification runs</title>"
        "<link rel='stylesheet' href='theme.css'>"
        "<link rel='stylesheet' href='formal.css'>"
        "<script src='theme.js' defer></script>"
        f"</head><body>{theme.BUTTON}<h1>Ralph formal verification runs</h1>"
        "<table><thead><tr><th>ID</th><th>PR</th><th>Title</th><th>Models</th>"
        "<th>Verdict</th><th>Report</th><th>Completed</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></body></html>\n"
    )
    review_report._write_public_file(formal_report_dir / "index.html", content)


def _code_base_url(bot_config):
    if bot_config.github_repository:
        return f"https://github.com/{bot_config.github_repository}", "blob"
    return bot_config.repository_url.rstrip("/"), "src/commit"


def merge_formal_section(comment_body, section_markdown):
    """Insert or replace the delimited formal verification section in a comment."""
    block = f"{FORMAL_SECTION_START}\n{section_markdown.strip()}\n{FORMAL_SECTION_END}"
    start = comment_body.find(FORMAL_SECTION_START)
    end = comment_body.find(FORMAL_SECTION_END)
    if start != -1 and end != -1 and start < end:
        end_pos = end + len(FORMAL_SECTION_END)
        return comment_body[:start] + block + comment_body[end_pos:]
    footer_marker = "\n\n---\n\nReviewed:"
    footer_idx = comment_body.find(footer_marker)
    if footer_idx != -1:
        return (
            comment_body[:footer_idx]
            + "\n\n---\n\n"
            + block
            + comment_body[footer_idx:]
        )
    return comment_body.rstrip() + "\n\n---\n\n" + block + "\n"


def render_formal_pending_section(bot_config, head_sha):
    code_url, _ = _code_base_url(bot_config)
    commit_link = f"[`{head_sha[:12]}`](<{code_url}/commit/{head_sha}>)"
    return (
        "### Formal verification (TLA+)\n\n"
        f"This run has triggered a formal verification round for {commit_link}; "
        "results will be published here upon completion."
    )


def render_formal_completed_section(
    bot_config, job, *, trace_data=None, report_base_url="", has_patch=False
):
    code_url, tree = _code_base_url(bot_config)
    head_sha = job["head_sha"]
    commit_link = f"[`{head_sha[:12]}`](<{code_url}/commit/{head_sha}>)"

    if job.get("status") != "complete":
        return (
            "### Formal verification (TLA+): Incomplete\n\n"
            f"Formal verification did not complete for {commit_link}; "
            "the review above is unaffected."
        )

    relpath = job.get("report_relpath") or ""
    report_url = (
        f"{report_base_url.rstrip('/')}/{relpath}"
        if report_base_url and relpath
        else ""
    )
    patch_url = ""
    if has_patch and report_url and relpath.endswith("/report.html"):
        patch_rel = relpath[: -len("report.html")] + "model.patch"
        patch_url = f"{report_base_url.rstrip('/')}/{patch_rel}"

    models = job.get("matched_models") or []
    footer_parts = []
    if models:
        footer_parts.append("Models checked: " + ", ".join(f"`{m}`" for m in models))
    if report_url:
        footer_parts.append(f"[Formal verification report](<{report_url}>)")
    if patch_url:
        footer_parts.append(f"[Model patch](<{patch_url}>)")
    footer = " · ".join(footer_parts)

    verdict = job.get("verdict") or "CLEAN"
    if verdict != "BUGS FOUND":
        lines = [
            "### Formal verification (TLA+): Clean",
            "",
            f"No reachable bugs survived adversarial audit for {commit_link}.",
        ]
        if footer:
            lines.extend(["", footer])
        return "\n".join(lines)

    titles = {}
    if isinstance(trace_data, dict):
        pass1_candidates = ((trace_data.get("pass1") or {}).get("output") or {}).get(
            "candidates"
        ) or []
        for cand in pass1_candidates:
            if isinstance(cand, dict) and cand.get("id"):
                titles[cand["id"]] = cand.get("title") or ""

    surviving = (
        (trace_data.get("surviving_findings") or [])
        if isinstance(trace_data, dict)
        else []
    )
    lines = ["### Formal verification (TLA+): Bugs found", ""]
    for finding in surviving:
        cid = finding.get("candidate_id") or ""
        title = titles.get(cid) or cid or "Formal finding"
        disp = finding.get("disposition") or "should_fix"
        prov = finding.get("provenance") or "MODEL-FOUND"
        path = (finding.get("path") or "").lstrip("./")
        line_no = finding.get("line")
        loc = ""
        if path and isinstance(line_no, int) and line_no >= 1:
            loc_url = f"{code_url}/{tree}/{head_sha}/{quote(path, safe='/')}#L{line_no}"
            loc = f"Location: [`{path}:{line_no}`](<{loc_url}>)"
        elif path:
            loc = f"Location: `{path}`"
        header = (
            f"- **{title}** (`{disp}`, `{prov}`" + (f", `{cid}`" if cid else "") + ")"
        )
        lines.append(header)
        if loc:
            lines.append(f"  {loc}")
        if finding.get("reason"):
            lines.append(f"  {finding['reason'].strip()}")
        if finding.get("trigger"):
            lines.append(f"  Trigger: {finding['trigger'].strip()}")
        if finding.get("fix"):
            lines.append(f"  Suggested fix: {finding['fix'].strip()}")

    if not surviving:
        summary = (
            ((trace_data.get("pass2") or {}).get("output") or {}).get("summary")
            if isinstance(trace_data, dict)
            else ""
        )
        lines.append(summary or f"Formal verification reported bugs for {commit_link}.")
    if footer:
        lines.extend(["", footer])
    return "\n".join(lines)


def _has_forgejo_delivery_hold(state_dir, repo_id, number):
    if state_dir is None:
        return False
    jobs_path = Path(state_dir) / "jobs.sqlite3"
    if not jobs_path.is_file():
        return False
    try:
        holds = delivery.list_held(jobs_path)
    except Exception:
        return False
    return any(
        item.get("repo_id") == repo_id
        and item.get("number") == int(number)
        and item.get("destination") in {"forgejo", "*"}
        for item in holds
    )


def update_forgejo_formal_section(
    repo_entry, repo_id, number, head_sha, section_markdown, *, state_dir=None
):
    """Patch Ralph's existing Forgejo PR comment with formal verification status."""
    token_file = repo_entry.get("forgejo_token_file")
    bot_login = repo_entry.get("bot_login")
    if not token_file or not bot_login:
        return False
    if _has_forgejo_delivery_hold(state_dir, repo_id, number):
        LOGGER.info(
            "Skipping Forgejo formal update for %s#%s: Forgejo delivery hold active",
            repo_id,
            number,
        )
        return False
    try:
        bot_config = config.repository_config({**repo_entry, "repo_id": repo_id})
        token = Path(token_file).read_text(encoding="utf-8").strip()
        if not token:
            return False
        comment = forgejo.find_comment(bot_config, token, int(number), bot_login)
        if not forgejo.comment_matches_head(comment, head_sha):
            LOGGER.info(
                "Skipping Forgejo formal update for %s#%s (%s): comment missing or head changed",
                repo_id,
                number,
                head_sha[:12],
            )
            return False
        original = comment.get("body") or ""
        updated = merge_formal_section(original, section_markdown)
        if updated == original:
            return False
        forgejo.forgejo_request(
            bot_config,
            token,
            f"/issues/comments/{comment['id']}",
            "PATCH",
            {"body": updated},
        )
        return True
    except Exception:
        LOGGER.warning(
            "Could not update Forgejo formal section for %s#%s",
            repo_id,
            number,
            exc_info=True,
        )
        return False


def _publish_formal_pending(repositories, job, *, state_dir=None):
    repo_entry = repositories.get(job["repo_id"])
    if not repo_entry:
        return False
    bot_config = config.repository_config({**repo_entry, "repo_id": job["repo_id"]})
    section = render_formal_pending_section(bot_config, job["head_sha"])
    return update_forgejo_formal_section(
        repo_entry,
        job["repo_id"],
        job["number"],
        job["head_sha"],
        section,
        state_dir=state_dir,
    )


def _publish_formal_finished(
    repositories, job, report_dir, report_base_url, *, state_dir=None
):
    repo_entry = repositories.get(job["repo_id"])
    if not repo_entry:
        return False
    bot_config = config.repository_config({**repo_entry, "repo_id": job["repo_id"]})
    trace_data = None
    has_patch = False
    relpath = job.get("report_relpath") or ""
    if job.get("status") == "complete" and relpath:
        bundle_dir = (Path(report_dir) / "formal" / relpath).parent
        trace_path = bundle_dir / "trace.json"
        if trace_path.is_file():
            try:
                trace_data = json.loads(trace_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                LOGGER.warning("Could not read formal trace %s", trace_path)
        patch_path = bundle_dir / "model.patch"
        if patch_path.is_file():
            try:
                has_patch = bool(patch_path.read_text(encoding="utf-8").strip())
            except OSError:
                has_patch = False
    section = render_formal_completed_section(
        bot_config,
        job,
        trace_data=trace_data,
        report_base_url=report_base_url,
        has_patch=has_patch,
    )
    return update_forgejo_formal_section(
        repo_entry,
        job["repo_id"],
        job["number"],
        job["head_sha"],
        section,
        state_dir=state_dir,
    )


def _insert_telegram_notice(db, key, text):
    has_outbox = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='outbox'"
    ).fetchone()
    if not has_outbox:
        return
    db.execute(
        "INSERT OR IGNORE INTO outbox (key, text) VALUES (?, ?)",
        (key, text[:4000]),
    )


def enqueue_telegram_notice(state_dir, key, text):
    db_path = Path(state_dir) / "telegram.sqlite3"
    if not db_path.exists():
        return
    with closing(db_util.connect_rw(db_path, row_factory=None)) as db, db:
        _insert_telegram_notice(db, key, text)


def _notify_finished_job(state_dir, job, report_base_url):
    if job["status"] == "complete":
        verdict = job.get("verdict") or "CLEAN"
        icon = "🔬" if verdict == "BUGS FOUND" else "✅"
        relpath = job.get("report_relpath") or ""
        link = (
            f"\nReport: {report_base_url.rstrip('/')}/{relpath}"
            if report_base_url and relpath
            else ""
        )
        models_str = ", ".join(job.get("matched_models") or []) or "manual"
        enqueue_telegram_notice(
            state_dir,
            f"formal:{job['id']}",
            f"{icon} Formal verification ({verdict})\n"
            f"{job['repo_id']}#{job['number']}: {job['pr_title']}\n"
            f"Models: {models_str}{link}",
        )
    elif job["status"] == "failed":
        enqueue_telegram_notice(
            state_dir,
            f"formal-fail:{job['id']}",
            f"⚠️ Formal verification failed\n"
            f"{job['repo_id']}#{job['number']}: {job['pr_title']}\n"
            f"{(job.get('error') or 'unknown error')[:400]}",
        )
