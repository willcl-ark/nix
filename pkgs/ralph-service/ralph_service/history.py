"""Static PR history indexes built exclusively from public report pairs."""

import fcntl
import html
import json
import logging
import os
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from ralph.final_comment import report_findings

from . import config, report, theme


def _report_time(record, path):
    value = record.get("review_completed_at")
    if value == "unknown":
        return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed.timestamp()
        except ValueError:
            pass
    return path.stat().st_mtime


# Increment when the compact record or timestamp calculation changes.
CACHE_VERSION = 5


def save_history(
    report_dir,
    number=None,
    *,
    cache_dir=None,
    full=False,
    report_base_url="/report",
    archive_base_url="/traces",
):
    """Refresh history, optionally reusing compact records from a private cache."""
    report_dir = Path(report_dir)
    report_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    # The service and manual backfills use this same lock, including callers
    # without a private cache. Lock the directory to avoid a public lock file.
    fd = os.open(report_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return _save_history(
            report_dir, number, cache_dir, full, report_base_url, archive_base_url
        )
    finally:
        os.close(fd)


def _save_history(
    report_dir, number, cache_dir, full, report_base_url, archive_base_url
):
    cache_path = Path(cache_dir) / "history.json" if cache_dir is not None else None
    previous = {}
    if cache_path is not None:
        try:
            saved = json.loads(cache_path.read_text(encoding="utf-8"))
            if saved.get("version") == CACHE_VERSION and saved.get("report_dir") == str(
                report_dir.resolve()
            ):
                previous = saved["records"]
        except (OSError, ValueError, KeyError, AttributeError):
            pass
    records = {}
    groups = defaultdict(list)
    paths = list(report_dir.glob("*.json")) + list(report_dir.glob("*/*.json"))
    for path in sorted(paths):
        relative = path.relative_to(report_dir).as_posix()
        namespace = "core" if path.parent == report_dir else path.parent.name
        if not report.REPORT_ID.fullmatch(path.stem):
            continue
        if not path.with_suffix(".html").is_file():
            continue
        stat = path.stat()
        signature = [stat.st_size, stat.st_mtime_ns]
        cached = previous.get(relative)
        if not full and cached is not None and cached["signature"] == signature:
            record = cached["record"]
        else:
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except ValueError as exc:
                logging.warning("Could not index public report %s: %s", path.name, exc)
                continue
            if not isinstance(value, dict):
                continue
            pr = value.get("pr")
            if type(pr) is not int or pr <= 0 or value.get("report_id") != path.stem:
                continue
            repository_id = value.get("repository_id", namespace)
            if repository_id != namespace:
                continue
            verification = (value.get("coverage") or {}).get("verification") or {}
            record = {
                "repository_id": repository_id,
                "repository": str(value.get("repository") or repository_id),
                "repository_url": report._safe_http_url(value.get("repository_url")),
                "pr": pr,
                "head": str(value.get("head") or "unknown"),
                "base": value.get("base"),
                "merge_sha": value.get("merge_sha"),
                "status": str(value.get("status") or "unknown"),
                "findings_count": len(
                    report_findings(
                        value["findings"],
                        value.get("review_memory"),
                        head_sha=value.get("head"),
                        verification_failed=value.get("status") == "failed"
                        or verification.get("status") == "failed",
                    )
                )
                if value.get("findings_export_status") == "supported"
                else "Unknown",
                "timestamp": _report_time(value, path),
            }
        # Page availability and URL configuration can change without changing JSON.
        record = dict(record)
        name = path.with_suffix(".html").relative_to(report_dir).as_posix()
        record["report_url"] = (
            f"{report_base_url.rstrip('/')}/{quote(name, safe='/._-')}"
            if (report_dir / "reports" / name).is_file()
            else None
        )
        record["archive_url"] = (
            f"{archive_base_url.rstrip('/')}/{quote(name, safe='/._-')}"
        )
        record["formal"] = _formal_status(report_dir, record, path.stem)
        records[relative] = {"signature": signature, "record": record}
        if number is None or record["pr"] == number:
            groups[(record["repository_id"], record["pr"])].append(
                (record["timestamp"], path.stem, record)
            )

    def write(path, content):
        report._write_public_file(path, content, skip_unchanged=True)

    write(report_dir / "theme.css", theme.STYLE)
    write(report_dir / "theme.js", theme.SCRIPT)
    write(report_dir / "history.css", _history_style())
    write(report_dir / "history.js", _script())
    for (repository_id, pr), entries in groups.items():
        entries.sort(
            key=lambda item: (item[0] is not None, item[0] or 0, item[1]),
            reverse=True,
        )
        root = config.RepositoryPaths(Path("."), repository_id).report_subdir(
            report_dir
        )
        write(root / "theme.css", theme.STYLE)
        write(root / "theme.js", theme.SCRIPT)
        write(root / "history.css", _history_style())
        write(root / "history.js", _script())
        target = root / str(pr) / "index.html"
        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        write(target, _page(pr, entries))
    if number is None:
        # Full rebuilds also remove obsolete generated pages after cache loss.
        # Check our title before deleting anything in a numeric directory.
        directories = list(report_dir.iterdir()) + list(report_dir.glob("*/*"))
        for directory in directories:
            if not directory.is_dir() or not directory.name.isdecimal():
                continue
            repository_id = (
                "core" if directory.parent == report_dir else directory.parent.name
            )
            if (repository_id, int(directory.name)) in groups:
                continue
            target = directory / "index.html"
            if target.is_file() and (
                f"<title>Ralph reports for PR #{directory.name}</title>"
                in target.read_text(encoding="utf-8")
            ):
                target.unlink()
        catalog = [
            {
                "pr": pr,
                "repository_id": repository_id,
                "repository": record["repository"],
                "history_path": config.RepositoryPaths(
                    Path("."), repository_id
                ).report_relpath(f"{pr}/"),
                "report_url": record["report_url"],
                "archive_url": record["archive_url"],
                "head": record["head"],
                "base": record["base"],
                "merge_sha": record["merge_sha"],
                "report_id": name,
                "reviewed": _date(timestamp),
                "timestamp": timestamp,
                "findings": record["findings_count"],
                "status": record["status"],
                "latest": _latest_label(entries) if index == 0 else "",
            }
            for (repository_id, pr), entries in groups.items()
            for index, (timestamp, name, record) in enumerate(entries)
        ]
        write(
            report_dir / "history.json", json.dumps(catalog, ensure_ascii=False) + "\n"
        )
        write(report_dir / "index.html", _search_page())
        if cache_path is not None:
            saved = {
                "version": CACHE_VERSION,
                "report_dir": str(report_dir.resolve()),
                "records": records,
            }
            # Publish the cache only after all outputs succeed. A failed output
            # leaves the old manifest in place so deletions are retried too.
            cache_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            data = json.dumps(saved, sort_keys=True)
            if (
                not cache_path.exists()
                or cache_path.read_text(encoding="utf-8") != data
            ):
                tmp = None
                try:
                    with tempfile.NamedTemporaryFile(
                        mode="w", encoding="utf-8", dir=cache_path.parent, delete=False
                    ) as file:
                        tmp = Path(file.name)
                        file.write(data)
                        file.flush()
                        os.fsync(file.fileno())
                    os.replace(tmp, cache_path)
                finally:
                    if tmp is not None:
                        tmp.unlink(missing_ok=True)
    return len(groups)


def _formal_status(report_dir, record, report_id):
    """Formal verification outcome for a review, from its saved result."""
    path = report.formal_section_path(
        report_dir,
        record["repository_id"],
        source_report_id=report_id,
    )
    try:
        section = json.loads(path.read_text(encoding="utf-8"))
        if section.get("source_report_id") != report_id:
            return None
        label = section["status"]
        if section.get("verification") and not section["verification"]["complete"]:
            label += " · checks incomplete"
        return label
    except (OSError, ValueError, KeyError):
        return None


def _page(number, records):
    rows = []
    repository = records[0][2]["repository"]
    repository_id = records[0][2]["repository_id"]
    search_root = "../" if repository_id == "core" else "../../"
    for index, (timestamp, name, record) in enumerate(records):
        head = str(record.get("head") or "unknown")
        escaped_head = html.escape(head, quote=True)
        revisions = ""
        if record["merge_sha"]:
            revisions = (
                f"<br><small>Target <code>{html.escape(record['base'][:12])}</code> "
                f"· merge <code>{html.escape(record['merge_sha'][:12])}</code></small>"
            )
        date = _date(timestamp)
        if index == 0 and _latest_label(records):
            date += (
                ' <span class="latest" title="Most recent saved review">'
                f"{_latest_label(records)}</span>"
            )
        count = str(record["findings_count"])
        review_link = (
            f'<a href="{html.escape(record["report_url"], quote=True)}">Review report</a>'
            if record["report_url"]
            else "Review report unavailable"
        )
        archive_link = (
            f'<a href="{html.escape(record["archive_url"], quote=True)}">Execution</a>'
        )
        formal = html.escape(record.get("formal") or "–")
        if record.get("formal") and record["report_url"]:
            formal = (
                f'<a href="{html.escape(record["report_url"], quote=True)}'
                f'#formal-verification">{formal}</a>'
            )
        rows.append(
            f'<tr id="run-{html.escape(name)}" data-commit="{escaped_head}"><td>{date}</td>'
            f'<td><a href="?commit={quote(head, safe="")}"><code>'
            f"{escaped_head[:12]}</code></a>{revisions}</td>"
            f"<td>{html.escape(str(record.get('status') or 'unknown'))}</td>"
            f"<td>{count}</td><td>{formal}</td>"
            f"<td>{review_link} · {archive_link}</td></tr>"
        )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ralph reports for PR #{number}</title>
<link rel="stylesheet" href="../theme.css"><link rel="stylesheet" href="../history.css"><script src="../theme.js" defer></script><script src="../history.js" defer></script></head><body>
{theme.BUTTON}
<p><a data-back-reviews href="/stats/reviews/">← Reviews</a> · <a href="{search_root}">Search all reports</a></p>
<h1>{html.escape(repository)} PR #{number}</h1>
<p>Saved review runs, newest first. Multiple reports may review the same commit.
A saved report does not necessarily mean its review was posted.</p>
<form><label>Commit <input name="commit" placeholder="Full SHA or prefix" aria-label="Commit hash"></label>
<button type="submit">Filter</button> <a href="./">All reports</a></form>
<p id="filter-status" role="status"></p>
<div class="table-scroll run-history"><table><thead><tr><th>Reviewed</th><th>PR head</th>
<th>Outcome</th><th>Findings</th><th>Formal</th><th>Report</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table></div>
<noscript>Commit filtering requires JavaScript. All reports are listed above.</noscript>
</body></html>
"""


def _latest_label(records):
    if not records or records[0][0] is None:
        return ""
    return "*"


def _date(timestamp):
    if timestamp is None:
        return "Unknown"
    date = datetime.fromtimestamp(timestamp, timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC"
    )
    return date


def _history_style():
    return """body { margin: 2rem auto; padding: 0 1rem; max-width: 90rem; font-size: 16px; }
.run-history tr:target { outline: 2px solid var(--accent); outline-offset: -2px; }
@media (max-width: 750px) {
  .run-history thead { position: absolute; clip-path: inset(50%); }
  .run-history tr:not([hidden]) { display: grid; grid-template-columns: 1fr auto; padding: .75rem; gap: .3rem; border-bottom: 1px solid var(--rule); }
  .run-history td { border: 0; padding: 0; font-size: .875rem; }
  .run-history td:is(:nth-child(1), :nth-child(2), :nth-child(5), :nth-child(6)) { grid-column: 1 / -1; }
  .run-history td:nth-child(2)::before { content: "Head "; }
  .run-history td:nth-child(4)::before { content: "Findings "; }
  .run-history td:nth-child(5)::before { content: "Verification "; }
}
.table-scroll { overflow-x: auto; border: 1px solid var(--border); }
code { font-size: .85em; }
form { margin: 1rem 0; }
.latest { color: var(--amber); font-weight: 700; cursor: help; }
"""


def _search_page():
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Search Ralph reports</title>
<link rel="stylesheet" href="theme.css"><link rel="stylesheet" href="history.css"><script src="theme.js" defer></script><script src="history.js" defer></script></head><body>
{theme.BUTTON}
<a data-back-reviews href="/stats/reviews/">← Reviews</a><h1>Search Ralph reports</h1>
<form><label>PR or commit <input name="q" placeholder="PR number or gui#1049" aria-label="PR number or commit"></label>
<button type="submit">Search</button></form>
<p>You can also search by a commit hash or prefix.</p>
<p id="search-status" role="status"></p>
<div id="search-results"></div>
<noscript>Report search requires JavaScript. Open a PR history by appending its number and a slash to this URL.</noscript>
</body></html>
"""


def _script():
    return """'use strict';
const params = new URLSearchParams(location.search);
const commitInput = document.querySelector('input[name="commit"]');
if (commitInput) {
    const commit = (params.get('commit') || '').trim().toLowerCase();
    commitInput.value = commit;
    if (commit) {
        const valid = /^[0-9a-f]{1,40}$/.test(commit);
        let shown = 0;
        for (const row of document.querySelectorAll('tr[data-commit]')) {
            row.hidden = !valid || !row.dataset.commit.toLowerCase().startsWith(commit);
            if (!row.hidden) shown++;
        }
        document.getElementById('filter-status').textContent = valid
            ? `${shown} report(s) matching ${commit}.`
            : 'Enter a hexadecimal commit hash or prefix.';
    }
}

const searchInput = document.querySelector('input[name="q"]');
if (searchInput) {
    const query = (params.get('q') || '').trim().toLowerCase();
    searchInput.value = query;
    if (query) searchReports(query);
}

async function searchReports(query) {
    const status = document.getElementById('search-status');
    const reference = reviewReference(query);
    const repository = reference?.repo;
    const pr = reference ? Number(reference.number) : null;
    const commit = !reference && /^[0-9a-f]{1,40}$/.test(query) ? query : null;
    if (pr === null && commit === null) {
        status.textContent = 'Enter a PR number or hexadecimal commit hash or prefix.';
        return;
    }
    status.textContent = 'Searching reports…';
    try {
        const response = await fetch('history.json');
        if (!response.ok) throw new Error('Report index unavailable');
        const reports = await response.json();
        const matches = reports.filter(report => (!repository || report.repository_id === repository)
            && (report.pr === pr || (commit !== null && report.head.toLowerCase().startsWith(commit))));
        status.textContent = `${matches.length} report(s) matching ${query}.`;
        const results = document.getElementById('search-results');
        matches.sort((a, b) => (b.timestamp ?? -Infinity) - (a.timestamp ?? -Infinity)
            || b.report_id.localeCompare(a.report_id));
        if (!matches.length) return;
        const scroll = document.createElement('div');
        scroll.className = 'table-scroll';
        const table = document.createElement('table');
        const header = table.createTHead().insertRow();
        for (const title of ['Repository', 'PR', 'Reviewed', 'Commit', 'Outcome', 'Findings', 'Report']) {
            const cell = document.createElement('th');
            cell.textContent = title;
            header.append(cell);
        }
        const body = table.createTBody();
        function link(cell, href, text) {
            const anchor = document.createElement('a');
            anchor.href = href;
            anchor.textContent = text;
            cell.append(anchor);
        }
        for (const report of matches) {
            const row = body.insertRow();
            row.insertCell().textContent = report.repository;
            link(row.insertCell(), report.history_path, `#${report.pr}`);
            const reviewed = row.insertCell();
            reviewed.textContent = report.reviewed;
            if (report.latest) {
                const latest = document.createElement('span');
                latest.className = 'latest';
                latest.title = 'Most recent saved review';
                latest.textContent = report.latest;
                reviewed.append(' ', latest);
            }
            const commitCell = row.insertCell();
            const code = document.createElement('code');
            link(code, `${report.history_path}?commit=${encodeURIComponent(report.head)}`, report.head);
            commitCell.append(code);
            row.insertCell().textContent = report.status;
            row.insertCell().textContent = report.findings;
            const documents = row.insertCell();
            if (report.report_url) link(documents, report.report_url, 'Review report');
            else documents.append('Review report unavailable');
            documents.append(' · ');
            link(documents, report.archive_url, 'Run archive');
        }
        scroll.append(table);
        results.append(scroll);
    } catch (error) {
        status.textContent = 'Could not load the report index. Please try again later.';
    }
}
"""
