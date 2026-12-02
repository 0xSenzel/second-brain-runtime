"""Make the repository's skills, baked into the Hermes image, the skills Hermes loads.

release.sh runs this once per release, in the new Hermes image with the data volume mounted:

1. Add the baked skills folder (``/opt/video-capture/skills``) to ``skills.external_dirs``
   through ``hermes config set``, keeping any folders already listed.
2. Move aside every local skill in ``$HERMES_HOME/skills`` whose name matches a baked skill.
   Hermes ranks local skills above external ones by name, so a local copy would hide the
   repository version. Moved copies go to ``$HERMES_HOME/backups/skills-shadowed-STAMP/``;
   nothing is deleted.

Hermes's curator treats external skills as read-only, so the repository stays the source
of truth. Prints a JSON report. Running it again changes nothing.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO_SKILLS = Path(os.environ.get("REPO_SKILLS_DIR", "/opt/video-capture/skills"))
NAME = re.compile(r"\A---\s*\n(?:.*\n)*?name:\s*['\"]?([^'\"\n]+?)['\"]?\s*\n", re.MULTILINE)


def skill_names(root: Path) -> dict[str, Path]:
    """Frontmatter name -> skill folder, for every SKILL.md under ``root`` (hidden folders skipped)."""
    names = {}
    for skill_file in sorted(root.rglob("SKILL.md")):
        relative = skill_file.relative_to(root)
        if any(part.startswith(".") for part in relative.parts) or skill_file.is_symlink():
            continue
        match = NAME.match(skill_file.read_text(encoding="utf-8", errors="replace"))
        if match:
            names[match.group(1).strip()] = skill_file.parent
    return names


def move_shadowing(local_root: Path, repo_names, backup_root: Path) -> list[str]:
    """Move local skills named like a repo skill into ``backup_root``; return their relative paths."""
    moved = []
    if not local_root.is_dir():
        return moved
    for name, folder in skill_names(local_root).items():
        if name not in repo_names or folder.is_symlink():
            continue
        relative = folder.relative_to(local_root)
        target = backup_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(folder), str(target))
        moved.append(str(relative))
    return moved


def hermes_config(*args: str) -> str:
    return subprocess.run(["hermes", "config", *args], check=True, capture_output=True, text=True).stdout


def parse_list(text: str) -> list[str]:
    """Parse ``hermes config get`` output for a list: ``[]`` or one ``- item`` per line."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines in ([], ["[]"]):
        return []
    if not all(line.startswith("- ") for line in lines):
        raise ValueError("skills.external_dirs is not a list")
    return [line[2:].strip().strip("'\"") for line in lines]


def ensure_external_dir(folder: str, get=None, set_=None) -> bool:
    """Add ``folder`` to skills.external_dirs if missing. Returns True when the config changed."""
    get = get or (lambda: hermes_config("get", "skills.external_dirs"))
    set_ = set_ or (lambda value: hermes_config("set", "skills.external_dirs", value))
    current = parse_list(get())
    if folder in current:
        return False
    set_(json.dumps(current + [folder]))
    return True


def main() -> int:
    home = Path(os.environ.get("HERMES_HOME", "/opt/data"))
    repo_names = skill_names(REPO_SKILLS)
    if not repo_names:
        raise SystemExit(f"no skills found in {REPO_SKILLS}")
    changed = ensure_external_dir(str(REPO_SKILLS))
    backup = home / "backups" / f"skills-shadowed-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    moved = move_shadowing(home / "skills", set(repo_names), backup)
    print(json.dumps({"repo_skills": sorted(repo_names), "external_dirs_changed": changed,
                      "moved_local_copies": moved, "backup": str(backup) if moved else None}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
