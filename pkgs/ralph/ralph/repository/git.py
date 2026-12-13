"""Low-level Git plumbing, bounded object reads, and revision resolution."""

import atexit
import os
import re
import select
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager

MAX_REVIEW_BYTES = 300_000
MAX_FILE_BYTES = 1_000_000
MAX_TOOL_BYTES = 12_000
MAX_RANGE_PARTS = 3
MAX_FOCUSED_DIFF_BYTES = 80_000
MAX_FOLLOWUP_DIFF_BYTES = 80_000
MAX_FOLLOWUP_PATH_DIFF_BYTES = 20_000
SHA = re.compile(r"^[0-9a-f]{40}$")
BRANCH = re.compile(r"^[A-Za-z0-9._/-]+$")


def git_environment():
    # Never let object reads contact a promisor remote or invoke repository hooks.
    return {
        **os.environ,
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_LITERAL_PATHSPECS": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "LC_ALL": "C",
    }


def git_command(checkout, *args):
    return [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.attributesFile=/dev/null",
        "-C",
        str(checkout),
        *args,
    ]


def git(checkout, *args):
    return subprocess.run(
        git_command(checkout, *args),
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
        env=git_environment(),
    ).stdout


_BARE_GIT_LOCK = threading.Lock()
_BARE_GIT_DIR = None
_OBJECT_DIR_CACHE = {}


def _bare_git_dir():
    global _BARE_GIT_DIR
    with _BARE_GIT_LOCK:
        if _BARE_GIT_DIR is None or not os.path.isdir(_BARE_GIT_DIR):
            directory = tempfile.mkdtemp(prefix="ralph-git-bare-")
            git(directory, "init", "--bare", "--template=", "-q")
            _BARE_GIT_DIR = directory
            atexit.register(shutil.rmtree, directory, True)
        return _BARE_GIT_DIR


def _objects_dir(checkout):
    key = os.path.realpath(str(checkout))
    cached = _OBJECT_DIR_CACHE.get(key)
    if cached and os.path.isdir(cached):
        return cached
    objects = git(
        checkout, "rev-parse", "--path-format=absolute", "--git-path", "objects"
    ).strip()
    _OBJECT_DIR_CACHE[key] = objects
    return objects


@contextmanager
def object_git_command(checkout, args, attr_source):
    if attr_source is None:
        yield git_command(checkout, *args), git_environment()
        return
    # --attr-source selects committed attributes but still reads info/attributes.
    # A shared empty bare metadata directory excludes local overrides and diff drivers.
    objects = _objects_dir(checkout)
    directory = _bare_git_dir()
    env = git_environment()
    env.update(
        GIT_DIR=directory, GIT_COMMON_DIR=directory, GIT_OBJECT_DIRECTORY=objects
    )
    env.pop("GIT_WORK_TREE", None)
    env.pop("GIT_INDEX_FILE", None)
    yield git_command(directory, f"--attr-source={attr_source}", *args), env


def bounded_git(checkout, *args, max_bytes, attr_source=None):
    """Read at most the requested bytes plus one truncation sentinel."""
    with object_git_command(checkout, args, attr_source) as (command, env):
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env
        )
        output = bytearray()
        deadline = time.monotonic() + 180
        try:
            while len(output) <= max_bytes:
                remaining = deadline - time.monotonic()
                if (
                    remaining <= 0
                    or not select.select([process.stdout], [], [], remaining)[0]
                ):
                    raise subprocess.TimeoutExpired(process.args, 180)
                chunk = os.read(
                    process.stdout.fileno(), min(65536, max_bytes + 1 - len(output))
                )
                if not chunk:
                    break
                output.extend(chunk)
        except BaseException:
            if process.poll() is None:
                process.kill()
            raise
        finally:
            if process.poll() is None and (
                len(output) > max_bytes or time.monotonic() >= deadline
            ):
                process.kill()
            process.wait(timeout=10)
            process.stdout.close()
        if len(output) <= max_bytes and process.returncode:
            raise subprocess.CalledProcessError(process.returncode, process.args)
        output = bytes(output)
        return output


