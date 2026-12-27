"""Bounded source, diff, commit, blame, and developer-note inspection tools."""

import os
import re
import select
import subprocess
import time
import uuid

from ..errors import ToolFailure
from .git import (
    MAX_FILE_BYTES,
    MAX_FOCUSED_DIFF_BYTES,
    MAX_RANGE_PARTS,
    MAX_REVIEW_BYTES,
    MAX_TOOL_BYTES,
    SHA,
    bounded_git,
    git,
    git_command,
    git_environment,
    has_commit,
    object_git_command,
    path_is_tracked_at,
    tracked_file_at,
    tracked_files_at,
)
from .snapshot import DependencyFile, Gitlink, snapshot_repository


def file_excerpt_at(checkout, commit, path, line, context=30, *, submodules=None):
    if (
        not isinstance(commit, str)
        or not SHA.fullmatch(commit)
        or not isinstance(path, str)
        or "\x00" in path
        or type(line) is not int
        or line < 1
    ):
        return "Invalid file excerpt request."
    try:
        files = (
            snapshot_repository(
                checkout, commit, commit, submodules=submodules
            ).head_files
            if submodules
            else tracked_file_at(checkout, commit, path)
        )
    except subprocess.CalledProcessError:
        return f"{path} is unavailable at {commit}."
    try:
        excerpt = read_file(checkout, files, path, max(1, line - context))
    except ToolFailure as exc:
        excerpt = str(exc)
    return f"{path} at {commit} near line {line}:\n" + excerpt


def find_paths(files, query):
    if (
        not isinstance(query, str)
        or not 1 <= len(query) <= 100
        or "\n" in query
        or "\r" in query
        or "\x00" in query
    ):
        raise ToolFailure(
            "invalid_request", "Path query must be 1 to 100 characters on one line."
        )
    result = ""
    for path in files:
        if query.casefold() not in path.casefold():
            continue
        line = f"{path}\n"
        if len((result + line).encode()) > MAX_TOOL_BYTES:
            return result + "[Results truncated]"
        result += line
    return result or "No matching tracked files."


def read_file(checkout, files, path, start_line):
    if (
        not isinstance(path, str)
        or path not in files
        or not isinstance(start_line, int)
        or isinstance(start_line, bool)
        or start_line < 1
    ):
        raise ToolFailure(
            "invalid_request",
            "Invalid path or line. Only tracked regular files can be read.",
        )
    source = files[path]
    provenance = ""
    if isinstance(source, Gitlink):
        content = f"Subproject commit {source.revision}\n"
    else:
        blob = source
        if isinstance(source, DependencyFile):
            checkout, blob = source.checkout, source.blob
            provenance = f", dependency commit {source.revision}"
        size = int(git(checkout, "cat-file", "-s", blob).strip())
        if size > MAX_FILE_BYTES:
            raise ToolFailure("unavailable", f"File exceeds {MAX_FILE_BYTES} bytes.")
        content = subprocess.run(
            git_command(checkout, "cat-file", "blob", blob),
            check=True,
            capture_output=True,
            timeout=30,
            env=git_environment(),
        ).stdout.decode(errors="replace")
    if "\x00" in content:
        raise ToolFailure("unavailable", "Binary file cannot be read as text.")
    lines = content.splitlines()
    if start_line > len(lines):
        raise ToolFailure("invalid_request", f"{path} has {len(lines)} lines.")
    result = f"{path} ({len(lines)} lines{provenance}):\n"
    for number in range(start_line, min(start_line + 300, len(lines) + 1)):
        line = f"{number}: {lines[number - 1]}\n"
        if len((result + line).encode()) > MAX_TOOL_BYTES:
            break
        result += line
    return result


