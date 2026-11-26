"""Migrate a schema-4 vault (flat `Notes/`) to schema 5 (`<Domain>/<Type>/`).

`plan` is read-only. `apply` runs only on a clean git tree at the planned HEAD, under the
vault write lock, as `git mv` renames in one commit, so `git revert` undoes it. Nothing is
renamed: links, map entries and `distilled_note` name notes by stem, and a stem clash is a
blocking error to resolve by hand rather than a silent rename.
"""

from __future__ import annotations

import json
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import maps
from .models import (
    APPROVED_ROOTS,
    DOMAINS,
    NOTE_TYPES,
    STATUS_APPROVED,
    VAULT_SCHEMA_FILE,
    approved_folder,
)
from .notes import parse_note
from .vaultio import VaultLock, atomic_write

# Pinned like migrate_v4's: this migration is history and must not follow the current schema.
FROM_SCHEMA = 4
TO_SCHEMA = 5
V4_NOTES_FOLDER = "Notes"
COMMIT_MESSAGE = "Migrate vault to schema 5"
PROPOSAL_FOLDER = Path(".second-brain") / "delete-proposals"
PROSE_FILES = ("AGENTS.md", "CLAUDE.md", "README.md", "Home.md")
# `--prose` rewrites only the layout-table row both agent files carry, and only when it is
# exactly the schema 4 text. Anything else is reported, never guessed at.
PROSE_REWRITE_FILES = ("AGENTS.md", "CLAUDE.md")
OLD_LAYOUT_ROW = "| `Notes/` | Approved notes, flat |"
NEW_LAYOUT_ROW = "| `Tech/`, `Personal/` | Approved notes at `<Domain>/<Type>/`, such as `Tech/Concepts/` |"
JUNK_FILES = {".DS_Store"}
STALE_REASON = "Marked stale by the schema 5 migration: note_path moved. Prepare the deletion again."


class MigrationError(RuntimeError):
    """The vault cannot be migrated, or the plan cannot be applied safely."""


@dataclass
class MigrationPlan:
    vault: str
    head: str | None = None
    message: str = ""
    moves: list[dict[str, str]] = field(default_factory=list)
    counts_by_folder: dict[str, int] = field(default_factory=dict)
    blocking: list[str] = field(default_factory=list)
    stale_delete_proposals: list[dict[str, str]] = field(default_factory=list)
    prose_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stamp: dict[str, Any] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not self.stamp

    def as_dict(self) -> dict[str, Any]:
        return {
            "vault": self.vault,
            "head": self.head,
            "message": self.message,
            "empty": self.is_empty,
            "moves": self.moves,
            "counts_by_folder": self.counts_by_folder,
            "blocking": self.blocking,
            "stale_delete_proposals": self.stale_delete_proposals,
            "prose_files": self.prose_files,
            "warnings": self.warnings,
            "stamp": self.stamp,
        }

    def render(self) -> str:
        """The plan as a table, for `--human`."""
        if self.is_empty:
            return self.message or "Nothing to migrate."
        lines = [f"Schema {FROM_SCHEMA} -> {TO_SCHEMA}: {len(self.moves)} notes move. HEAD {self.head}", ""]
        if self.blocking:
            lines += ["BLOCKING (apply is refused until these are fixed):"]
            lines += [f"  - {problem}" for problem in self.blocking] + [""]
        lines += ["Notes per folder:"]
        lines += [f"  {n:>4}  {f}/" for f, n in sorted(self.counts_by_folder.items())] + [""]
        lines += ["Moves:", *[f"  {m['from']}  ->  {m['to']}" for m in self.moves], ""]
        if self.stale_delete_proposals:
            lines += ["Delete proposals that become stale (prepare them again):"]
            lines += [f"  - {p['proposal_id']}: {p['note_path']}" for p in self.stale_delete_proposals] + [""]
        if self.prose_files:
            lines += [f"Files that still mention Notes/: {', '.join(self.prose_files)}", ""]
        lines += [f"Warning: {w}" for w in self.warnings]
        return "\n".join(lines).rstrip() + "\n"


# -- helpers --


