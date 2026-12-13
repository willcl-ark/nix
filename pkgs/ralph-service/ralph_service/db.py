"""Shared SQLite connection helpers for ralph-service.

Databases shared across read-only systemd mounts (ReadOnlyPaths on ralph-stats,
ralph-followup, ralph-post-mortem, and ralph-telegram) intentionally remain in
rollback-journal mode rather than WAL mode, because SQLite WAL readers require
write access to create or map the sibling -shm file.
"""

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from urllib.parse import quote

DEFAULT_TIMEOUT = 30


def connect_ro(path, *, timeout=DEFAULT_TIMEOUT, row_factory=sqlite3.Row):
    """Open an existing SQLite database in read-only URI mode."""
    uri = f"file:{quote(str(path), safe='/:')}?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=timeout)
    if row_factory is not None:
        db.row_factory = row_factory
    return db


def connect_rw(
    path, *, timeout=DEFAULT_TIMEOUT, row_factory=sqlite3.Row, isolation_level=""
):
    """Open a SQLite database for reading and writing with a consistent timeout."""
    db = sqlite3.connect(path, timeout=timeout, isolation_level=isolation_level)
    if row_factory is not None:
        db.row_factory = row_factory
    return db


@contextmanager
def readonly(path, *, timeout=DEFAULT_TIMEOUT, row_factory=sqlite3.Row):
    """Context manager yielding a read-only SQLite connection."""
    db = connect_ro(path, timeout=timeout, row_factory=row_factory)
    try:
        yield db
    finally:
        db.close()


@contextmanager
def connection(
    path,
    *,
    write=False,
    timeout=DEFAULT_TIMEOUT,
    row_factory=sqlite3.Row,
    mkdir_mode=None,
):
    """Context manager for read or BEGIN IMMEDIATE write transactions."""
    if write and mkdir_mode is not None:
        Path(path).parent.mkdir(mode=mkdir_mode, parents=True, exist_ok=True)
    db = connect_rw(
        path, timeout=timeout, row_factory=row_factory, isolation_level=None
    )
    try:
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db
        if write:
            db.commit()
    except BaseException:
        if write:
            db.rollback()
        raise
    finally:
        db.close()