def read_diff(
    checkout,
    changed_paths,
    base,
    head,
    path,
    start_line,
    *,
    dependencies=(),
    anchors=None,
    base_files=None,
    head_files=None,
    anchors_lock=None,
):
    for dependency in dependencies:
        if isinstance(path, str) and path.startswith(dependency.path + "/"):
            if not dependency.base_sha or not dependency.head_sha:
                raise ToolFailure(
                    "unavailable", "Dependency is absent at one endpoint."
                )
            relative = path[len(dependency.path) + 1 :]
            base_files = tracked_files_at(dependency.checkout, dependency.base_sha)
            head_files = tracked_files_at(dependency.checkout, dependency.head_sha)
            changed = (
                {relative}
                if base_files.get(relative) != head_files.get(relative)
                else set()
            )
            return f"Dependency {dependency.path}:\n" + read_diff(
                dependency.checkout,
                changed,
                dependency.base_sha,
                dependency.head_sha,
                relative,
                start_line,
            )
    if (
        not isinstance(path, str)
        or path not in changed_paths
        or not isinstance(start_line, int)
        or isinstance(start_line, bool)
        or not 1 <= start_line <= 100_000
    ):
        raise ToolFailure("invalid_request", "Invalid changed path or diff line.")
    args = (
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--no-renames",
        f"{base}..{head}",
        "--",
        path,
    )
    return _diff_page(
        checkout,
        args,
        head,
        path,
        start_line,
        anchors=anchors,
        anchors_lock=anchors_lock,
        anchor_path=path,
        anchor_sides={
            side
            for side, ref, files in (
                ("base", base, base_files),
                ("head", head, head_files),
            )
            if (
                path in files
                if files is not None
                else path_is_tracked_at(checkout, ref, path)
            )
        }
        if anchors is not None
        else (),
    )


def _diff_page(
    checkout,
    args,
    revision,
    label,
    start_line,
    *,
    max_bytes=MAX_TOOL_BYTES,
    tool="read_diff",
    anchors=None,
    anchors_lock=None,
    anchor_path=None,
    anchor_sides=(),
    commit=None,
    parent=None,
):
    # Reserve room for the continuation marker instead of dropping the first
    # line that does not fit on a page.
    content_limit = max_bytes - 120
    with object_git_command(checkout, args, revision) as (command, env):
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        result = f"{label} (diff lines from {start_line}):\n"
        found = False
        stopped_early = False
        number, pending = 1, b""
        oversized = False
        old_line = new_line = None
        old_left = new_left = 0
        issued = {}
        deadline = time.monotonic() + 180
        try:
            while True:
                remaining = deadline - time.monotonic()
                if (
                    remaining <= 0
                    or not select.select([process.stdout], [], [], remaining)[0]
                ):
                    raise subprocess.TimeoutExpired(process.args, 180)
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    break
                for piece in chunk.splitlines(keepends=True):
                    if not oversized:
                        pending += piece
                        oversized = len(pending) > MAX_TOOL_BYTES
                    if not piece.endswith(b"\n"):
                        continue
                    text = pending.decode(errors="replace")
                    location = None
                    hunk = re.match(
                        r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", text
                    )
                    if hunk:
                        old_line, old_count, new_line, new_count = hunk.groups()
                        old_line, new_line = int(old_line), int(new_line)
                        old_left = int(old_count) if old_count is not None else 1
                        new_left = int(new_count) if new_count is not None else 1
                    elif old_left or new_left:
                        if (text.startswith("+") and new_left) or (
                            text.startswith("-") and old_left
                        ):
                            side = "head" if text[0] == "+" else "base"
                            location = {
                                "path": anchor_path,
                                "side": side,
                                "line": new_line if side == "head" else old_line,
                            }
                            if side not in anchor_sides:
                                location = None
                            if location is not None and commit is not None:
                                location.update(
                                    side="commit",
                                    commit=commit,
                                    parent=parent if side == "base" else None,
                                )
                        if text.startswith(("-", " ")) and old_left:
                            old_line += 1
                            old_left -= 1
                        if text.startswith(("+", " ")) and new_left:
                            new_line += 1
                            new_left -= 1
                    if number >= start_line:
                        found = True
                        item = f"{number}: " + text
                        anchor_id = (
                            uuid.uuid4().hex
                            if anchors is not None and location
                            else None
                        )
                        if anchor_id:
                            item += f"  Anchor: {anchor_id}\n"
                        if oversized or len((result + item).encode()) > content_limit:
                            if max_bytes == MAX_TOOL_BYTES and (
                                oversized
                                or len(
                                    (
                                        f"{label} (diff lines from {number}):\n" + item
                                    ).encode()
                                )
                                > content_limit
                            ):
                                result += (
                                    f"[Diff line {number} exceeds output limit; "
                                    f"continue at {number + 1} with {tool}]\n"
                                )
                            else:
                                result += f"[Diff continues; continue at {number} with {tool}]\n"
                            stopped_early = True
                            break
                        result += item
                        if anchor_id:
                            issued[anchor_id] = location
                        if number >= start_line + 149:
                            result += f"[Diff continues; continue at {number + 1} with {tool}]\n"
                            stopped_early = True
                            break
                    number += 1
                    pending, oversized = b"", False
                if stopped_early:
                    break
        except BaseException:
            if process.poll() is None:
                process.kill()
            raise
        finally:
            if process.poll() is None and (
                stopped_early or time.monotonic() >= deadline
            ):
                process.kill()
            process.wait(timeout=10)
            process.stdout.close()
        if not stopped_early and process.returncode:
            raise subprocess.CalledProcessError(process.returncode, process.args)
        if anchors is not None:
            if anchors_lock is not None:
                with anchors_lock:
                    anchors.update(issued)
            else:
                anchors.update(issued)
        return result if found else result + "No diff lines."


