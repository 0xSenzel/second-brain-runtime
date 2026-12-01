"""Exercise patch installation using temporary trees only."""

import json
from pathlib import Path
import tempfile
import unittest

from apply_runtime import apply, digest


class ApplyRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.context = Path(self.temporary.name) / "context"
        self.root = Path(self.temporary.name) / "root"
        (self.context / "patched").mkdir(parents=True)
        self.target = self.root / "opt/hermes/agent/lease.py"
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b"before\n")
        (self.context / "patched/lease.py").write_bytes(b"after\n")
        self.patch = {"target": "/opt/hermes/agent/lease.py", "before_sha256": digest(b"before\n"),
                      "after_sha256": digest(b"after\n"), "source": "patched/lease.py"}
        self.write_manifest()

    def write_manifest(self, patches=None):
        (self.context / "manifest.json").write_text(json.dumps({"schema": 1, "patches": patches or [self.patch]}))

    def test_wrong_baseline_refuses_without_writing(self):
        self.target.write_bytes(b"unexpected\n")
        with self.assertRaisesRegex(ValueError, "baseline checksum mismatch"):
            apply(self.context, self.root)
        self.assertEqual(self.target.read_bytes(), b"unexpected\n")

    def test_candidate_checksum_refuses_without_writing(self):
        (self.context / "patched/lease.py").write_bytes(b"tampered\n")
        with self.assertRaisesRegex(ValueError, "candidate checksum mismatch"):
            apply(self.context, self.root)
        self.assertEqual(self.target.read_bytes(), b"before\n")

    def test_repeat_application_does_not_replace_file(self):
        self.assertEqual(apply(self.context, self.root), {"patched": 1, "unchanged": 0})
        before = self.target.stat()
        self.assertEqual(apply(self.context, self.root), {"patched": 0, "unchanged": 1})
        after = self.target.stat()
        self.assertEqual(self.target.read_bytes(), b"after\n")
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
        self.assertEqual(after.st_mode & 0o777, 0o644)

    def test_all_inputs_checked_before_first_write(self):
        bad = dict(self.patch, target="/opt/hermes/agent/other.py")
        (self.target.parent / "other.py").write_bytes(b"unexpected\n")
        self.write_manifest([self.patch, bad])
        with self.assertRaisesRegex(ValueError, "baseline checksum mismatch"):
            apply(self.context, self.root)
        self.assertEqual(self.target.read_bytes(), b"before\n")

    def test_data_or_traversal_targets_are_refused(self):
        for target in ("/opt/data/config.yaml", "/opt/hermes/../../data/config.yaml"):
            with self.subTest(target=target):
                self.patch["target"] = target
                self.write_manifest()
                with self.assertRaises(ValueError):
                    apply(self.context, self.root)

    def test_symlinked_target_is_refused(self):
        self.target.unlink()
        self.target.symlink_to(self.context / "patched/lease.py")
        with self.assertRaisesRegex(ValueError, "symlinked path"):
            apply(self.context, self.root)

    def test_symlinked_source_is_refused(self):
        source = self.context / "patched/lease.py"
        source.unlink()
        source.symlink_to(self.target)
        with self.assertRaisesRegex(ValueError, "symlinked path"):
            apply(self.context, self.root)

    def test_duplicate_target_is_refused_before_writing(self):
        self.write_manifest([self.patch, self.patch])
        with self.assertRaisesRegex(ValueError, "duplicate runtime target"):
            apply(self.context, self.root)
        self.assertEqual(self.target.read_bytes(), b"before\n")


if __name__ == "__main__":
    unittest.main()
