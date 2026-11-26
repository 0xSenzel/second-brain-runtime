"""Maps: generated lists of approved notes, one per set of tags.

A map is a human page with one machine-owned block. Regenerating rewrites only that block,
so the prose around it, which is the part worth writing by hand, is never touched.
Tags are the single source of truth, which is why a note cannot be filed on the wrong map.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml

from .models import APPROVED_ROOTS, MAPS_FOLDER, STATUS_APPROVED, VIEWS_FOLDER
from .notes import map_entry, parse_note, parse_sections
from .vaultio import approved_files, atomic_write

START_MARKER = "<!-- brain:generated:start -->"
END_MARKER = "<!-- brain:generated:end -->"

REVIEW_BASE_PATH = f"{VIEWS_FOLDER}/Review.base"

_REVIEW_BASE: dict[str, Any] = {
    "filters": {"and": ['file.inFolder("Inbox")']},
    "views": [
        {
            "type": "table",
            "name": "Review",
            "order": [
                "file.name",
                "status",
                "type",
                "domain",
                "tags",
                "created",
                "review_problems",
            ],
        }
    ],
}


def write_review_base(vault: Path) -> bool:
    """Create Views/Review.base when missing. Returns True when it wrote the file.

    Never overwrites: the user may have reshaped the table in Obsidian.
    """
    path = Path(vault) / REVIEW_BASE_PATH
    if path.exists():
        return False
    atomic_write(path, yaml.safe_dump(_REVIEW_BASE, sort_keys=False, allow_unicode=True))
    return True


def _map_tags(metadata: dict[str, Any]) -> set[str]:
    raw = metadata.get("map_tags") or []
    return {str(tag) for tag in raw} if isinstance(raw, list) else set()


def _approved_notes(vault: Path, roots: Iterable[str]) -> list[tuple[str, set[str], str]]:
    """(link, tags, first-sentence entry) for every approved note, sorted by link.

    The link is the file stem, not the title: Obsidian resolves [[...]] by file name, and a
    title can differ from it (a clash suffix, characters a file name cannot hold). Two notes
    that share a title would otherwise both link to whichever one Obsidian finds first.
    """
    found: list[tuple[str, set[str], str]] = []
    for path in approved_files(vault, roots):
        try:
            metadata, body = parse_note(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            continue
        if metadata.get("status") != STATUS_APPROVED or metadata.get("type") == "map":
            continue
        summary, _, _ = parse_sections(body)
        link = path.stem
        found.append((link, {str(tag) for tag in metadata.get("tags") or []}, map_entry(link, summary)))
    return sorted(found, key=lambda item: (item[0].casefold(), item[0]))


def _with_block(text: str, entries: list[str]) -> str:
    block = "\n".join([START_MARKER, *entries, END_MARKER])
    start = text.find(START_MARKER)
    end = text.find(END_MARKER, start + 1) if start != -1 else -1
    if start != -1 and end != -1:
        return text[:start] + block + text[end + len(END_MARKER) :]
    return f"{text.rstrip()}\n\n{block}\n"


def regenerate(
    vault: Path, *, only_tags: set[str] | None = None, roots: Iterable[str] = APPROVED_ROOTS
) -> list[Path]:
    """Rewrite the generated block of every map touched by `only_tags` (all when None).

    Returns the map files that actually changed, so the caller can journal exactly those.
    `roots` names the folders that hold approved notes; only the schema 4 migration changes it.
    """
    vault = Path(vault)
    root = vault / MAPS_FOLDER
    if not root.is_dir():
        return []
    notes = _approved_notes(vault, roots)
    changed: list[Path] = []
    for path in sorted(root.rglob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
            metadata, _ = parse_note(text)
        except (OSError, UnicodeError, yaml.YAMLError):
            continue
        tags = _map_tags(metadata)
        if not tags or (only_tags is not None and not tags & set(only_tags)):
            continue
        entries = [entry for title, note_tags, entry in notes if note_tags & tags]
        updated = _with_block(text, entries)
        if updated != text:
            atomic_write(path, updated)
            changed.append(path)
    return changed


def maps_listing(vault: Path, link: str) -> list[Path]:
    """Maps whose generated block currently links `link` (a note's file stem)."""
    root = Path(vault) / MAPS_FOLDER
    hits: list[Path] = []
    if not root.is_dir():
        return hits
    for path in sorted(root.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        start, end = text.find(START_MARKER), text.find(END_MARKER)
        if start != -1 and end != -1 and f"[[{link}]]" in text[start:end]:
            hits.append(path)
    return hits