def search_code(checkout, head, query, *, dependencies=(), side="head"):
    if (
        not isinstance(query, str)
        or not 3 <= len(query) <= 100
        or "\n" in query
        or "\r" in query
        or "\x00" in query
    ):
        raise ToolFailure(
            "invalid_request", "Search query must be 3 to 100 characters on one line."
        )
    output = b""
    sources = [(checkout, head, "")]
    for dependency in dependencies:
        commit = dependency.head_sha if side == "head" else dependency.base_sha
        if commit:
            sources.append((dependency.checkout, commit, dependency.path + "/"))
    for source_checkout, commit, prefix in sources:
        if len(output) >= MAX_TOOL_BYTES:
            break
        try:
            found = bounded_git(
                source_checkout,
                "grep",
                "--no-recurse-submodules",
                "-n",
                "-I",
                "-F",
                "-e",
                query,
                commit,
                "--",
                max_bytes=MAX_TOOL_BYTES - len(output),
            )
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 1:
                raise
            continue
        if prefix:
            found = found.replace(
                (commit + ":").encode(), (commit + ":" + prefix).encode()
            )
        output += found
    if not output:
        return "No matches in tracked text files."
    return output[:MAX_TOOL_BYTES].decode(errors="replace") + (
        "\n[Results truncated]" if len(output) > MAX_TOOL_BYTES else ""
    )


def blame_base(checkout, base_files, base, path, start_line):
    if (
        not isinstance(path, str)
        or path not in base_files
        or not isinstance(start_line, int)
        or isinstance(start_line, bool)
        or not 1 <= start_line <= 100_000
    ):
        raise ToolFailure(
            "invalid_request", "Invalid path or line at the comparison base."
        )
    label = path
    source = base_files[path]
    if isinstance(source, Gitlink):
        raise ToolFailure("unavailable", "Gitlink history requires the parent diff.")
    if isinstance(source, DependencyFile):
        checkout, base, path = source.checkout, source.revision, source.path
    try:
        output = bounded_git(
            checkout,
            "blame",
            "--no-textconv",
            "--no-progress",
            "--line-porcelain",
            "-L",
            f"{start_line},+20",
            base,
            "--",
            path,
            max_bytes=MAX_FILE_BYTES,
            attr_source=base,
        ).decode(errors="replace")
    except subprocess.CalledProcessError:
        raise ToolFailure(
            "unavailable", "No lines at that location in the comparison base."
        )
    summaries = {}
    lines = []
    current = None
    for line in output.splitlines():
        header = re.match(r"^([0-9a-f]{40}) \d+ (\d+)(?: \d+)?$", line)
        if header:
            current = (header.group(1), int(header.group(2)))
        elif line.startswith("summary ") and current:
            summaries[current[0]] = line[8:]
        elif line.startswith("\t") and current:
            lines.append((current[0], current[1], line[1:]))
    result = f"{label} at comparison base {base}:\n"
    for commit, number, content in lines:
        item = f"{number}: {commit} {summaries.get(commit, '')}: {content}\n"
        if len((result + item).encode()) > MAX_TOOL_BYTES:
            return result + "[Results truncated]"
        result += item
    return result if lines else "No blame results."


