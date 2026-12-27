"""Private JSON objects, addressed by the digest of their uncompressed bytes."""

import gzip
import hashlib
import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile


def _path(root: Path, digest: str) -> Path:
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("invalid artifact digest")
    return root / digest[:2] / f"{digest}.json.gz"


def put(root: Path, value) -> str:
    data = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()
    digest = hashlib.sha256(data).hexdigest()
    path = _path(root, digest)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    # Publish complete files before committing any references in SQLite.
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(gzip.compress(data, compresslevel=1, mtime=0))
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temp.unlink(missing_ok=True)
    return digest


def get(root: Path, digest: str):
    data = gzip.decompress(_path(root, digest).read_bytes())
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("artifact digest mismatch")
    return json.loads(data)
