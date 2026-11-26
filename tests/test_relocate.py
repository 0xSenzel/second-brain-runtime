"""`brain relocate` repairs approved notes whose folder disagrees with their frontmatter.

Frontmatter wins. The dry run reports and changes nothing; `--apply` moves under the vault
lock and journals one commit.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from second_brain import cli
from second_brain.models import SchemaMismatch
from second_brain.notes import read_note, render_note
from second_brain.service import BrainService


def git(vault: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=vault, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def service(tmp_path: Path) -> BrainService:
    vault = tmp_path / "vault"
    vault.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        git(vault, *args)
    service = BrainService(vault)
    service.register_tags(["ui"])
    git(vault, "add", "-A")
    git(vault, "commit", "-q", "-m", "base")
    return service


def _place(service: BrainService, folder: str, name: str, *, domain: str, note_type: str = "concept") -> Path:
    meta = {"id": f"note-{name.lower().replace(' ', '')[:12]:0<12}", "status": "approved", "type": note_type,
            "domain": domain, "title": name, "tags": ["ui"], "sources": []}
    path = service.vault / folder / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_note(meta, summary="Fine.", body="", connections=[]), encoding="utf-8")
    return path


def _commit_all(service: BrainService) -> None:
    git(service.vault, "add", "-A")
    git(service.vault, "commit", "-q", "-m", "place")


def test_dry_run_lists_misplaced_notes_and_changes_nothing(service: BrainService) -> None:
    _place(service, "Tech/Concepts", "Fine Note", domain="tech")
    wrong = _place(service, "Personal/Concepts", "Strayed", domain="tech")
    _commit_all(service)

    result = service.relocate()

    assert result["applied"] is False
    assert [(m["from"], m["to"]) for m in result["moves"]] == [
        ("Personal/Concepts/Strayed.md", "Tech/Concepts/Strayed.md")
    ]
    assert wrong.exists() and not (service.vault / "Tech/Concepts/Strayed.md").exists()
    assert git(service.vault, "status", "--porcelain") == ""


def test_apply_moves_the_note_commits_once_and_validate_is_clean(service: BrainService) -> None:
    _place(service, "Personal/Concepts", "Strayed", domain="tech")
    _place(service, "Tech/Essays", "Wrong Type", domain="tech")
    _commit_all(service)
    commits = git(service.vault, "rev-list", "--count", "HEAD").strip()

    result = service.relocate(apply=True)

    assert result["applied"] is True and len(result["moves"]) == 2
    assert (service.vault / "Tech/Concepts/Strayed.md").is_file()
    assert (service.vault / "Tech/Concepts/Wrong Type.md").is_file()
    assert not (service.vault / "Personal/Concepts/Strayed.md").exists()
    assert read_note(service.vault / "Tech/Concepts/Strayed.md")[0]["domain"] == "tech"
    assert int(git(service.vault, "rev-list", "--count", "HEAD").strip()) == int(commits) + 1
    assert git(service.vault, "status", "--porcelain") == ""
    assert service.validate()["findings"] == []
    assert service.relocate(apply=True)["moves"] == []


def test_a_target_that_already_exists_blocks_that_move_only(service: BrainService) -> None:
    _place(service, "Tech/Concepts", "Twin", domain="tech")
    clash = _place(service, "Personal/Concepts", "Twin", domain="tech")
    ok = _place(service, "Personal/Concepts", "Movable", domain="tech")
    _commit_all(service)

    result = service.relocate(apply=True)

    assert [m["from"] for m in result["moves"]] == ["Personal/Concepts/Movable.md"]
    assert [b["path"] for b in result["blocked"]] == ["Personal/Concepts/Twin.md"]
    assert clash.exists() and not ok.exists()


def test_an_unreadable_domain_is_reported_not_moved(service: BrainService) -> None:
    odd = _place(service, "Tech/Concepts", "Odd", domain="work")
    _commit_all(service)

    result = service.relocate(apply=True)

    assert result["moves"] == [] and odd.exists()
    assert [b["path"] for b in result["blocked"]] == ["Tech/Concepts/Odd.md"]


def test_relocate_is_refused_on_another_schema(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / ".brain-schema.json").write_text('{"schema_version": 4}')

    with pytest.raises(SchemaMismatch):
        BrainService(vault).relocate(apply=True)


def test_cli_is_a_dry_run_unless_apply_is_given(service: BrainService, capsys) -> None:
    _place(service, "Personal/Concepts", "Strayed", domain="tech")
    _commit_all(service)
    base = ["--vault", str(service.vault), "relocate"]

    dry = cli.run(cli.parser().parse_args(base))
    assert dry["applied"] is False and (service.vault / "Personal/Concepts/Strayed.md").exists()

    done = cli.run(cli.parser().parse_args([*base, "--apply"]))
    assert done["applied"] is True and (service.vault / "Tech/Concepts/Strayed.md").exists()
