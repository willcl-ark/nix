import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ralph import artifacts


class ArtifactTests(unittest.TestCase):
    def test_concurrent_writers_share_one_private_object(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "objects"
            values = [{"z": "💡", "a": []}, {"a": [], "z": "💡"}] * 4
            with ThreadPoolExecutor(max_workers=4) as pool:
                hashes = list(pool.map(lambda v: artifacts.put(root, v), values))
            self.assertEqual(len(set(hashes)), 1)
            self.assertEqual(artifacts.get(root, hashes[0]), values[0])
            files = [p for p in root.rglob("*") if p.is_file()]
            self.assertEqual(len(files), 1)
            self.assertEqual(os.stat(files[0]).st_mode & 0o777, 0o600)

    def test_read_checks_identity_and_rejects_bad_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            digest = artifacts.put(root, {"text": "original"})
            original = next(root.rglob("*.gz"))
            artifacts.put(root, {"text": "other"})
            other = next(p for p in root.rglob("*.gz") if p != original)
            original.write_bytes(other.read_bytes())
            with self.assertRaises(ValueError):
                artifacts.get(root, digest)
            with self.assertRaises(ValueError):
                artifacts.get(root, "../bad")
