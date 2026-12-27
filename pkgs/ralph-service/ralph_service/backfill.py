"""Explicit, offline public report recovery from completed durable jobs."""

import argparse
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from ralph.final_comment import SEVERITY_ORDER

from . import config, report


def _legacy_sections(state_dir, report_dir):
    """Identify a unique completed source job for each pre-cutover audit."""
    sections = report_dir / "formal/sections"
    jobs = state_dir / "jobs.sqlite3"
    formal = state_dir / "formal/queue.sqlite3"
    if not jobs.is_file() or not formal.is_file():
        return {}
    with closing(sqlite3.connect(jobs.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("ATTACH DATABASE ? AS audits", (formal.as_uri() + "?mode=ro",))
        rows = db.execute("""
            WITH last_audit AS (
                SELECT repo_id, number, head_sha, max(created_at) AS started
                FROM audits.formal_jobs WHERE source_report_id IS NULL
                GROUP BY repo_id, number, head_sha
            )
            SELECT j.repo_id, j.number, j.head, j.id, j.generation
            FROM last_audit AS a JOIN jobs AS j
              ON j.repo_id = a.repo_id AND j.number = a.number AND j.head = a.head_sha
            WHERE j.status = 'complete'
              AND json_extract(j.review_result, '$.run.status') = 'completed'
              AND NOT coalesce(json_extract(j.review_result, '$.run.skipped'), 0)
              AND json_extract(j.review_result, '$.merge_sha') IS NULL
              AND coalesce(j.completed_at,
                    unixepoch(json_extract(j.review_result, '$.run.review_completed_at'))) <= a.started
            GROUP BY j.repo_id, j.number, j.head HAVING count(*) = 1
        """)
        return {
            (repo, f"{number}-{head}-{job}-{generation}"): sections
            / repo
            / f"{number}-{head}.md"
            for repo, number, head, job, generation in rows
        }


def backfill(
    state_dir,
    report_dir,
    *,
    apply=False,
    refresh=False,
    refresh_existing=False,
    repositories=None,
    report_base_url="/report",
    archive_base_url="/traces",
):
    """Recover paired pages from public snapshots or completed jobs, without inference."""
    repositories = repositories or {}
    report_dir = Path(report_dir)
    database = (Path(state_dir) / "jobs.sqlite3").resolve()
    counts = dict(existing=0, eligible=0, written=0, skipped=0, unrecoverable=0)
    legacy = _legacy_sections(database.parent, report_dir) if refresh_existing else {}
    if refresh_existing:
        counts["formal_migrations"] = 0
        counts["unsupported"] = 0
    errors = []
    saved = set()
    # Public snapshots are authoritative even if the durable job is gone.
    for path in sorted([*report_dir.glob("*.json"), *report_dir.glob("*/*.json")]):
        if path.parent != report_dir and path.parent.name in ("reports", "stats"):
            continue
        relative = path.relative_to(report_dir).with_suffix(".html")
        page = report_dir / "reports" / relative
        if refresh_existing and not page.is_file():
            continue
        try:
            public = json.loads(path.read_text())
            if not isinstance(public, dict) or "report_id" not in public:
                continue
            repository_id = "core" if path.parent == report_dir else path.parent.name
            report_id = path.stem
            saved.add((repository_id, report_id))
            if (
                public["report_id"] != report_id
                or public.get("repository_id", "core") != repository_id
                or not report.REPORT_ID.fullmatch(report_id)
                or not re.fullmatch(r"[a-z][a-z0-9_-]*", repository_id)
                or not isinstance(public.get("pr"), int)
            ):
                raise ValueError("inconsistent public report identity")
            if (
                not refresh
                and not refresh_existing
                and path.with_suffix(".html").is_file()
                and page.is_file()
            ):
                counts["existing"] += 1
                continue
            github_repository = (repositories.get(repository_id) or {}).get(
                "github_repository"
            )
            dest = report.formal_section_path(
                report_dir, repository_id, source_report_id=report_id
            )
            source = legacy.get((repository_id, report_id))
            migrate = (
                source is not None
                and source.is_file()
                and not dest.exists()
                and public.get("status") == "completed"
                and not public.get("merge_sha")
                and source.stem == f"{public['pr']}-{public.get('head')}"
            )
            formal_section = None
            if migrate:
                formal_section = source.read_text()
            elif dest.is_file():
                formal_section = dest.read_text()
            if (
                not formal_section
                and page.is_file()
                and 'id="formal-verification"' in page.read_text()
            ):
                # Never erase an audit whose source review cannot be established.
                counts["skipped"] += 1
                continue
            if refresh_existing and any(
                item.get("severity") not in SEVERITY_ORDER
                or not (item.get("presented_summary") or "summary" in item)
                for item in public.get("findings") or []
            ):
                # The archived review cannot supply these fields without guessing.
                counts["unsupported"] += 1
                continue
            html = report._html_report(
                public,
                f"{archive_base_url.rstrip('/')}/{relative}",
                f"{archive_base_url.rstrip('/')}/{relative.parent / str(public['pr'])}/",
                github_repository=github_repository,
                formal_section=formal_section,
            )
            if refresh_existing:
                counts["eligible"] += 1
                counts["formal_migrations"] += int(migrate)
                if apply:
                    if migrate:
                        report._write_public_file(dest, formal_section, replace=False)
                    report._write_public_file(
                        page.parent / "report.css",
                        report._report_style(),
                        skip_unchanged=True,
                    )
                    report._write_public_file(page, html, skip_unchanged=True)
                    counts["written"] += 1
                continue
            report._html_archive(public, path.name, report_base_url)
            counts["eligible"] += 1
            if apply:
                report.save_report(
                    report_dir,
                    public["pr"],
                    {},
                    report_id,
                    repository_id=repository_id,
                    github_repository=github_repository,
                    report_base_url=report_base_url,
                    archive_base_url=archive_base_url,
                    refresh=True,
                )
                counts["written"] += 1
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            counts["unrecoverable"] += 1
            errors.append(f"Snapshot {path.name}: {type(exc).__name__}")
    # Do not instantiate JobStore: its constructor performs migrations.
    if not refresh_existing and database.is_file():
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
            rows = db.execute(
                "SELECT id, repo_id, number, generation, head, review_result FROM jobs "
                "WHERE status = 'complete' ORDER BY id"
            )
            for job_id, repository_id, number, generation, head, raw in rows:
                report_id = f"{number}-{head}-{job_id}-{generation}"
                if (repository_id, report_id) in saved:
                    continue
                if not re.fullmatch(
                    r"[a-z][a-z0-9_-]*", repository_id
                ) or not re.fullmatch(r"[0-9]+-[0-9a-f]{40}-[0-9]+-[0-9]+", report_id):
                    counts["unrecoverable"] += 1
                    errors.append(f"Job {job_id}: invalid report identity")
                    continue
                root = (
                    report_dir
                    if repository_id == "core"
                    else report_dir / repository_id
                )
                html_path = root / f"{report_id}.html"
                json_path = root / f"{report_id}.json"
                try:
                    result = json.loads(raw) if raw else None
                    if not isinstance(result, dict):
                        raise ValueError("no saved result")
                    run = result.get("run")
                    if not isinstance(run, dict):
                        raise ValueError("unsupported saved result schema")
                    if run.get("repository_id", repository_id) != repository_id:
                        raise ValueError("saved result belongs to another repository")
                    metadata = repositories.get(repository_id) or {}
                    scope = run.get("review_scope") or {}
                    identity = {
                        "repository_id": repository_id,
                        "repository": run.get("repository")
                        or metadata.get("repository")
                        or repository_id,
                        "github_repository": metadata.get("github_repository"),
                        "repository_url": scope.get("repository")
                        or metadata.get("repository_url"),
                    }
                    if run.get("skipped"):
                        counts["skipped"] += 1
                        continue
                    if (
                        run.get("status") != "completed"
                        or result.get("head_sha") != head
                        or not isinstance(result.get("content"), str)
                        or not result["content"].strip()
                        or not isinstance(result.get("engine"), dict)
                        or not isinstance(result.get("output"), dict)
                    ):
                        raise ValueError("incomplete or inconsistent saved review")
                    if html_path.exists() and not json_path.exists():
                        raise ValueError("existing HTML has no matching public JSON")
                    # A new file mtime is not the date of this historical review.
                    run.setdefault("review_completed_at", "unknown")
                    # Exercise the same allowlisted projection during the dry run.
                    public = report._public_record(
                        number, result, report_id, **identity
                    )
                    report._html_report(public, archive_base_url, archive_base_url)
                    report._html_archive(public, json_path.name, report_base_url)
                    counts["eligible"] += 1
                    if apply:
                        report.save_report(
                            report_dir,
                            number,
                            result,
                            report_id,
                            **identity,
                            report_base_url=report_base_url,
                            archive_base_url=archive_base_url,
                        )
                        counts["written"] += 1
                except (
                    OSError,
                    ValueError,
                    TypeError,
                    KeyError,
                    AttributeError,
                ) as exc:
                    counts["unrecoverable"] += 1
                    errors.append(f"Job {job_id}: {type(exc).__name__}")
    if apply:
        from .history import save_history

        save_history(
            report_dir,
            report_base_url=report_base_url,
            archive_base_url=archive_base_url,
        )
    return {"apply": apply, **counts, "errors": errors}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--report-dir", type=Path, required=True)
    parser.add_argument(
        "--repositories", type=Path, help="Repository registry for historical metadata"
    )
    parser.add_argument("--report-base-url", default="/report")
    parser.add_argument("--archive-base-url", default="/traces")
    parser.add_argument("--apply", action="store_true", help="Write eligible reports")
    refresh = parser.add_mutually_exclusive_group()
    refresh.add_argument(
        "--refresh-existing",
        action="store_true",
        help="Refresh published review pages and bind unambiguous historical formal sections",
    )
    refresh.add_argument(
        "--refresh",
        action="store_true",
        help="Regenerate existing pages from saved snapshots",
    )
    args = parser.parse_args()
    summary = backfill(
        args.state_dir,
        args.report_dir,
        apply=args.apply,
        refresh=args.refresh,
        refresh_existing=args.refresh_existing,
        report_base_url=args.report_base_url,
        archive_base_url=args.archive_base_url,
        repositories=config.load_repositories(args.repositories)
        if args.repositories
        else None,
    )
    print(json.dumps(summary, indent=2))
    return 1 if summary["unrecoverable"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