def _git(vault: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    command = [
        "git", "-c", f"safe.directory={vault}", "-c", "user.name=second-brain",
        "-c", "user.email=second-brain@localhost", "-C", str(vault), *args,
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if check and result.returncode != 0:
        raise MigrationError(f"git {' '.join(args)} failed: {(result.stderr or result.stdout).strip()}")
    return result


def _git_mv(vault: Path, source: str, target: str) -> None:
    (vault / target).parent.mkdir(parents=True, exist_ok=True)
    _git(vault, "mv", "--", source, target, check=True)


def _read_stamp(vault: Path) -> int | None:
    path = vault / VAULT_SCHEMA_FILE
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))["schema_version"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else None


def _stale_proposals(vault: Path) -> list[tuple[Path, dict[str, Any]]]:
    folder = vault / PROPOSAL_FOLDER
    found: list[tuple[Path, dict[str, Any]]] = []
    if not folder.is_dir():
        return found
    for path in sorted(folder.glob("*.json")):
        try:
            proposal = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        note_path = str(proposal.get("note_path") or "") if isinstance(proposal, dict) else ""
        if proposal.get("status") == "pending" and note_path.startswith(f"{V4_NOTES_FOLDER}/"):
            found.append((path, proposal))
    return found


# -- plan --


def plan(vault: str | Path) -> MigrationPlan:
    root = Path(vault).resolve()
    stamp = _read_stamp(root)
    result = MigrationPlan(vault=str(root))
    head = _git(root, "rev-parse", "HEAD")
    result.head = head.stdout.strip() if head.returncode == 0 else None
    if stamp is not None and stamp >= TO_SCHEMA:
        result.message = f"Vault is already on schema {stamp}; nothing to migrate."
        return result
    if stamp != FROM_SCHEMA:
        raise MigrationError(
            f"{VAULT_SCHEMA_FILE} must say schema {FROM_SCHEMA} to migrate, found {stamp!r}."
        )

    notes_root = root / V4_NOTES_FOLDER
    candidates: list[tuple[str, str, str]] = []  # (from, folder, stem)
    leftovers: list[str] = []
    if notes_root.is_dir():
        for path in sorted(notes_root.rglob("*")):
            if path.is_dir():
                continue
            rel = path.relative_to(root).as_posix()
            if path.suffix != ".md":
                if path.name not in JUNK_FILES:
                    leftovers.append(rel)
                continue
            problem = _placement_problem(path)
            if isinstance(problem, str):
                result.blocking.append(f"{rel}: {problem}")
                continue
            candidates.append((rel, problem[0], path.stem))

    by_stem: dict[str, list[str]] = defaultdict(list)
    for rel, _, stem in candidates:
        by_stem[stem.casefold()].append(rel)
    for approved in _existing_approved(root):
        by_stem[approved.stem.casefold()].append(approved.relative_to(root).as_posix())
    clashing = {stem for stem, paths in by_stem.items() if len(paths) > 1}
    for stem in sorted(clashing):
        result.blocking.append(f"stem clash (case-insensitive) between {', '.join(sorted(by_stem[stem]))}")
    for rel, folder, stem in candidates:
        target = f"{folder}/{stem}.md"
        if stem.casefold() in clashing:
            continue
        result.moves.append({"id": _note_id(root / rel), "from": rel, "to": target})
    result.counts_by_folder = dict(Counter(move["to"].rsplit("/", 1)[0] for move in result.moves))
    result.warnings += [
        f"{rel} is not a note, so {V4_NOTES_FOLDER}/ will stay in place" for rel in leftovers
    ]
    result.stale_delete_proposals = [
        {"proposal_id": str(p.get("proposal_id") or path.stem), "note_path": str(p["note_path"]),
         "title": str(p.get("title") or "")}
        for path, p in _stale_proposals(root)
    ]
    for name in PROSE_FILES:
        path = root / name
        if path.is_file() and f"{V4_NOTES_FOLDER}/" in path.read_text(encoding="utf-8", errors="replace"):
            result.prose_files.append(name)
    result.message = f"Schema {FROM_SCHEMA} -> {TO_SCHEMA}: {len(result.moves)} notes move."
    result.stamp = {
        "schema_version": TO_SCHEMA,
        "domains": sorted(DOMAINS),
        "note_types": sorted(NOTE_TYPES),
    }
    return result


def _existing_approved(root: Path) -> list[Path]:
    found: list[Path] = []
    for name in APPROVED_ROOTS:
        folder = root / name
        if folder.is_dir():
            found.extend(folder.rglob("*.md"))
    return found


def _placement_problem(path: Path) -> str | tuple[str]:
    """Why a note cannot be placed, or `(folder,)` when it can."""
    if path.is_symlink():
        return "is a symlink"
    try:
        metadata, _ = parse_note(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return "has no readable frontmatter"
    if not isinstance(metadata, dict) or not metadata:
        return "has no readable frontmatter"
    if metadata.get("status") != STATUS_APPROVED:
        return f"status is {metadata.get('status')!r}, not 'approved'"
    domain, note_type = str(metadata.get("domain") or ""), str(metadata.get("type") or "")
    if domain not in DOMAINS:
        return f"domain {domain!r} is not one of {sorted(DOMAINS)}"
    if note_type not in NOTE_TYPES:
        return f"type {note_type!r} is not one of {sorted(NOTE_TYPES)}"
    return (approved_folder(domain, note_type),)


def _note_id(path: Path) -> str:
    try:
        return str(parse_note(path.read_text(encoding="utf-8"))[0].get("id") or "")
    except (OSError, UnicodeError, yaml.YAMLError):
        return ""


# -- apply --


def apply(migration: MigrationPlan, *, prose: bool = False) -> dict[str, Any]:
    root = Path(migration.vault)
    if migration.is_empty:
        return {"applied": False, "message": migration.message or "Nothing to migrate.", "warnings": []}
    if migration.blocking:
        raise MigrationError(
            "The plan has blocking problems; fix them and plan again:\n"
            + "\n".join(f"  - {problem}" for problem in migration.blocking)
        )
    if not (root / ".git").exists() or _git(root, "rev-parse", "--is-inside-work-tree").returncode != 0:
        raise MigrationError(
            "The vault is not a git repository; refusing to migrate without a rollback path."
        )

    warnings = list(migration.warnings)
    created_dirs: list[Path] = []
    written: list[str] = []
    with VaultLock(root):
        # The lock file lives in `.second-brain/`; a vault that does not ignore it would
        # otherwise look dirty because of our own lock.
        status = _git(root, "status", "--porcelain", "--", ".", ":(exclude).second-brain")
        if status.returncode != 0:
            raise MigrationError(f"git status failed: {status.stderr.strip()}")
        if status.stdout.strip():
            raise MigrationError("The vault has uncommitted changes; commit or stash them before migrating.")
        stamp = _read_stamp(root)
        if stamp != FROM_SCHEMA:
            raise MigrationError(f"{VAULT_SCHEMA_FILE} must say schema {FROM_SCHEMA}, found {stamp!r}.")
        if migration.head and _git(root, "rev-parse", "HEAD").stdout.strip() != migration.head:
            raise MigrationError("The vault changed since the plan was made; run plan again.")
        try:
            for move in migration.moves:
                parent = (root / move["to"]).parent
                missing = [p for p in (parent, *parent.parents) if not p.exists() and p != root]
                created_dirs += missing
                _git_mv(root, move["from"], move["to"])
            _remove_notes_folder(root, warnings)
            atomic_write(root / VAULT_SCHEMA_FILE, json.dumps(migration.stamp, indent=2) + "\n")
            written.append(VAULT_SCHEMA_FILE)
            if prose:
                written += _rewrite_prose(root)
            written += [p.relative_to(root).as_posix() for p in maps.regenerate(root)]
            _git(root, "add", "-A", "--", *written, check=True)
            _git(root, "commit", "-q", "-m", COMMIT_MESSAGE, check=True)
        except BaseException:
            _roll_back(root, created_dirs)
            raise
        commit = _git(root, "rev-parse", "HEAD").stdout.strip()

    marked = _mark_stale(root)
    index = _reindex(root, warnings)
    return {
        "applied": True,
        "commit": commit,
        "notes_moved": len(migration.moves),
        "counts_by_folder": migration.counts_by_folder,
        "stale_delete_proposals_marked": marked,
        "prose_rewritten": [name for name in written if name in PROSE_REWRITE_FILES],
        "index": index,
        "warnings": warnings,
    }


def _remove_notes_folder(root: Path, warnings: list[str]) -> None:
    """Remove `Notes/` when only empty folders and junk remain; otherwise keep it, with a warning."""
    notes_root = root / V4_NOTES_FOLDER
    if not notes_root.is_dir():
        return
    for path in notes_root.rglob("*"):
        if path.is_file() and path.name in JUNK_FILES:
            path.unlink()
    for folder in sorted((p for p in notes_root.rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)):
        if not any(folder.iterdir()):
            folder.rmdir()
    if not any(notes_root.iterdir()):
        notes_root.rmdir()
    else:
        warnings.append(f"{V4_NOTES_FOLDER}/ still holds files that are not notes, so it was kept.")


def _rewrite_prose(root: Path) -> list[str]:
    changed: list[str] = []
    for name in PROSE_REWRITE_FILES:
        path = root / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        if OLD_LAYOUT_ROW in text:
            atomic_write(path, text.replace(OLD_LAYOUT_ROW, NEW_LAYOUT_ROW))
            changed.append(name)
    return changed


def _roll_back(root: Path, created_dirs: list[Path]) -> None:
    """The tree was clean when apply began, so HEAD restores everything we touched.

    Only folders this run created are removed: Obsidian Sync or an editor may have written
    elsewhere meanwhile, and that work is not ours to drop.
    """
    _git(root, "reset", "--hard", "HEAD")
    for folder in sorted(set(created_dirs), key=lambda p: -len(p.parts)):
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()


def _mark_stale(root: Path) -> int:
    """Pending delete proposals name `Notes/...`, which no longer exists. Mark them stale.

    The proposal store is gitignored runtime state, so this runs after the commit and is
    not part of the rollback; a failure here must not undo a good migration.
    """
    marked = 0
    for path, proposal in _stale_proposals(root):
        proposal["status"] = "stale"
        proposal["stale_reason"] = STALE_REASON
        try:
            atomic_write(path, json.dumps(proposal, ensure_ascii=False, indent=2) + "\n")
            marked += 1
        except OSError:
            continue
    return marked


def _reindex(root: Path, warnings: list[str]) -> dict[str, Any]:
    """Re-point the index at the new paths. No embedder: moved notes keep their vectors."""
    try:
        from .index import BrainIndex

        result = BrainIndex(root).reindex(embed_vectors=False)
    except Exception as error:  # noqa: BLE001 - the migration is committed; report, do not crash
        warnings.append(f"Reindex failed ({error}); run `brain reindex`.")
        return {}
    return {key: result[key] for key in ("approved_notes", "inbox_notes") if key in result}