def read_commit(checkout, base_files, base, commit, path):
    if (
        not isinstance(commit, str)
        or not SHA.fullmatch(commit)
        or not isinstance(path, str)
        or path not in base_files
    ):
        raise ToolFailure(
            "invalid_request", "Invalid commit or path at the comparison base."
        )
    source = base_files[path]
    if isinstance(source, Gitlink):
        raise ToolFailure("unavailable", "Gitlink history requires the parent diff.")
    if isinstance(source, DependencyFile):
        checkout, base, path = source.checkout, source.revision, source.path
    ancestor = subprocess.run(
        git_command(checkout, "merge-base", "--is-ancestor", commit, base),
        capture_output=True,
        timeout=30,
        env=git_environment(),
    )
    if ancestor.returncode:
        raise ToolFailure(
            "invalid_request", "Commit is not an ancestor of the comparison base."
        )
    output = bounded_git(
        checkout,
        "show",
        "--format=fuller",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        commit,
        "--",
        path,
        max_bytes=MAX_TOOL_BYTES,
        attr_source=commit,
    )
    return output[:MAX_TOOL_BYTES].decode(errors="replace") + (
        "\n[Commit output truncated]" if len(output) > MAX_TOOL_BYTES else ""
    )


def pr_commit_revision(checkout, base, head, commit, parent):
    """Resolve a PR member or an explicitly selected direct parent."""
    if not has_commit(checkout, commit):
        raise ToolFailure("invalid_request", "Commit is not in the review range.")
    for endpoint, must_be_ancestor in ((head, True), (base, False)):
        result = subprocess.run(
            git_command(checkout, "merge-base", "--is-ancestor", commit, endpoint),
            capture_output=True,
            check=False,
            timeout=30,
            env=git_environment(),
        )
        if result.returncode not in {0, 1}:
            raise subprocess.CalledProcessError(result.returncode, result.args)
        if (result.returncode == 0) != must_be_ancestor:
            raise ToolFailure("invalid_request", "Commit is not in the review range.")
    if parent is not None:
        if not isinstance(parent, str) or not SHA.fullmatch(parent):
            raise ToolFailure("invalid_request", "Invalid parent commit SHA.")
        parents = git(checkout, "show", "-s", "--format=%P", commit).split()
        if parent not in parents:
            raise ToolFailure(
                "invalid_request", "Revision is not a direct parent of the PR commit."
            )
    return parent or commit


def read_pr_commit_file(checkout, base, head, commit, parent, path, start_line):
    revision = pr_commit_revision(checkout, base, head, commit, parent)
    return read_file(
        checkout, tracked_file_at(checkout, revision, path), path, start_line
    )


def cite_file(
    snapshot, side, path, start_line, end_line=None, *, commit=None, parent=None
):
    """Issue evidence only for source lines returned by this review's read tools."""
    if type(start_line) is not int or start_line < 1:
        raise ToolFailure("invalid_request", "Invalid starting line.")
    if end_line is not None and (type(end_line) is not int or end_line < start_line):
        raise ToolFailure(
            "invalid_request", "Last line must be an integer at or after start_line."
        )
    if side == "commit":
        revision = pr_commit_revision(
            snapshot.checkout,
            snapshot.diff_base_sha,
            snapshot.commit_head_sha,
            commit,
            parent,
        )
        files = tracked_file_at(snapshot.checkout, revision, path)
    elif side in {"head", "base"}:
        files = snapshot.head_files if side == "head" else snapshot.base_files
    else:
        raise ToolFailure("invalid_request", "Invalid source revision.")
    output = read_file(snapshot.checkout, files, path, start_line)
    header, _, body = output.partition("\n")
    count = 150 if end_line is None else min(end_line - start_line + 1, 150)
    lines = body.splitlines()[:count]
    citation_id = uuid.uuid4().hex
    prefix = f"Citation: {citation_id}\n{header}\n"
    while lines and len((prefix + "\n".join(lines) + "\n").encode()) > MAX_TOOL_BYTES:
        lines.pop()
    if not lines:
        raise ToolFailure("invalid_request", "Source line exceeds the read limit.")
    source = {
        "citation_id": citation_id,
        "path": path,
        "side": side,
        "line": start_line,
        "end_line": start_line + len(lines) - 1,
        "excerpt": "\n".join(line.partition(": ")[2] for line in lines),
    }
    if side == "commit":
        source.update(commit=commit, parent=parent)
    lock = getattr(snapshot, "citations_lock", None)
    if lock is not None:
        with lock:
            snapshot.citations[citation_id] = source
    else:
        snapshot.citations[citation_id] = source
    return prefix + "\n".join(lines) + "\n"


