"""Repository snapshots, pinned endpoints, submodules, and review packet construction."""

import re
import subprocess
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from .git import (
    MAX_REVIEW_BYTES,
    bounded_git,
    git,
    git_command,
    git_environment,
    release_review_refs,
    resolve_commit,
    tracked_files_at,
    verify_local_objects,
)


@dataclass(frozen=True)
class DependencyFile:
    checkout: Path
    revision: str
    path: str
    blob: str


@dataclass(frozen=True)
class Gitlink:
    revision: str


@dataclass(frozen=True)
class DependencySnapshot:
    path: str
    checkout: Path
    remote: str
    base_sha: str | None
    head_sha: str | None


def validate_submodules(submodules):
    """Dependency paths and remotes come from operator configuration, never a PR."""
    if submodules is None:
        return {}
    if not isinstance(submodules, dict):
        raise ValueError("submodules must map paths to trusted remotes")
    for path, remote in submodules.items():
        if (
            not isinstance(path, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", path)
            or not isinstance(remote, str)
            or not remote
            or remote.startswith("-")
            or any(character.isspace() for character in remote)
        ):
            raise ValueError("Invalid trusted submodule path or remote")
    if any(a != b and b.startswith(a + "/") for a in submodules for b in submodules):
        raise ValueError("Nested configured submodules are not supported")
    return submodules


def gitlinks_at(checkout, revision):
    links = {}
    for entry in git(checkout, "ls-tree", "-r", "-z", revision).split("\x00"):
        if entry:
            metadata, path = entry.split("\t", 1)
            mode, kind, commit = metadata.split()
            if mode == "160000" and kind == "commit":
                links[path] = commit
    return links


def _dependency_checkout(checkout, path):
    root = Path(checkout).resolve()
    child = root / path
    # Never follow a worktree symlink when acquiring a configured dependency.
    if child.resolve() != child or not child.is_relative_to(root):
        raise ValueError("Submodule checkout escapes its configured path")
    return child


def prepare_submodules(checkout, revisions, submodules):
    """Acquire and retain configured gitlinks before entering offline review."""
    submodules = validate_submodules(submodules)
    revisions = [resolve_commit(checkout, revision) for revision in revisions]
    if not submodules:
        return
    if len(revisions) == 2:
        try:
            revisions += git(checkout, "merge-base", "--all", *revisions).splitlines()
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 1:
                raise
    links = [gitlinks_at(checkout, revision) for revision in revisions]
    for path, remote in submodules.items():
        pins = list(dict.fromkeys(link[path] for link in links if path in link))
        if not pins:
            continue
        child = _dependency_checkout(checkout, path)
        if not child.exists():
            child.mkdir(parents=True)
        if child.is_dir() and not any(child.iterdir()):
            git(child, "init", "--template=", "-q")
            git(child, "remote", "add", "origin", remote)
        # rev-parse alone would accept an ordinary directory inside the parent.
        if Path(git(child, "rev-parse", "--show-toplevel").strip()).resolve() != child:
            raise ValueError(f"Submodule {path} is not an initialized repository")
        if git(child, "remote", "get-url", "origin").strip() != remote:
            raise ValueError(f"Submodule {path} origin does not match configuration")
        for commit in pins:
            ref = f"refs/ralph/dependencies/{commit}"
            try:
                resolve_commit(child, commit)
                verify_local_objects(child, commit, commit)
            except ValueError:
                git(
                    child,
                    "fetch",
                    "--no-tags",
                    "--no-filter",
                    "--refetch",
                    "--recurse-submodules=no",
                    remote,
                    f"+{commit}:{ref}",
                )
                verify_local_objects(child, commit, commit)
            git(child, "update-ref", ref, commit)
            if gitlinks_at(child, commit):
                raise ValueError(
                    f"Submodule {path} contains unsupported nested gitlinks"
                )
        # The working checkout is convenient for operators; evidence always reads
        # immutable objects, including the other endpoint's different pin.
        head = links[1 if len(links) > 1 else 0].get(path)
        if head:
            git(child, "checkout", "--no-recurse-submodules", "--detach", head)


def _snapshot_dependencies(checkout, base, head, submodules, base_files, head_files):
    base_links, head_links = gitlinks_at(checkout, base), gitlinks_at(checkout, head)
    dependencies = []
    for path, remote in validate_submodules(submodules).items():
        child = _dependency_checkout(checkout, path)
        pins = (base_links.get(path), head_links.get(path))
        if not any(pins):
            continue
        if git(child, "remote", "get-url", "origin").strip() != remote:
            raise ValueError(f"Submodule {path} origin does not match configuration")
        for commit, files in zip(pins, (base_files, head_files)):
            if commit is None:
                continue
            resolve_commit(child, commit)
            verify_local_objects(child, commit, commit)
            if gitlinks_at(child, commit):
                raise ValueError(
                    f"Submodule {path} contains unsupported nested gitlinks"
                )
            files[path] = Gitlink(commit)
            for relative, blob in tracked_files_at(child, commit).items():
                files[f"{path}/{relative}"] = DependencyFile(
                    child, commit, relative, blob
                )
        dependencies.append(DependencySnapshot(path, child, remote, *pins))
    return tuple(dependencies)


def dependency_provenance(snapshot):
    return [
        {
            "path": item.path,
            "remote": item.remote,
            "base_sha": item.base_sha,
            "head_sha": item.head_sha,
        }
        for item in snapshot.dependencies
    ]


@dataclass(frozen=True)
class RepositorySnapshot:
    checkout: Path
    base_sha: str
    head_sha: str
    merge_base: str | None
    diff_base_sha: str
    head_files: object
    base_files: object
    changed_paths: frozenset[str]
    dependencies: tuple[DependencySnapshot, ...] = ()
    experiment_shell: str | None = None
    pr_head_sha: str | None = None
    citations: dict = field(default_factory=dict, compare=False, repr=False)
    anchors: dict = field(default_factory=dict, compare=False, repr=False)
    citations_lock: threading.Lock = field(
        default_factory=threading.Lock, compare=False, repr=False
    )
    anchors_lock: threading.Lock = field(
        default_factory=threading.Lock, compare=False, repr=False
    )

    @property
    def commit_head_sha(self):
        """The commit inventory ends at the author tip, before any test merge."""
        return self.pr_head_sha or self.head_sha


def snapshot_repository(
    checkout,
    base_sha,
    head_sha,
    *,
    exact_endpoints=False,
    pr_head_sha=None,
    submodules=None,
    experiment_shell=None,
):
    """Build immutable evidence after the caller has retained the endpoint objects."""
    checkout = Path(checkout).resolve()
    base_sha = resolve_commit(checkout, base_sha)
    head_sha = resolve_commit(checkout, head_sha)
    verify_local_objects(checkout, base_sha, head_sha)
    if pr_head_sha is not None:
        pr_head_sha = resolve_commit(checkout, pr_head_sha)
        parents = git(checkout, "show", "-s", "--format=%P", head_sha).split()
        if parents != [base_sha, pr_head_sha]:
            raise ValueError("Test merge parents must be the target tip and PR head")
    try:
        bases = git(
            checkout, "merge-base", "--all", base_sha, pr_head_sha or head_sha
        ).splitlines()
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        bases = []
    merge_base = bases[0] if len(bases) == 1 else None
    if not exact_endpoints and merge_base is None:
        raise ValueError("Branch comparison requires a unique merge base")
    diff_base = base_sha if exact_endpoints or pr_head_sha else merge_base
    head_files = tracked_files_at(checkout, head_sha)
    base_files = tracked_files_at(checkout, diff_base)
    dependencies = (
        _snapshot_dependencies(
            checkout, diff_base, head_sha, submodules, base_files, head_files
        )
        if submodules
        else ()
    )
    changed = git(
        checkout,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--name-only",
        "-z",
        diff_base,
        head_sha,
        "--",
    )
    return RepositorySnapshot(
        checkout,
        base_sha,
        head_sha,
        merge_base,
        diff_base,
        MappingProxyType(head_files),
        MappingProxyType(base_files),
        frozenset(path for path in changed.split("\x00") if path),
        dependencies,
        experiment_shell,
        pr_head_sha=pr_head_sha,
    )


@contextmanager
def pin_snapshot(snapshot):
    """Retain endpoint histories until all work using this snapshot has stopped."""
    prefix = f"refs/ralph/local/{uuid.uuid4().hex}"
    subprocess.run(
        git_command(snapshot.checkout, "update-ref", "--stdin"),
        input=(
            f"start\ncreate {prefix}/base {snapshot.base_sha}\n"
            f"create {prefix}/head {snapshot.head_sha}\nprepare\ncommit\n"
        ),
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
        env=git_environment(),
    )
    try:
        yield snapshot
    finally:
        release_review_refs(snapshot.checkout, prefix)


@contextmanager
def local_snapshot(checkout, target, *, base=None):
    """Resolve local branch/range input once and retain it for a review lifetime."""
    checkout = Path(checkout).resolve()
    try:
        git(checkout, "rev-parse", "--git-dir")
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        raise ValueError("Review path is not a Git repository") from exc
    if not isinstance(target, str) or "..." in target:
        raise ValueError("Use an explicit base..head range or a branch with --base")
    if ".." in target:
        if base is not None or target.count("..") != 1:
            raise ValueError("A range cannot be combined with --base")
        base_ref, head_ref = target.split("..")
        if not base_ref or not head_ref:
            raise ValueError("Both range endpoints must be explicit commits")
        exact = True
    else:
        if base is None:
            raise ValueError("Branch comparison requires --base")
        base_ref, head_ref, exact = base, target, False
    base_sha = resolve_commit(checkout, base_ref)
    head_sha = resolve_commit(checkout, head_ref)
    # Pin before traversing history, so concurrent branch movement cannot unretain it.
    endpoints = RepositorySnapshot(
        checkout,
        base_sha,
        head_sha,
        None,
        base_sha,
        MappingProxyType({}),
        MappingProxyType({}),
        frozenset(),
    )
    with pin_snapshot(endpoints):
        yield snapshot_repository(checkout, base_sha, head_sha, exact_endpoints=exact)


def build_review_input(snapshot, title="", description=""):
    """Return bounded committed review evidence and an optional skip reason."""
    checkout, base, head = snapshot.checkout, snapshot.diff_base_sha, snapshot.head_sha
    commits = bounded_git(
        checkout,
        "log",
        "--reverse",
        "--format=%H%n%B%n%x00",
        "--name-status",
        "--no-renames",
        f"{base}..{snapshot.commit_head_sha}",
        max_bytes=MAX_REVIEW_BYTES,
    ).decode(errors="replace")
    prelude = f"Title: {title}\nDescription:\n{description}\n"
    if snapshot.pr_head_sha:
        prelude += (
            f"PR commits end at {snapshot.pr_head_sha}. The patch compares the "
            f"target tip (base) {base} with the test merge (head) {head}. "
            "Use the merged tree for final code and line references.\n"
        )
    prelude += f"Commits:\n{commits}\n"
    for dependency in snapshot.dependencies:
        prelude += (
            f"\nPinned dependency {dependency.path} from {dependency.remote}: "
            f"base={dependency.base_sha}, head={dependency.head_sha}. "
            f"Read its files and changed-file diffs under {dependency.path}/. "
            "read_pr_commit accepts dependency commits in this pinned range.\n"
        )
    patch = bounded_git(
        checkout,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--binary",
        base,
        head,
        "--",
        max_bytes=MAX_REVIEW_BYTES,
        attr_source=head,
    ).decode(errors="replace")
    review = f"{prelude}Patch:\n{patch}"
    if len(review.encode()) > MAX_REVIEW_BYTES:
        changed = bounded_git(
            checkout,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--numstat",
            "--no-renames",
            base,
            head,
            "--",
            max_bytes=MAX_REVIEW_BYTES,
            attr_source=head,
        ).decode(errors="replace")
        review = (
            f"{prelude}Patch exceeds {MAX_REVIEW_BYTES} input bytes. "
            "Use read_diff to inspect changed files.\n"
            "Changed files (added lines, removed lines, path; - means binary):\n"
            + changed
        )
        if len(review.encode()) > MAX_REVIEW_BYTES:
            return None, f"Review input exceeds {MAX_REVIEW_BYTES} bytes"
    return review, None
