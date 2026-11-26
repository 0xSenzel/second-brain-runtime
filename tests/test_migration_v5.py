"""Schema 4 -> 5: the flat `Notes/` folder becomes `<Domain>/<Type>/`.

Every property here is about not losing or breaking anything: a dry run writes nothing,
apply is one revertable commit of renames, and any failure puts the tree back.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from second_brain import cli, migrate_v5
from second_brain.migrate_v5 import NEW_LAYOUT_ROW, MigrationError
from second_brain.notes import render_note
from second_brain.service import BrainService

STAMP_V4 = {"schema_version": 4, "domains": ["personal", "tech"],
            "note_types": ["concept", "essay", "project", "prompt", "skill"]}

LAYOUT_ROW = "| `Notes/` | Approved notes, flat |"

NOTES = [
    ("Alpha", "tech", "concept"),
    ("Beta", "tech", "concept"),
    ("Gamma", "tech", "project"),
    ("Diary", "personal", "essay"),
    ("Habit", "personal", "concept"),
]


def git(vault: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=vault, check=True, capture_output=True, text=True,
    ).stdout


def write_note(
    vault: Path, rel: str, name: str, domain: str, note_type: str, overrides: dict | None = None, **extra
) -> None:
    meta = {"id": f"note-{name.lower():0<12}"[:17], "status": "approved", "type": note_type,
            "domain": domain, "title": name, "tags": ["ui"], "sources": [], **extra, **(overrides or {})}
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_note(meta, summary=f"About {name}.", body="", connections=[]), encoding="utf-8")


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    root.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        git(root, *args)
    (root / ".gitignore").write_text(".DS_Store\n.second-brain/\n")
    (root / ".brain-schema.json").write_text(json.dumps(STAMP_V4, indent=2) + "\n")
    for name, domain, note_type in NOTES:
        write_note(root, f"Notes/{name}.md", name, domain, note_type)
    (root / "Inbox").mkdir()
    write_note(root, "Inbox/Pending.md", "Pending", "tech", "concept", status="inbox")
    (root / "Maps").mkdir()
    (root / "Maps" / "UI.md").write_text(
        "---\ntype: map\ntitle: UI\nmap_tags: [ui]\n---\n# UI\n\n"
        "<!-- brain:generated:start -->\n"
        + "\n".join(f"- [[{n}]] — About {n}." for n in sorted(n for n, _, _ in NOTES))
        + "\n<!-- brain:generated:end -->\n"
    )
    (root / "AGENTS.md").write_text(f"# Rules\n\n{LAYOUT_ROW}\n| `Inbox/` | Unreviewed |\n")
    (root / "Home.md").write_text("Approved notes are in `Notes/`.\n")
    proposals = root / ".second-brain" / "delete-proposals"
    proposals.mkdir(parents=True)
    for number, note_path in enumerate(["Notes/Alpha.md", "Tech/Concepts/Zed.md"]):
        (proposals / f"delete-{number}.json").write_text(
            json.dumps({"proposal_id": f"delete-{number}", "status": "pending", "title": "T",
                        "note_path": note_path})
        )
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "schema 4")
    return root


def head(vault: Path) -> str:
    return git(vault, "rev-parse", "HEAD").strip()


def files(vault: Path) -> dict[str, bytes]:
    return {
        p.relative_to(vault).as_posix(): p.read_bytes()
        for p in vault.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(vault).parts
        and ".second-brain" not in p.relative_to(vault).parts
    }


def test_plan_lists_every_move_and_writes_nothing(vault: Path) -> None:
    before = files(vault)

    plan = migrate_v5.plan(vault)
    data = plan.as_dict()

    json.dumps(data)
    assert not data["empty"] and data["blocking"] == []
    assert {m["from"]: m["to"] for m in data["moves"]} == {
        "Notes/Alpha.md": "Tech/Concepts/Alpha.md",
        "Notes/Beta.md": "Tech/Concepts/Beta.md",
        "Notes/Gamma.md": "Tech/Projects/Gamma.md",
        "Notes/Diary.md": "Personal/Essays/Diary.md",
        "Notes/Habit.md": "Personal/Concepts/Habit.md",
    }
    assert data["counts_by_folder"] == {
        "Tech/Concepts": 2, "Tech/Projects": 1, "Personal/Essays": 1, "Personal/Concepts": 1,
    }
    assert data["head"] == head(vault)
    assert [p["note_path"] for p in data["stale_delete_proposals"]] == ["Notes/Alpha.md"]
    assert sorted(data["prose_files"]) == ["AGENTS.md", "Home.md"]
    assert files(vault) == before and git(vault, "status", "--porcelain") == ""


def test_apply_moves_notes_as_one_commit_of_pure_renames(vault: Path) -> None:
    original = head(vault)
    old_files = files(vault)

    result = migrate_v5.apply(migrate_v5.plan(vault))

    assert result["applied"] and result["notes_moved"] == 5
    assert not (vault / "Notes").exists()
    for rel in ("Tech/Concepts/Alpha.md", "Tech/Projects/Gamma.md", "Personal/Essays/Diary.md"):
        assert (vault / rel).is_file()
    assert (vault / "Tech/Concepts/Alpha.md").read_bytes() == old_files["Notes/Alpha.md"]
    assert json.loads((vault / ".brain-schema.json").read_text())["schema_version"] == 5
    assert git(vault, "log", "--format=%s", f"{original}..HEAD").splitlines() == ["Migrate vault to schema 5"]
    assert git(vault, "status", "--porcelain") == ""
    stat = git(vault, "diff", original, "HEAD", "--name-status", "-M").splitlines()
    renames = [line for line in stat if line.startswith("R100")]
    others = sorted(line for line in stat if not line.startswith("R100"))
    assert len(renames) == 5 and others == ["M\t.brain-schema.json"]
    assert (vault / "Maps/UI.md").read_bytes() == old_files["Maps/UI.md"]


def test_a_migrated_vault_passes_schema_5_validation(vault: Path) -> None:
    migrate_v5.apply(migrate_v5.plan(vault))
    service = BrainService(vault)

    service.register_tags(["ui"])
    report = service.validate()

    assert service.schema_mismatch() is None
    assert report["unmigrated_folders"] == [] and report["schema_mismatch"] is None
    assert [f for f in report["findings"] if any(p.startswith("folder ") for p in f["problems"])] == []
    assert report["checked_notes"] == 5


def test_the_index_follows_the_moved_notes(vault: Path) -> None:
    result = migrate_v5.apply(migrate_v5.plan(vault))

    assert result["index"]["approved_notes"] == 5 and result["index"]["inbox_notes"] == 1


def test_pending_delete_proposals_are_marked_stale(vault: Path) -> None:
    result = migrate_v5.apply(migrate_v5.plan(vault))

    proposals = vault / ".second-brain" / "delete-proposals"
    stale = json.loads((proposals / "delete-0.json").read_text())
    untouched = json.loads((proposals / "delete-1.json").read_text())
    assert stale["status"] == "stale" and "schema 5" in stale["stale_reason"]
    assert untouched["status"] == "pending"
    assert result["stale_delete_proposals_marked"] == 1


def test_a_second_plan_after_apply_has_nothing_to_migrate(vault: Path) -> None:
    migrate_v5.apply(migrate_v5.plan(vault))

    again = migrate_v5.plan(vault)

    assert again.as_dict()["empty"] and "already on schema 5" in again.message
    assert migrate_v5.apply(again)["applied"] is False


def test_a_dirty_tree_is_refused(vault: Path) -> None:
    planned = migrate_v5.plan(vault)
    (vault / "scratch.md").write_text("draft")

    with pytest.raises(MigrationError, match="uncommitted"):
        migrate_v5.apply(planned)
    assert (vault / "Notes/Alpha.md").exists()


def test_a_head_change_between_plan_and_apply_is_refused(vault: Path) -> None:
    planned = migrate_v5.plan(vault)
    (vault / "Home.md").write_text("changed\n")
    git(vault, "commit", "-qam", "edit")

    with pytest.raises(MigrationError, match="changed since the plan"):
        migrate_v5.apply(planned)
    assert (vault / "Notes/Alpha.md").exists()


def test_a_non_git_vault_is_refused(vault: Path) -> None:
    planned = migrate_v5.plan(vault)
    for child in (vault / ".git").iterdir():
        subprocess.run(["rm", "-rf", str(child)], check=True)
    (vault / ".git").rmdir()

    with pytest.raises(MigrationError, match="not a git repository"):
        migrate_v5.apply(planned)


@pytest.mark.parametrize("stamp", [3, 6, None])
def test_the_wrong_stamp_is_refused(vault: Path, stamp: int | None) -> None:
    path = vault / ".brain-schema.json"
    if stamp is None:
        path.unlink()
    else:
        path.write_text(json.dumps({"schema_version": stamp}))
    git(vault, "add", "-A")
    git(vault, "commit", "-qm", "stamp")

    if stamp == 6:
        assert migrate_v5.plan(vault).as_dict()["empty"]
    else:
        with pytest.raises(MigrationError, match="schema 4"):
            migrate_v5.plan(vault)


def test_a_case_insensitive_stem_clash_blocks_and_changes_nothing(vault: Path) -> None:
    (vault / "Notes" / "Sub").mkdir()
    write_note(vault, "Notes/Sub/alpha.md", "alpha", "personal", "concept", id="note-other0000001")
    git(vault, "add", "-A")
    git(vault, "commit", "-qm", "clash")
    before = files(vault)

    planned = migrate_v5.plan(vault)

    assert planned.blocking and "alpha" in planned.blocking[0].lower()
    with pytest.raises(MigrationError, match="blocking"):
        migrate_v5.apply(planned)
    assert files(vault) == before


def test_an_approved_note_already_at_the_target_stem_blocks(vault: Path) -> None:
    write_note(vault, "Tech/Concepts/Alpha.md", "Alpha", "tech", "concept", id="note-elsewhere01")
    git(vault, "add", "-A")
    git(vault, "commit", "-qm", "occupied")

    blocking = migrate_v5.plan(vault).blocking

    assert len(blocking) == 1 and "Tech/Concepts/Alpha.md" in blocking[0] and "Notes/Alpha.md" in blocking[0]


@pytest.mark.parametrize(
    ("meta", "fragment"),
    [
        ({"domain": "work"}, "domain"),
        ({"type": "recipe"}, "type"),
        ({"status": "inbox"}, "status"),
    ],
)
def test_a_note_that_cannot_be_placed_blocks(vault: Path, meta: dict, fragment: str) -> None:
    write_note(vault, "Notes/Odd.md", "Odd", "tech", "concept", meta, id="note-odd000000001")
    git(vault, "add", "-A")
    git(vault, "commit", "-qm", "odd")

    blocking = migrate_v5.plan(vault).blocking

    assert len(blocking) == 1 and blocking[0].startswith("Notes/Odd.md") and fragment in blocking[0]


def test_a_note_without_frontmatter_blocks(vault: Path) -> None:
    (vault / "Notes" / "Bare.md").write_text("# Bare\n")
    git(vault, "add", "-A")
    git(vault, "commit", "-qm", "bare")

    assert any("frontmatter" in problem for problem in migrate_v5.plan(vault).blocking)


def test_notes_in_a_subfolder_are_flattened_by_stem(vault: Path) -> None:
    (vault / "Notes" / "Sub").mkdir()
    git(vault, "mv", "Notes/Beta.md", "Notes/Sub/Beta.md")
    git(vault, "commit", "-qm", "sub")

    migrate_v5.apply(migrate_v5.plan(vault))

    assert (vault / "Tech/Concepts/Beta.md").is_file() and not (vault / "Notes").exists()


def test_notes_is_kept_with_a_warning_when_it_holds_something_else(vault: Path) -> None:
    (vault / "Notes" / "diagram.png").write_bytes(b"png")
    git(vault, "add", "-A")
    git(vault, "commit", "-qm", "attachment")

    planned = migrate_v5.plan(vault)
    result = migrate_v5.apply(planned)

    assert any("diagram.png" in warning for warning in planned.warnings)
    assert (vault / "Notes/diagram.png").exists() and result["applied"]
    assert not list((vault / "Notes").glob("*.md"))


def test_a_failure_after_half_the_moves_restores_the_original_tree(vault: Path, monkeypatch) -> None:
    original = head(vault)
    before = files(vault)
    real = migrate_v5._git_mv
    calls: list[str] = []

    def flaky(root: Path, source: str, target: str) -> None:
        if len(calls) == 3:
            raise RuntimeError("disk on fire")
        calls.append(source)
        real(root, source, target)

    monkeypatch.setattr(migrate_v5, "_git_mv", flaky)

    with pytest.raises(RuntimeError, match="disk on fire"):
        migrate_v5.apply(migrate_v5.plan(vault))

    assert len(calls) == 3
    assert head(vault) == original
    assert git(vault, "status", "--porcelain") == ""
    assert files(vault) == before
    assert not (vault / "Tech").exists() and not (vault / "Personal").exists()
    assert json.loads((vault / ".brain-schema.json").read_text())["schema_version"] == 4


def test_a_failure_while_committing_restores_the_original_tree(vault: Path, monkeypatch) -> None:
    before = files(vault)
    real = migrate_v5._git

    def failing(root: Path, *args: str, **kwargs):
        if args[:1] == ("commit",):
            raise RuntimeError("commit exploded")
        return real(root, *args, **kwargs)

    monkeypatch.setattr(migrate_v5, "_git", failing)

    with pytest.raises(RuntimeError, match="commit exploded"):
        migrate_v5.apply(migrate_v5.plan(vault))

    assert files(vault) == before and git(vault, "status", "--porcelain") == ""


def test_git_revert_restores_the_old_tree_byte_for_byte(vault: Path) -> None:
    original = head(vault)
    before = files(vault)
    migrate_v5.apply(migrate_v5.plan(vault))

    git(vault, "revert", "--no-edit", "HEAD")

    assert git(vault, "diff", original) == ""
    assert files(vault) == before


def test_history_follows_a_moved_note(vault: Path) -> None:
    migrate_v5.apply(migrate_v5.plan(vault))

    log = git(vault, "log", "--follow", "--format=%s", "--", "Tech/Concepts/Alpha.md").splitlines()

    assert log == ["Migrate vault to schema 5", "schema 4"]


def test_prose_replaces_only_the_layout_row_in_agents_and_claude(vault: Path) -> None:
    (vault / "CLAUDE.md").write_text(f"# Claude\n\n{LAYOUT_ROW}\n")
    git(vault, "add", "-A")
    git(vault, "commit", "-qm", "claude")

    migrate_v5.apply(migrate_v5.plan(vault), prose=True)

    assert (vault / "AGENTS.md").read_text() == f"# Rules\n\n{NEW_LAYOUT_ROW}\n| `Inbox/` | Unreviewed |\n"
    assert (vault / "CLAUDE.md").read_text() == f"# Claude\n\n{NEW_LAYOUT_ROW}\n"
    assert (vault / "Home.md").read_text() == "Approved notes are in `Notes/`.\n"
    assert git(vault, "status", "--porcelain") == ""


def test_without_prose_the_prose_files_are_left_alone(vault: Path) -> None:
    migrate_v5.apply(migrate_v5.plan(vault))

    assert LAYOUT_ROW in (vault / "AGENTS.md").read_text()


def test_the_cli_dry_runs_by_default_and_applies_on_request(vault: Path) -> None:
    base = ["--vault", str(vault), "migrate-v5"]

    dry = cli.run(cli.parser().parse_args(base))
    assert dry["dry_run"] is True and len(dry["moves"]) == 5 and (vault / "Notes").exists()

    human = cli.run(cli.parser().parse_args([*base, "--dry-run", "--human"]))
    assert isinstance(human, str) and "Tech/Concepts" in human and "Notes/Alpha.md" in human

    done = cli.run(cli.parser().parse_args([*base, "--apply"]))
    assert done["applied"] is True and not (vault / "Notes").exists()