def cite_range(
    snapshot, side, path, start_line, end_line=None, *, commit=None, parent=None
):
    """Read a requested range as consecutive parts, each citable on its own."""

    def part(line):
        return cite_file(
            snapshot, side, path, line, end_line, commit=commit, parent=parent
        )

    parts = [part(start_line)]
    while end_line is not None:
        citation_id = parts[-1].splitlines()[0].removeprefix("Citation: ")
        last = snapshot.citations[citation_id]["end_line"]
        if last == end_line:
            break
        if len(parts) == MAX_RANGE_PARTS:
            parts.append(f"Read limit reached; call again from line {last + 1}.\n")
            break
        try:
            parts.append(part(last + 1))
        except ToolFailure as exc:
            parts.append(f"Stopped after line {last}: {exc}\n")
            break
    return "\n".join(parts)


def read_pr_commit(
    checkout,
    base,
    head,
    commit,
    path,
    start_line,
    *,
    dependencies=(),
    anchors=None,
    anchors_lock=None,
):
    """Inspect one pinned PR commit, including changes later reverted by the PR."""
    for dependency in dependencies:
        if isinstance(path, str) and path.startswith(dependency.path + "/"):
            if not dependency.base_sha or not dependency.head_sha:
                raise ToolFailure(
                    "unavailable", "Dependency is absent at one endpoint."
                )
            return f"Dependency {dependency.path}:\n" + read_pr_commit(
                dependency.checkout,
                dependency.base_sha,
                dependency.head_sha,
                commit,
                path[len(dependency.path) + 1 :],
                start_line,
            )
    if (
        not isinstance(commit, str)
        or not SHA.fullmatch(commit)
        or not isinstance(path, str)
        or not path
        or "\x00" in path
        or type(start_line) is not int
        or not 1 <= start_line <= 100_000
    ):
        raise ToolFailure("invalid_request", "Invalid PR commit, path, or diff line.")
    pr_commit_revision(checkout, base, head, commit, None)
    changed = bounded_git(
        checkout,
        "diff-tree",
        "--root",
        "--diff-merges=first-parent",
        "-r",
        "--no-commit-id",
        "--no-renames",
        "--name-only",
        "-z",
        commit,
        "--",
        path,
        max_bytes=MAX_TOOL_BYTES,
        attr_source=commit,
    )
    if path.encode() not in changed.split(b"\x00"):
        raise ToolFailure("invalid_request", "Path was not changed by this PR commit.")
    args = (
        "show",
        "--format=",
        "--diff-merges=first-parent",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        commit,
        "--",
        path,
    )
    anchor_parent = (
        next(
            iter(git(checkout, "rev-list", "--parents", "-n", "1", commit).split()[1:]),
            None,
        )
        if anchors is not None
        else None
    )
    return _diff_page(
        checkout,
        args,
        commit,
        f"{path} at {commit}",
        start_line,
        tool="read_pr_commit",
        anchors=anchors,
        anchors_lock=anchors_lock,
        anchor_path=path,
        commit=commit,
        parent=anchor_parent,
        anchor_sides={
            side
            for side, ref in (("base", anchor_parent), ("head", commit))
            if ref and path_is_tracked_at(checkout, ref, path)
        }
        if anchors is not None
        else (),
    )


_ATX_HEADING = re.compile(r"^(#{1,4})\s+(.+?)(?:\s+#+)?\s*$")
_SETEXT_H1 = re.compile(r"^=+\s*$")
_SETEXT_H2 = re.compile(r"^-+\s*$")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_SETEXT_EXCLUDED = re.compile(r"^(?:>|#|(?:[-*+]|\d+[.)])(?:\s|$)|[-=*_]{3,}\s*$)")


