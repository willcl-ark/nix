"""Render approved review summaries for pull-request comments."""

from ralph import repository, trace
from ralph.final_comment import render


def merge_location(checkout, head_sha, merge_sha, path, line):
    """Only link a merge line to a demonstrably matching line on the PR."""

    def read_lines(revision):
        blob = repository.tracked_file_at(checkout, revision, path).get(path)
        if not blob:
            return []
        data = repository.bounded_git(
            checkout, "cat-file", "blob", blob, max_bytes=repository.MAX_FILE_BYTES
        )
        if len(data) > repository.MAX_FILE_BYTES or b"\0" in data:
            return []
        return data.splitlines()

    merged = read_lines(merge_sha)
    if type(line) is not int or not 1 <= line <= len(merged):
        return {"head_line": None, "excerpt": ""}
    head = read_lines(head_sha)
    if head == merged:
        return {"head_line": line, "excerpt": ""}
    source = merged[line - 1]
    if source.strip() and head.count(source) == merged.count(source) == 1:
        return {"head_line": head.index(source) + 1, "excerpt": ""}
    excerpt = source.decode(errors="replace")
    if len(excerpt) > 240:
        excerpt = excerpt[:239] + "…"
    return {"head_line": None, "excerpt": excerpt}


def provisional_findings(debug):
    stages = debug.get("stages") or {}
    verifier = stages.get("verifier") or {}
    judge = stages.get("judge") or {}
    if verifier.get("status") != "completed" or judge.get("status") not in {
        "failed",
        "invalid",
    }:
        return []
    # These decisions have passed protocol validation. Raw model output has not.
    return [
        decision["finding"]
        for decision in verifier.get("decisions", [])
        if decision.get("disposition") == "supported"
        and isinstance(decision.get("finding"), dict)
    ]


def prepare_locations(result, checkout):
    """Capture evidence before releasing the checkout, including provisional findings."""
    if not result.get("merge_sha"):
        return
    findings = (trace.findings_export(result) or []) + provisional_findings(
        trace.current_diagnostics(result)
    )
    result["merge_locations"] = {
        f"{item['path']}:{item['line']}": merge_location(
            checkout,
            result["head_sha"],
            result["merge_sha"],
            item["path"],
            item["line"],
        )
        for item in findings
        if item.get("side", "head") == "head" and item.get("path") and item.get("line")
    }


def located_findings(result, findings):
    if not result.get("merge_sha") or not findings:
        return findings
    locations = result.get("merge_locations", {})
    return [
        dict(
            item,
            merge_location=locations.get(f"{item.get('path')}:{item.get('line')}", {}),
        )
        if item.get("side", "head") == "head"
        else item
        for item in findings
    ]


def review_comment(result, *, repository_url=None, bot_config=None):
    tree = "blob"
    if bot_config:
        if bot_config.github_repository:
            repository_url = f"https://github.com/{bot_config.github_repository}"
        else:
            repository_url = bot_config.repository_url.rstrip("/")
            tree = "src/commit"
    identity = result.get("engine", {})
    comment_format = (
        identity["config"]["comment_format"]
        if identity.get("name") == "current"
        else None
    )
    diagnostics = trace.current_diagnostics(result)
    coverage = diagnostics.get("coverage", {})
    limitations = list(coverage.get("limitations", []))
    if (
        coverage.get("status") != "complete"
        or coverage.get("verification", {}).get("status") != "complete"
    ):
        limitations.append("Review coverage was incomplete.")
    concept = diagnostics.get("concept_assessment", {})
    return render(
        located_findings(result, trace.findings_export(result) or []),
        limitations,
        concept.get("summary") if concept.get("status") == "verified" else None,
        backport=result["output"]["exports"].get("backport_assessment"),
        review_memory=trace.review_memory_export(result),
        verification_failed=result["run"].get("status") == "failed",
        comment_format=comment_format,
        review_tier=diagnostics.get("routing", {}).get("selected", {}).get("tier"),
        report_url=result["run"].get("report_url"),
        head_sha=result["head_sha"],
        repository_url=repository_url,
        base_sha=result["base_sha"],
        tree=tree,
        draft=diagnostics.get("routing", {}).get("mode") == "draft",
    )
