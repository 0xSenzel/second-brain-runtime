# Schema 5

Approved notes live at `<Domain>/<Type>/`. The path comes from each note's frontmatter, and
validation enforces it. `docs/REDESIGN_V5.md` holds the design and the review behind it.

## Layout

```
Inbox/                                   unreviewed notes, flat
Tech/{Concepts,Essays,Projects,Prompts,Skills}/        approved, domain: tech
Personal/{Concepts,Essays,Projects,Prompts,Skills}/    approved, domain: personal
Sources/ Maps/ Archive/ Views/ Templates/              unchanged
.brain-schema.json                       {"schema_version": 5, ...}
```

Type folders are created on first use. `Archive/Notes/` stays flat.

## Rules

1. The folder is `approved_folder(domain, type)`. `concept` maps to `Concepts`, `prompt` to
   `Prompts`, `skill` to `Skills`, `project` to `Projects`, `essay` to `Essays`.
2. Frontmatter wins. A revision that changes `domain` or `type` moves the note and keeps its
   stem and id. A hand edit in Obsidian is flagged by `brain validate` (`folder X does not match
   domain/type; expected Y`) and repaired by `brain relocate --apply`.
3. An approved file stem is unique across all approved folders, ignoring case. A new note
   whose title is taken gets ` (2)`. Inbox revisions share a stem with their target by design.
4. A top-level `Notes/` holding `.md` files means the vault is unmigrated. `brain validate`
   lists it under `unmigrated_folders`. Startup never creates or removes it.
5. Search indexes `Tech/**`, `Personal/**` and `Inbox/`. A note under a stray `Notes/` is not
   indexed.

## Commands

| Command | What it does |
|---|---|
| `brain relocate` | Lists approved notes in the wrong folder. Changes nothing. |
| `brain relocate --apply` | Moves them under the vault lock and makes one commit. A move whose target exists, or whose domain or type is invalid, is reported and left alone. |
| `brain migrate-v5 [--dry-run] [--human]` | Prints the plan: moves, counts per folder, blocking problems, stale delete proposals, prose files that mention `Notes/`, `HEAD`. |
| `brain migrate-v5 --apply [--prose]` | Applies the plan. `--prose` rewrites only the layout-table row in `AGENTS.md` and `CLAUDE.md`. |

## Migration from schema 4

`plan` needs stamp 4 (stamp 5 reports "nothing to migrate"). Each `Notes/**/*.md` note must
be `status: approved` with a valid `domain` and `type`. A note it cannot place, or a stem
that clashes with another (case-insensitive), blocks the plan. Nothing is renamed, because
links, map entries and `distilled_note` name notes by stem.

`apply` needs a git repository, a clean tree, stamp 4 and the planned `HEAD`. It takes the
vault lock, runs `git mv` for each note, removes an empty `Notes/`, writes the stamp,
regenerates the maps, and makes one commit: `Migrate vault to schema 5`. Then it marks
pending delete proposals stale (they name `Notes/...` paths; prepare them again) and
reindexes. The reindex keeps each moved note's chunks and vectors. If anything fails before
the commit, it restores the tree to `HEAD` and removes only the folders it created.

Stop the runtime container and pause Obsidian Sync first. A schema 5 runtime refuses writes
to a schema 4 vault, and a schema 4 runtime refuses writes to a schema 5 vault.

## Rollback

`git revert <migration commit>` in the vault restores the old tree byte for byte. A schema 4
runtime does not refuse the reverted vault, so start the old image only after the revert.
Notes approved after the migration sit in `<Domain>/<Type>/`: move them into `Notes/` with
`git mv` in the same revert commit, or the old runtime will not index them.