def has_commit(checkout, commit):
    if not isinstance(commit, str) or not SHA.fullmatch(commit):
        return False
    return (
        subprocess.run(
            git_command(checkout, "cat-file", "-e", f"{commit}^{{commit}}"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            env=git_environment(),
        ).returncode
        == 0
    )


def diff_between_heads(checkout, old_head, new_head, max_bytes=MAX_FOLLOWUP_DIFF_BYTES):
    if (
        not isinstance(old_head, str)
        or not SHA.fullmatch(old_head)
        or not isinstance(new_head, str)
        or not SHA.fullmatch(new_head)
    ):
        raise ValueError("invalid head SHA")
    output = bounded_git(
        checkout,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        f"{old_head}..{new_head}",
        max_bytes=max_bytes,
        attr_source=new_head,
    )
    return output[:max_bytes].decode(errors="replace") + (
        "\n[Diff truncated]" if len(output) > max_bytes else ""
    )


def diff_path_between_heads(
    checkout, old_head, new_head, path, max_bytes=MAX_FOLLOWUP_PATH_DIFF_BYTES
):
    if (
        not isinstance(old_head, str)
        or not SHA.fullmatch(old_head)
        or not isinstance(new_head, str)
        or not SHA.fullmatch(new_head)
        or not isinstance(path, str)
        or "\x00" in path
    ):
        return "Invalid path diff request."
    output = bounded_git(
        checkout,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        f"{old_head}..{new_head}",
        "--",
        path,
        max_bytes=max_bytes,
        attr_source=new_head,
    )
    return output[:max_bytes].decode(errors="replace") + (
        "\n[Path diff truncated]" if len(output) > max_bytes else ""
    )


def release_review_refs(checkout, ref_prefix):
    """Delete the base and head fetch refs for one finished review attempt."""
    base_ref = f"{ref_prefix}/base"
    head_ref = f"{ref_prefix}/head"
    git(checkout, "check-ref-format", base_ref)
    git(checkout, "check-ref-format", head_ref)
    subprocess.run(
        git_command(checkout, "update-ref", "--stdin"),
        input=f"start\ndelete {base_ref}\ndelete {head_ref}\nprepare\ncommit\n",
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
        env=git_environment(),
    )


def tracked_files(checkout, ref="HEAD"):
    """Map tracked regular paths at a Git object to blob IDs."""
    return tracked_files_at(checkout, ref)


def tracked_files_at(checkout, ref):
    entries = git(checkout, "ls-tree", "-r", "-z", "--full-tree", ref).split("\x00")
    files = {}
    for entry in entries:
        if not entry:
            continue
        metadata, path = entry.split("\t", 1)
        mode, kind, blob = metadata.split()
        if kind == "blob" and mode in {"100644", "100755"}:
            files[path] = blob
    return files


def tracked_file_at(checkout, ref, path):
    """Look up a single tracked regular file blob at ref without walking the full tree."""
    if not isinstance(path, str) or not path or "\x00" in path:
        return {}
    entries = git(checkout, "ls-tree", "-z", "--full-tree", ref, "--", path).split(
        "\x00"
    )
    for entry in entries:
        if not entry:
            continue
        metadata, found_path = entry.split("\t", 1)
        mode, kind, blob = metadata.split()
        if found_path == path and kind == "blob" and mode in {"100644", "100755"}:
            return {found_path: blob}
    return {}


def path_is_tracked_at(checkout, ref, path):
    return path in tracked_file_at(checkout, ref, path)


def resolve_commit(checkout, revision):
    if not isinstance(revision, str) or not revision or revision.startswith("-"):
        raise ValueError("Revision must name an explicit commit")
    result = subprocess.run(
        git_command(
            checkout,
            "-c",
            "core.warnAmbiguousRefs=true",
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{revision}^{{commit}}",
        ),
        capture_output=True,
        text=True,
        timeout=30,
        env=git_environment(),
    )
    if result.returncode or "ambiguous" in result.stderr.lower():
        raise ValueError(
            f"Revision is unavailable, ambiguous, or not a commit: {revision}"
        )
    commit = result.stdout.strip()
    if not SHA.fullmatch(commit):
        raise ValueError("Unsupported Git object ID")
    return commit


def verify_local_objects(checkout, base_sha, head_sha):
    """Require complete reachable trees and history without any object fetching."""
    try:
        if git(checkout, "rev-parse", "--is-shallow-repository").strip() == "true":
            raise ValueError(
                "Local Git history is shallow; acquire complete history first"
            )
        subprocess.run(
            git_command(
                checkout,
                "rev-list",
                "--objects",
                "--quiet",
                "--missing=error",
                base_sha,
                head_sha,
            ),
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=300,
            env=git_environment(),
        )
    except subprocess.CalledProcessError as exc:
        raise ValueError(
            "Local Git objects or history are missing; acquire them first"
        ) from exc
