import importlib.util
import tempfile
import unittest
from pathlib import Path


class CaptureInstallTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("installer", Path(__file__).resolve().parents[1] / "docker/install_client.py")
        self.install = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.install)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source, self.home = self.root / "source", self.root / "home"
        self.home.mkdir()
        for relative in self.install.FILES.values():
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("new version")
        self.old = self.home / "scripts/capture-douyin.py"
        self.old.parent.mkdir()
        self.old.write_text("prior version")
        self.old_youtube_skill = self.home / "skills/media/youtube-content/SKILL.md"
        self.old_youtube_skill.parent.mkdir(parents=True)
        self.old_youtube_skill.write_text("deployed skill edit that predates this update")

    def deploy(self):
        self.install.install(self.source, self.home)
        return next((self.home / "backups/video-capture-client").iterdir())

    def test_install_and_rollback_preserve_original_and_unrelated_files(self):
        unrelated = self.home / "scripts/transcribe_video_local.py"
        unrelated.write_text("user speech tool")
        backup = self.deploy()
        self.assertEqual(self.old.read_text(), "new version")
        self.assertEqual(self.old_youtube_skill.read_text(), "new version")
        self.assertEqual((backup / "skills/media/youtube-content/SKILL.md").read_text(),
                         "deployed skill edit that predates this update")
        self.install.rollback(backup, self.home)
        self.assertEqual(self.old.read_text(), "prior version")
        self.assertEqual(self.old_youtube_skill.read_text(), "deployed skill edit that predates this update")
        self.assertEqual(unrelated.read_text(), "user speech tool")
        self.assertFalse((self.home / "scripts/extract_video_info.py").exists())
        self.assertFalse((self.home / "scripts/capture-youtube.py").exists())
        self.assertFalse((self.home / "scripts/capture_remote.py").exists())

    def test_rollback_refuses_to_overwrite_later_user_changes(self):
        backup = self.deploy()
        self.old.write_text("user changed this")
        with self.assertRaisesRegex(RuntimeError, "changed after deployment"):
            self.install.rollback(backup, self.home)
        self.assertEqual(self.old.read_text(), "user changed this")

    def test_unchanged_install_creates_no_additional_backup(self):
        import contextlib
        import io
        import json
        self.deploy()
        before = list((self.home / "backups/video-capture-client").iterdir())
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.install.install(self.source, self.home)
        self.assertEqual(list((self.home / "backups/video-capture-client").iterdir()), before)
        self.assertEqual(json.loads(output.getvalue())["installed"], [])
        self.assertIsNone(json.loads(output.getvalue())["backup"])

    def test_install_refuses_symlinked_target(self):
        self.old.unlink()
        self.old.symlink_to(self.root / "outside")
        with self.assertRaisesRegex(RuntimeError, "symlinked target"):
            self.deploy()


if __name__ == "__main__":
    unittest.main()