def _markdown_headings(lines):
    headings = []
    fence = None
    index = 0
    while index < len(lines):
        line = lines[index]
        if fence is not None:
            stripped = line.strip()
            if len(stripped) >= fence[1] and set(stripped) == {fence[0]}:
                fence = None
            index += 1
            continue
        fence_match = _FENCE.match(line)
        if fence_match:
            marker, rest = fence_match.groups()
            if marker[0] == "~" or "`" not in rest:
                fence = (marker[0], len(marker))
                index += 1
                continue
        atx = _ATX_HEADING.match(line)
        if atx:
            title = atx.group(2).strip()
            if title.strip("#"):
                headings.append((len(atx.group(1)), title, index + 1))
            index += 1
            continue
        if index + 1 < len(lines) and not line.startswith(("    ", "\t")):
            stripped = line.strip()
            underline = lines[index + 1]
            if stripped and not _SETEXT_EXCLUDED.match(stripped):
                if _SETEXT_H1.match(underline):
                    headings.append((1, stripped, index + 1))
                    index += 2
                    continue
                if _SETEXT_H2.match(underline):
                    headings.append((2, stripped, index + 1))
                    index += 2
                    continue
        index += 1
    return headings


def audit_developer_notes(snapshot):
    checkout, base = snapshot.checkout, snapshot.diff_base_sha
    try:
        raw = bounded_git(
            checkout,
            "show",
            f"{base}:doc/developer-notes.md",
            max_bytes=MAX_FILE_BYTES,
        )
    except subprocess.CalledProcessError:
        return "Developer notes are unavailable at the comparison base."
    content = raw[:MAX_FILE_BYTES].decode(errors="replace")
    lines = content.splitlines()
    total_lines = len(lines)
    headings = _markdown_headings(lines)
    if not headings:
        if len(content.encode()) <= 4000:
            return content
        return (
            f"doc/developer-notes.md ({total_lines} lines, no Markdown headings). "
            "Use read_base_file to inspect if needed."
        )
    entries = [
        f"Index of doc/developer-notes.md ({total_lines} lines). "
        "Use read_base_file to read relevant sections:"
    ]
    for index, (level, title, start_line) in enumerate(headings):
        end_line = next(
            (
                other_start - 1
                for other_level, _, other_start in headings[index + 1 :]
                if other_level <= level
            ),
            total_lines,
        )
        entries.append(
            f"{'  ' * (level - 1)}- {'#' * level} {title} "
            f"(lines {start_line}-{end_line})"
        )
    full = "\n".join(entries)
    if len(full.encode()) <= MAX_TOOL_BYTES:
        return full
    marker = "\n[Developer notes index truncated]"
    limit = MAX_TOOL_BYTES - len(marker.encode())
    kept = [entries[0]]
    size = len(entries[0].encode())
    for entry in entries[1:]:
        entry_bytes = len(entry.encode()) + 1
        if size + entry_bytes > limit:
            break
        kept.append(entry)
        size += entry_bytes
    return "\n".join(kept) + marker


def is_test_path(path):
    return (
        path.startswith(("test/", "tests/", "qa/", "src/test/", "src/wallet/test/"))
        or "/test/" in path
        or "/tests/" in path
    )


def focused_review_input(review, snapshot, name):
    if f"Patch exceeds {MAX_REVIEW_BYTES} input bytes. Use read_diff" not in review:
        return review
    checkout, base, head = snapshot.checkout, snapshot.diff_base_sha, snapshot.head_sha
    paths = sorted(snapshot.changed_paths)
    if name == "tests":
        paths.sort(key=lambda path: not is_test_path(path))
    elif name == "design":
        paths.sort(key=lambda path: is_test_path(path) or path.startswith("doc/"))
    if not paths:
        return review
    # Share the excerpt across paths. A large unit test or generated fixture
    # must not consume all the space before later functional tests are visible.
    allowance = MAX_FOCUSED_DIFF_BYTES // len(paths)
    if allowance < 400 or any(len(path.encode()) + 160 > allowance for path in paths):
        return review + (
            "\nToo many changed paths for useful excerpts. Assign the changed-file "
            "inventory before inspection; use read_diff from line 1 for each "
            "assigned path.\n"
        )
    excerpts = []
    for path in paths:
        args = (
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            f"{base}..{head}",
            "--",
            path,
        )
        excerpts.append(_diff_page(checkout, args, head, path, 1, max_bytes=allowance))
    return review + "\nRelevant diff excerpts by path:\n" + "".join(excerpts)
