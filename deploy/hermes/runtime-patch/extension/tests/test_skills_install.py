"""The release step that makes the baked repository skills the ones Hermes loads."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import skills_install  # noqa: E402


def skill(root: Path, relative: str, name: str, body: str = "") -> Path:
    folder = root / relative
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test\n---\n{body}\n")
    return folder


class ShadowingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo, self.local, self.backup = root / "repo", root / "local", root / "backup"
        skill(self.repo, "personal/short-video-capture", "short-video-capture")
        skill(self.repo, "media/youtube-content", "youtube-content")

    def test_local_copies_with_a_repo_skill_name_are_moved_aside(self):
        skill(self.local, "personal/short-video-capture", "short-video-capture", "old local copy")
        skill(self.local, "other/renamed-folder", "youtube-content")  # same name, different folder
        keep = skill(self.local, "personal/my-own-skill", "my-own-skill")
        curator = skill(self.local, ".curator_backups/short-video-capture", "short-video-capture")
        moved = skills_install.move_shadowing(self.local, set(skills_install.skill_names(self.repo)), self.backup)
        self.assertEqual(sorted(moved), ["other/renamed-folder", "personal/short-video-capture"])
        self.assertIn("old local copy", (self.backup / "personal/short-video-capture/SKILL.md").read_text())
        # Must stay: an unrelated skill and Hermes's own hidden curator backups.
        self.assertTrue(keep.is_dir())
        self.assertTrue(curator.is_dir())

    def test_a_second_run_moves_nothing(self):
        skill(self.local, "personal/short-video-capture", "short-video-capture")
        names = set(skills_install.skill_names(self.repo))
        skills_install.move_shadowing(self.local, names, self.backup)
        self.assertEqual(skills_install.move_shadowing(self.local, names, self.root_backup()), [])

    def root_backup(self):
        return self.backup.parent / "backup-2"


class ExternalDirTests(unittest.TestCase):
    def run_with(self, current):
        written = []
        changed = skills_install.ensure_external_dir("/opt/video-capture/skills",
                                                    get=lambda: current, set_=written.append)
        return changed, written

    def test_the_folder_is_added_and_existing_folders_are_kept(self):
        changed, written = self.run_with("- /shared/team-skills\n")
        self.assertTrue(changed)
        self.assertEqual(written, ['["/shared/team-skills", "/opt/video-capture/skills"]'])
        self.assertEqual(self.run_with("[]\n")[1], ['["/opt/video-capture/skills"]'])

    def test_nothing_is_written_when_the_folder_is_already_listed(self):
        # Must not change: a second release leaves the config alone.
        self.assertEqual(self.run_with("- /opt/video-capture/skills\n"), (False, []))

    def test_a_malformed_setting_is_refused(self):
        with self.assertRaises(ValueError):
            self.run_with("not-a-list\n")


if __name__ == "__main__":
    unittest.main()
