"""Formal verification HTML rendering, Forgejo comment updates, and Telegram notices."""

import html
import json
import logging
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from ralph.final_comment import literal_excerpt

from .. import config, db as db_util, delivery, forgejo, history, theme
from .. import report as review_report
from ..formal_findings import check_label, origin_label, verdict_label

LOGGER = logging.getLogger(__name__)

BUILD_FAILURE = "Core build failed before Pass 1"
FORMAL_SECTION_START = "<!-- ralph-formal:start -->"
FORMAL_SECTION_END = "<!-- ralph-formal:end -->"


# Model prose marks code with backticks, as in the review report.
_prose = review_report._escape_with_code


def _verification_cards(rows):
    if not rows:
        return "<p>No model checks reported.</p>"
    by_model = {}
    for row in rows:
        status = row["status"]
        color = {
            "passed": "ok",
            "failed": "fail",
            "error": "fail",
            "timeout": "warn",
        }.get(status, "na")
        by_model.setdefault(row["model"], []).append(
            f"<dt>{html.escape(row['kind'])}</dt>"
            f"<dd><strong class='{color}'>{html.escape(status.replace('_', ' '))}</strong>"
            f" · {_prose(row['detail'])}</dd>"
        )
    return "".join(
        f"<section class='card'><h3>{html.escape(model)}</h3>"
        f"<dl class='fields'>{''.join(checks)}</dl></section>"
        for model, checks in by_model.items()
    )


def _patch_html(model_patch):
    lines = []
    for line in model_patch.splitlines():
        if line.startswith("diff --git"):
            cls = "file"
        elif line.startswith(("+++", "---", "index ")):
            cls = "hdr"
        elif line.startswith("@@"):
            cls = "hunk"
        elif line.startswith("+"):
            cls = "add"
        elif line.startswith("-"):
            cls = "del"
        else:
            lines.append(html.escape(line))
            continue
        lines.append(f"<span class='{cls}'>{html.escape(line)}</span>")
    return "\n".join(lines)


def finding_anchor(candidate_id):
    """Fragment id of a candidate's card on the formal report page."""
    return f"finding-{candidate_id}"


def _run_navigation(trace):
    urls = trace.get("review_urls") or {}
    source = trace.get("source_report_id")
    if (
        not source
        or not urls.get("report_base_url")
        or not urls.get("archive_base_url")
    ):
        return ""
    paths = config.RepositoryPaths(Path("."), trace["repo_id"])
    page = paths.report_relpath(source + ".html")
    archive = urls["archive_base_url"].rstrip("/")
    return theme.run_nav(
        "Verification",
        review=urls["report_base_url"].rstrip("/") + "/" + page,
        execution=f"{archive}/{page}",
        history=archive
        + "/"
        + paths.report_relpath(f"{trace['number']}/#run-{source}"),
    )


def render_formal_report_html(trace_data, model_patch):
    bugs = trace_data.get("verdict") == "BUGS FOUND"
    verdict = verdict_label(trace_data.get("verdict"))
    badge_cls = "bug" if bugs else ""
    pr = trace_data["number"]
    title = html.escape(trace_data["pr_title"])
    head = html.escape(trace_data["head_sha"][:12])
    base = html.escape(trace_data["base_sha"][:12])
    merge = html.escape(trace_data["merge_sha"][:12])
    surviving = trace_data["surviving_findings"]
    dropped = trace_data["dropped_candidates"]
    pass1, pass2 = trace_data["pass1"], trace_data["pass2"]
    verification = trace_data["verification"]
    evidence = (
        "Required checks passed"
        if verification["complete"]
        else "Verification incomplete"
    )
    limitations = "".join(
        f"<li>{html.escape(item)}</li>" for item in verification["limitations"]
    )
    if limitations:
        limitations = f"<ul>{limitations}</ul>"
    pass1_notes = (pass1["output"].get("notes") or "").strip()
    titles = {
        cand["id"]: cand.get("title") or ""
        for cand in pass1["output"].get("candidates") or []
        if isinstance(cand, dict) and cand.get("id")
    }

    def _codes(names):
        return ", ".join(f"<code>{html.escape(n)}</code>" for n in names) or "none"

    def _finding_cards(items):
        if not items:
            return "<p>None.</p>"
        blocks = []
        for item in items:
            cid = item.get("candidate_id", "")
            heading = titles.get(cid) or cid or "Formal finding"
            loc = item.get("path", "")
            if loc and item.get("line"):
                loc = f"{loc}:{item['line']}"
            tags = " · ".join(
                f"<code>{html.escape(v)}</code>"
                for v in (item.get("disposition"), cid, loc)
                if v
            )
            fields = "".join(
                f"<dt>{key}</dt><dd class='prose'>{_prose(item[key].strip())}</dd>"
                for key in ("reason", "trigger", "impact", "fix")
                if (item.get(key) or "").strip()
            )
            anchor = html.escape(finding_anchor(cid), quote=True)
            link = (
                f"<a class='finding-permalink' href='#{quote(finding_anchor(cid))}' "
                "aria-label='Link to this finding'>Link</a>"
                if cid
                else ""
            )
            blocks.append(
                (
                    f"<article class='card' id='{anchor}'>"
                    if cid
                    else "<article class='card'>"
                )
                + link
                + f"<h3>{_prose(heading)}</h3>"
                + f"<p class='tags'><strong>{origin_label(item.get('provenance'))}</strong> · {tags}</p>"
                + f"<dl class='fields'>{fields}</dl>"
                + "</article>"
            )
        return "\n".join(blocks)

    pass2_run = (
        "skipped (no candidates)"
        if pass2.get("skipped")
        else f"{pass2['elapsed_seconds']}s"
    )
    meta = (
        "<dl class='fields meta'>"
        f"<dt>PR head</dt><dd><code>{head}</code></dd>"
        f"<dt>Target to merge</dt><dd><code>{base}..{merge}</code></dd>"
        f"<dt>Matched</dt><dd>{_codes(verification['matched'])}</dd>"
        f"<dt>Updated</dt><dd>{_codes(verification['updated'])}</dd>"
        f"<dt>Checked</dt><dd>{_codes(verification['checked'])}</dd>"
        f"<dt>pass 1</dt><dd><code>{html.escape(trace_data['pass1_model'])}</code>"
        f" · {pass1['elapsed_seconds']}s · {pass1['tool_calls']} tool calls</dd>"
        f"<dt>pass 2</dt><dd><code>{html.escape(trace_data['pass2_model'])}</code>"
        f" · {pass2_run}</dd>"
        "</dl>"
    )

    patch_section = (
        "<details><summary>Show model.patch "
        f"({len(model_patch.splitlines())} lines)</summary>"
        f"<pre class='diff'>{_patch_html(model_patch)}</pre></details>"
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
  {_run_navigation(trace_data)}
  <p><a href="../">All formal verification runs</a> · <a href="model.patch">Download model.patch</a> · <a href="trace.json">trace.json</a></p>
  <h1>PR #{pr}: {title}</h1>
  <p><span class="badge {badge_cls}">{verdict}</span>
  · <a href="#checks">{evidence}</a> · Reported by Pass 1</p>
  {limitations}
  {meta}
  <h2>Summary</h2>
  <p class="prose">{_prose(pass1_notes) or "No summary reported."}</p>
  <h2>Surviving findings ({len(surviving)})</h2>
  {_finding_cards(surviving)}
  <h2 id="checks">Verification by model</h2>
  <details><summary>Show check evidence</summary>{_verification_cards(verification["checks"])}</details>
  <h2>Adversarial audit</h2>
  <p class="prose">{_prose(pass2["output"].get("summary", ""))}</p>
  <details><summary>Discarded candidates ({len(dropped)})</summary>
  {_finding_cards(dropped)}</details>
  <h2>Model patch</h2>
  {patch_section}
</body>
</html>
"""


_FORMAL_CSS = """body { margin: 2rem auto; max-width: 72rem; padding: 0 1rem; font-size: 16px; overflow-wrap: anywhere; }
.badge { display: inline-block; padding: .15rem .55rem; font-weight: 700; border: 1px solid var(--border); }
.bug { color: var(--bg); background: var(--red); border-color: var(--red); }
.card { border: 1px solid var(--border); background: var(--raised); padding: .9rem 1rem; margin: .8rem 0; }
.card { scroll-margin-top: 1rem; }
.card h3 { margin: 0 0 .5rem; color: var(--accent); }
.finding-permalink { float: right; margin-left: 1rem; font-size: .875rem; }
.tags { margin: 0; font-size: .875rem; }
.prose { white-space: pre-wrap; }
.fields { display: grid; grid-template-columns: 10rem minmax(0, 1fr); gap: .4rem 1rem; margin: .75rem 0 0; }
.fields dt { color: var(--muted); }
.fields dd { margin: 0; }
.fields ul { margin: 0; padding-left: 1.2rem; }
.fields .na { color: var(--muted); }
.meta { font-size: .875rem; margin-bottom: 1.5rem; }
.ok { color: var(--accent); }
.fail { color: var(--red); }
.warn { color: var(--amber); }
@media (max-width: 750px) { .fields { grid-template-columns: minmax(0, 1fr); gap: 0; } .fields dd { margin-bottom: .5rem; } }
:not(pre, a) > code { background: var(--raised); border: 1px solid var(--border); padding: 0 .35ch; }
.card :not(pre, a) > code { border-color: var(--rule); }
th, td { vertical-align: top; }
@media (max-width: 850px) {
  table, tbody, td { display: block; }
  thead { display: none; }
  tr { display: grid; gap: .5rem; padding: 1rem; margin-bottom: 1rem; border: 1px solid var(--rule); }
  td { padding: 0; border: 0; }
  td:first-child::before { content: "Run "; }
  td:nth-child(2) { color: var(--accent); }
  td:nth-child(4), td:last-child { order: 1; color: var(--muted); font-size: .85rem; }
}
pre { overflow-x: auto; background: var(--raised); border: 1px solid var(--border); padding: 1rem; font-size: .85rem; }
.diff .add { color: var(--accent); }
.diff .del { color: var(--red); }
.diff .hunk { color: var(--cyan); }
.diff .file { color: var(--amber); font-weight: 700; }
.diff .hdr { color: var(--muted); }
"""


def _failure_label(job):
    if (job.get("error") or "").startswith(BUILD_FAILURE):
        return "Core build failed"
    return "Formal verification infrastructure failed"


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
        verdict = (
            _failure_label(job)
            if job.get("status") == "failed"
            else verdict_label(job.get("verdict"))
        )
        checks = check_label(formal_report_dir, job.get("report_relpath"))
        link = (
            f'<a href="{html.escape(job["report_relpath"])}">report</a>'
            if job.get("report_relpath")
            else ""
        )
        models = ", ".join(job.get("matched_models") or [])
        rows.append(
            "<tr>"
            f"<td>{job['id']}</td>"
            f"<td>{html.escape('bitcoin' if job['repo_id'] == 'core' else job['repo_id'])}#{job['number']}</td>"
            f"<td>{html.escape(job['pr_title'])}</td>"
            f"<td><code>{html.escape(models)}</code></td>"
            f"<td><strong>{html.escape(verdict)}</strong><br>{checks}</td>"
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
        f'</head><body>{theme.BUTTON}<a data-back-reviews href="/stats/reviews/">← Reviews</a><h1>Ralph formal verification runs</h1>'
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
    # Preserve the leading identity markers that guard subsequent updates.
    markers, separator, body = comment_body.partition("\n\n")
    if not separator:
        return comment_body.rstrip() + "\n\n" + block
    return f"{markers}\n\n{block}\n\n---\n\n{body}"


def _revision(code_url, head_sha, base_sha, merge_sha):
    return (
        f"merge `{merge_sha[:12]}` of [`{head_sha[:12]}`](<{code_url}/commit/{head_sha}>) "
        f"into [`{base_sha[:12]}`](<{code_url}/commit/{base_sha}>)"
    )


def render_formal_pending_section(bot_config, head_sha, base_sha, merge_sha):
    code_url, _ = _code_base_url(bot_config)
    commit_link = _revision(code_url, head_sha, base_sha, merge_sha)
    return (
        "### Formal verification (TLA+): In progress\n\n"
        f"This run has triggered a formal verification round for {commit_link}. "
        "Results will appear here upon completion."
    )


def render_formal_completed_section(
    bot_config, job, *, trace_data=None, report_base_url="", has_patch=False
):
    code_url, tree = _code_base_url(bot_config)
    head_sha = job["head_sha"]
    commit_link = _revision(code_url, head_sha, job["base_sha"], job["merge_sha"])

    if job.get("status") == "superseded":
        return (
            "### Formal verification (TLA+): Cancelled\n\n"
            f"Formal verification for {commit_link} was cancelled because a newer "
            "request superseded it."
        )
    if job.get("status") != "complete":
        return (
            "### Formal verification (TLA+): Incomplete\n\n"
            f"{_failure_label(job)} for {commit_link}. "
            "The review above is unaffected."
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

    verification = (trace_data or {}).get("verification") or {}
    models = verification.get("checked") or []
    footer_parts = []
    if models:
        footer_parts.append(
            "Checks reported for " + ", ".join(f"`{m}`" for m in models)
        )
    if report_url:
        footer_parts.append(f"[Formal verification report](<{report_url}>)")
    if patch_url:
        footer_parts.append(f"[Model patch](<{patch_url}>)")
    footer = " · ".join(footer_parts)

    verdict = job.get("verdict")
    if verdict not in ("CLEAN", "BUGS FOUND"):
        return "### Formal verification (TLA+): Incomplete\n\nVerdict unavailable."
    if verdict == "CLEAN":
        lines = [
            "### Formal verification (TLA+): No surviving findings",
            "",
            f"No findings survived the audit for {commit_link}.",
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
    lines = [
        "### Formal verification (TLA+): Bugs found",
        "",
        f"Checked {commit_link}.",
        "",
    ]
    for finding in surviving:
        cid = finding.get("candidate_id") or ""
        title = titles.get(cid) or cid or "Formal finding"
        disp = finding.get("disposition") or "should_fix"
        prov = finding.get("provenance") or "UNKNOWN"
        path = (finding.get("path") or "").removeprefix("./")
        line_no = finding.get("line")
        loc = ""
        head_line = finding.get("head_line")
        if path and head_line:
            loc_url = (
                f"{code_url}/{tree}/{head_sha}/{quote(path, safe='/')}#L{head_line}"
            )
            loc = f"PR head: [`{path}:{head_line}`](<{loc_url}>)"
        elif path and line_no:
            loc = f"Merge: `{path}:{line_no}`"
            if finding.get("excerpt"):
                loc += "\n\n" + literal_excerpt(finding["excerpt"])
        elif path:
            loc = f"Location: `{path}`"
        if report_url and cid:
            text = title.replace("[", "\\[").replace("]", "\\]")
            title = f"[{text}](<{report_url}#{quote(finding_anchor(cid))}>)"
        header = (
            f"**{title}** (`{disp}`, `{prov}`" + (f", `{cid}`" if cid else "") + ")"
        )
        reason = (finding.get("reason") or "").strip()
        trigger = (finding.get("trigger") or "").strip()
        fix = (finding.get("fix") or "").strip()
        # Show what goes wrong and the fix; the audit's reasoning and the
        # reproduction stay one click away, as in review findings.
        summary = (finding.get("impact") or "").strip() or reason
        details = [reason] if summary != reason else []
        if trigger:
            details.append(f"Trigger: {trigger}")
        lines.extend([header, ""])
        for paragraph in (loc, summary, fix and f"Suggested fix: {fix}"):
            if paragraph:
                lines.extend([paragraph, ""])
        if details:
            lines.extend(["<details>", "<summary>Details</summary>", ""])
            lines.extend(f"{paragraph}\n" for paragraph in details)
            lines.extend(["</details>", ""])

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
    repo_entry,
    repo_id,
    number,
    head_sha,
    section_markdown,
    *,
    merge_sha,
    source_report_id,
    state_dir=None,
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
        if not forgejo.comment_matches_report(
            comment, head_sha, merge_sha, source_report_id
        ):
            LOGGER.info(
                "Skipping Forgejo formal update for %s#%s (%s): comment missing or review changed",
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


def _publish_formal_section(
    repo_entry, bot_config, job, section, comment, *, report_dir, review_urls, state_dir
):
    """Show formal status on the source review and in Ralph's PR comment."""
    try:
        review_report.save_formal_section(
            report_dir,
            job["repo_id"],
            job["number"],
            job["head_sha"],
            section,
            source_report_id=job["source_report_id"],
            github_repository=bot_config.github_repository,
            **(review_urls or {}),
        )
    except (OSError, ValueError):
        LOGGER.warning(
            "Could not update review pages with formal status for %s#%s",
            job["repo_id"],
            job["number"],
            exc_info=True,
        )
    if (review_urls or {}).get("report_base_url"):
        try:
            history.save_history(report_dir, job["number"], **review_urls)
        except OSError:
            LOGGER.warning(
                "Could not refresh review history for %s#%s",
                job["repo_id"],
                job["number"],
                exc_info=True,
            )
    return update_forgejo_formal_section(
        repo_entry,
        job["repo_id"],
        job["number"],
        job["head_sha"],
        comment,
        merge_sha=job["merge_sha"],
        source_report_id=job["source_report_id"],
        state_dir=state_dir,
    )


def _publish_formal_pending(
    repositories, job, report_dir, *, review_urls=None, state_dir=None
):
    repo_entry = repositories.get(job["repo_id"])
    if not repo_entry:
        return False
    bot_config = config.repository_config({**repo_entry, "repo_id": job["repo_id"]})
    summary = "**Formal verification** · In progress"
    section = {
        "status": "In progress",
        "job_id": job["id"],
        "markdown": render_formal_pending_section(
            bot_config, job["head_sha"], job["base_sha"], job["merge_sha"]
        ),
    }
    return _publish_formal_section(
        repo_entry,
        bot_config,
        job,
        section,
        summary,
        report_dir=report_dir,
        review_urls=review_urls,
        state_dir=state_dir,
    )


def _publish_formal_finished(
    repositories,
    job,
    report_dir,
    report_base_url,
    *,
    review_urls=None,
    state_dir=None,
):
    repo_entry = repositories.get(job["repo_id"])
    if not repo_entry:
        return False
    bot_config = config.repository_config({**repo_entry, "repo_id": job["repo_id"]})
    if not job["source_report_id"]:
        LOGGER.warning(
            "Skipping formal publication for job %s without a source review", job["id"]
        )
        return False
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
    markdown = render_formal_completed_section(
        bot_config,
        job,
        trace_data=trace_data,
        report_base_url=report_base_url,
        has_patch=has_patch,
    )
    trace = trace_data or {}
    verification = trace.get("verification")
    url = None
    if job["status"] == "complete":
        status = (
            verdict_label(job.get("verdict"))
            if job.get("verdict") in ("CLEAN", "BUGS FOUND")
            else "Incomplete"
        )
        if report_base_url and relpath:
            url = review_report._safe_http_url(
                f"{report_base_url.rstrip('/')}/{relpath}"
            )
    elif job["status"] == "superseded":
        status = "Cancelled"
    else:
        status = "Incomplete"
    section = {
        "status": status,
        "job_id": job["id"],
        "markdown": markdown,
        "report_url": url,
        "findings": review_report.formal_locations(trace),
        "verification": verification,
    }
    summary = f"**Formal verification** · {section['status']}"
    if status == "Bugs found" and section["findings"]:
        summary += f" ({len(section['findings'])})"
    if job["status"] == "complete":
        if not verification:
            summary += " · Check coverage unavailable"
        elif not verification["complete"]:
            summary += " · Verification incomplete"
        else:
            summary += " · Pass 1 reported required checks passed"
    elif status == "Incomplete":
        summary += f" · {_failure_label(job)}"
    if url:
        summary += f" · [Evidence](<{url}>)"
    return _publish_formal_section(
        repo_entry,
        bot_config,
        job,
        section,
        summary,
        report_dir=report_dir,
        review_urls=review_urls,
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
        verdict = (
            "Bugs found"
            if job.get("verdict") == "BUGS FOUND"
            else "No surviving findings"
        )
        icon = "🔬"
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
            f"Matched models: {models_str}{link}",
        )
    elif job["status"] == "failed":
        detail = (job.get("error") or "unknown error").removeprefix(
            f"{BUILD_FAILURE}: "
        )
        enqueue_telegram_notice(
            state_dir,
            f"formal-fail:{job['id']}",
            f"⚠️ {_failure_label(job)} (formal job {job['id']})\n"
            f"{job['repo_id']}#{job['number']}: {job['pr_title']}\n"
            f"{detail[:400]}",
        )
