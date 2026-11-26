# Schema 5 redesign: implementation contract

This file is the shared contract for the schema 5 work. Every step builds against it. If a
step needs to change the contract, it records the change here instead of silently
diverging. `docs/REDESIGN_V4.md` stays as history for schema 4.

## Goals

1. Approved notes live at `<Domain>/<Type>/`, derived from frontmatter `domain` and `type`.
2. Validation enforces that the folder matches the frontmatter. Frontmatter wins.
3. Approved note stems are unique across all approved folders (case-insensitive).
4. Moving a note keeps its identity, its history (`git mv`), and its vectors.
5. Migration from schema 4 is one dry-run-first, locked, single-commit, reversible step.

## Vault layout (schema 5)

```
Inbox/                 unreviewed notes, status: inbox (flat, unchanged)
Tech/{Concepts,Essays,Projects,Prompts,Skills}/        approved notes, domain: tech
Personal/{Concepts,Essays,Projects,Prompts,Skills}/    approved notes, domain: personal
Sources/ Maps/ Archive/ Views/ Templates/              unchanged
.brain-schema.json     {"schema_version": 5, ...}
```

Type folders are created on first use. `Notes/` no longer exists. `Archive/Notes/` stays flat.

## Plan

The text below is the approved review and implementation plan. Steps 1 to 10 are in scope
for the implementation branch. Step 11 (production rollout) needs a separate approval.
Step 12 is optional and not started.


Verdict: **ship with changes.** Option C is sound. The changes below fix coupling that
the design does not mention: `migrate_v4` stamps the current schema, report and
retention code use non-recursive globs on `Notes/`, file-name uniqueness is checked per
folder, and a revision that changes domain or type stays in its old folder.

Paths are relative to the runtime repository
`/Users/senzel/Desktop/codes/second-brain-runtime` unless they start with `vault:`
(`/Users/senzel/Documents/second-brain`).

### 1. Source of truth

- `master` is the source of truth. `redesign/v4` (the `.worktrees/v4` worktree) is an
  ancestor of `master`. `master` adds only README, LICENSE and CI (`git diff --stat
  redesign/v4 master`: 3 files, no `src/` changes). `git log master..redesign/v4` is
  empty.
- `docs/ARCHITECTURE.md:96` says a release ships as "Tag a release, rebuild
  `second-brain-runtime:<tag>`", and Mac clients run the relay from the `master`
  checkout.
- Image `4.0.1` builds from tag `v4.0.1` (commit 72eaaae): `deploy/compose.second-brain.yaml:7,12`
  and `deploy/second-brain/Dockerfile:18,30` clone that tag from GitHub. `v4.0.1` is in
  `master`. Tag `v4.0.2` (128714b) exists and adds only the relay (`src/` diff from
  `v4.0.1` to `master`: `mcp_server.py`, `relay.py`). I could not verify the running image
  digest, because the brief forbids docker commands.
- The `master` working tree has uncommitted edits in `deploy/hermes/approval-plugin/`
  and an untracked `tests/test_hermes_note_command.py`. Do the v5 work in a new
  worktree so those edits stay untouched.

### 2. Design review findings (ordered by severity)

| # | Severity | Finding | Evidence | Fix |
|---|---|---|---|---|
| F1 | High | `migrate_v4` stamps `SCHEMA_VERSION`, not 4. After the bump, `migrate-v4` writes a flat `Notes/` layout and stamps it 5. Its "already migrated" guard also compares with `SCHEMA_VERSION`. | `src/second_brain/migrate_v4.py:32,284,344` | Pin `TO_SCHEMA = 4` and a local `V4_NOTES = "Notes"` in `migrate_v4.py`. |
| F2 | High | The real vault is dirty from experiment (f): `D Notes/How prompt caching reduces token costs.md`, `?? Notes/Essays/`. `migrate_v4.apply` refuses a dirty tree, and `migrate-v5` must refuse it too. | `git status` in the vault; `migrate_v4.py:958-964` | The user restores the file to `Notes/` before rollout. Rehearsal uses a clone, which only has HEAD. |
| F3 | High | `synthesis.report()` reads `vault/"Notes"` with a non-recursive `glob`. After migration, `brain_report` sees 0 approved notes. Today it already misses `Notes/Essays/`. | `synthesis.py:116,156` | Iterate the approved roots recursively. |
| F4 | High | The Hermes retention extension fails closed on any schema other than 4 and globs `Notes` non-recursively. After migration, durable-video retention stops. | `deploy/hermes/runtime-patch/extension/retention.py:103-106,178` | Accept schema 5, scan `Inbox`, `Tech/**`, `Personal/**`, `Archive/Inbox`. Ship it with the Hermes image in the same rollout. |
| F5 | High | `_free_path` checks one folder only. Two approved notes in `Tech/Concepts/` and `Personal/Concepts/` can share a stem, and `[[stem]]` links, map entries and `distilled_note` become ambiguous. The index `title_map` also keys on title. | `service.py:225-233,603`; `index.py:458-460`; `maps.py:61-67` | Make new approved stems unique across all approved folders (case-insensitive). Today 82 approved stems have no duplicates. |
| F6 | Medium | A revision keeps the old path (`dest` = old file). If the inbox note changes domain or type, the approved note lands in the wrong folder. No pending revision does this today (13 pending, 0 differ). | `service.py:592-600` | Compute the target folder, move the file, keep the stem, journal both paths. |
| F7 | Medium | Approved notes have no edit path except a revision, so rule 1 ("moves when either field changes") covers only revisions. A hand edit in Obsidian is flagged, but nothing repairs it. | `service.py` has no approved-note update; vault `CLAUDE.md` forbids silent repair | Add `brain relocate` (dry run by default) that moves flagged notes. Frontmatter wins. |
| F8 | Medium | Startup creates `Notes/` again, because `VAULT_FOLDERS` lists it. `LEGACY_FOLDERS` lists `Personal` and `Tech`, so `validate` reports the new folders as unmigrated (finding f). | `service.py:58-69,73,200-205` | Drop `Notes` from `VAULT_FOLDERS`. Set `LEGACY_FOLDERS = ("Notes", "Reviews")`. |
| F9 | Medium | `FOLDER_FOR_TYPE["concept"] = "Notes"` is the schema-3 map that `migrate_v4` reads. Renaming it to `Concepts` breaks schema-3 migration. | `models.py:23-29,44-46`; `migrate_v4.py:52-53,367` | Add a new `APPROVED_TYPE_FOLDER` map. Leave the schema-3 map unchanged. |
| F10 | Medium | A path move re-embeds every note. `reindex` keys on path, deletes the old node and inserts a new one without vectors. Migration drops vector search for 82 notes until `embed` finishes. | `index.py:409-447` | When `id` and `content_hash` match an existing node, update `path` and keep chunks and vectors. |
| F11 | Medium | `migrate_v4.apply` takes no `VaultLock`. The container, the Obsidian poller (`promote_reviewed`) and Obsidian Sync can write during a migration. | `migrate_v4.py:952-1000`; `api.py:135` | Stop the container first. Take `VaultLock` in `migrate_v5.apply`. Pause Obsidian Sync. |
| F12 | Medium | Rollout order. A v5 runtime on a schema-4 vault refuses writes and indexes no approved notes, because `Notes/` is no longer indexed. The old 4.0.1 gate already refuses writes to a schema-5 vault (`service.py:149` at tag `v4.0.1`), but it would index 0 approved notes. | `service.py:149-160`; `index.py:742-757` | Stop the old container, migrate with the new image as a one-off job, then start the new container. No mixed window. |
| F13 | Medium | Pending delete proposals store `note_path` (`Notes/...`). After migration, `brain_commit_delete` fails safely on them. There are 6 in `vault:.second-brain/delete-proposals/`. | `deletion.py:75,93` | `migrate-v5` lists them in the dry run and marks them stale. The user prepares them again. |
| F14 | Low | The acceptance check "brain_find returns the same 82 approved notes" cannot pass: `brain_find` defaults to `limit=5`. | `mcp_server.py:70` | Compare sorted `(id, status)` sets from the index and from a file scan. |
| F15 | Low | Vault prose names `Notes/`: `vault:AGENTS.md`, `CLAUDE.md`, `README.md`, `Home.md`, and the staged `deploy/vault/AGENTS.md:62`. Hermes skills say approval "moves to `Notes/`". | grep results; `deploy/hermes/skills/.../SKILL.md:24,134`; `runtime-patch/plugin/skills/lifecycle/SKILL.md:60` | Update in the migration commit (vault) and in the runtime repo. |
| F16 | Low | 12 inbox revisions share a stem with their approved target, by design. "File names stay unique" is true for approved notes only. | `ls vault:Inbox` versus `vault:Notes` | Scope the uniqueness rule to approved folders. State it in docs. |
| F17 | Info | The non-recursive glob at `service.py:341` is `_inbox_paths()`. Inbox stays flat, so v5 does not change it. A hand-made subfolder in `Inbox/` is indexed (`index.py:752` uses `rglob`) but never listed or approved. | `service.py:339-341` | Out of scope. Validation could flag it later. |
| F18 | Info | No effect: `Views/Review.base` filters `Inbox` only. `.gitignore` ignores `.second-brain/` only. The Telegram approval plugin only prints `note_path`. Archive keeps flat `Archive/Notes/`. Sources link by stem. | `maps.py:24-25`; `vault:.gitignore`; `deploy/hermes/approval-plugin/__init__.py:111,167` | None. |

Vault facts (2026-11-26, read-only): 82 approved notes: personal/concept 31,
tech/concept 23, tech/project 13, personal/essay 6, tech/prompt 5, personal/project 2,
personal/prompt 1, tech/essay 1. No `skill` notes. 20 inbox files, 13 with `revises`.
The target folders are `Personal/{Concepts,Essays,Projects,Prompts}` and
`Tech/{Concepts,Essays,Projects,Prompts}`.

### 3. Implementation steps

Work in a new worktree: `git worktree add .worktrees/v5 -b v5/layout master`. Run
`uv run pytest` and `uv run ruff check` after every step. Each step ends with a commit.

#### Step 1. Pin `migrate_v4` to schema 4

- Files: `src/second_brain/migrate_v4.py`, `tests/test_migration_v4.py`.
- Change: add `TO_SCHEMA = 4` and `V4_NOTES_FOLDER = "Notes"`. Use them at lines 284,
  344, and every `NOTES_FOLDER` use (414, 443, 567, 569). Remove the imports of
  `SCHEMA_VERSION` and `NOTES_FOLDER`.
- Check: add a test that patches `models.SCHEMA_VERSION = 5` and asserts that a
  migrated schema-3 vault has stamp 4 and a flat `Notes/`. The existing 16 tests pass.

#### Step 2. Layout constants in `models.py`

- Files: `src/second_brain/models.py`, `tests/test_schema.py`.
- Change: set `SCHEMA_VERSION = 5` and add a history line for 5. Add
  `APPROVED_TYPE_FOLDER = {concept: Concepts, prompt: Prompts, skill: Skills, project: Projects, essay: Essays}`,
  `approved_folder(domain, note_type) -> "<Domain>/<Type>"`, and
  `APPROVED_ROOTS = tuple(DOMAIN_FOLDER[d] for d in sorted(DOMAINS))`. Set
  `INDEXED_FOLDERS = (*APPROVED_ROOTS, INBOX_FOLDER)`. Keep `FOLDER_FOR_TYPE` and
  `folder_for` for schema 3 only. Remove `NOTES_FOLDER` from the public set, or rename
  it `V4_NOTES_FOLDER` for migration code. Delete the unused `RETIRED_FOLDERS` and
  `validate_destination`, or point the latter at `approved_folder`.
- Check: `approved_folder("tech", "concept") == "Tech/Concepts"`. Every
  `(domain, type)` pair maps to a unique folder. `grep -rn NOTES_FOLDER src` returns
  only migration modules.

#### Step 3. Service write path

- Files: `src/second_brain/service.py`, `tests/test_inbox.py`, `tests/test_capture.py`,
  `tests/test_schema.py`.
- Change:
  - `VAULT_FOLDERS` drops `Notes` and adds the domain roots. Type folders are
    created on first use.
  - `LEGACY_FOLDERS = ("Notes", "Reviews")`.
  - Add `_approved_notes()`, which iterates `APPROVED_ROOTS` with `rglob`. Use it in
    `_find_by_id`, `_listed_sources` and the `revises` lookup.
  - Add `_free_approved_path(folder, stem)`, which picks the first stem not used by
    any approved note (case-insensitive) and writes it into `folder`.
  - `_promote`, new note: `dest = _free_approved_path(approved_folder(domain, type), stem)`.
  - `_promote`, revision: if `approved_folder(meta.domain, meta.type)` differs from
    the old parent, write to the new folder with the same stem, unlink the old file,
    and journal both paths.
  - Line 159 message: name `brain migrate-v<raw+1>` instead of a fixed `migrate-v4`.
- Check (tests):
  - approve tech/concept → `Tech/Concepts/<stem>.md`;
  - approve personal/essay → `Personal/Essays/`;
  - same title in two domains → second gets `<stem> (2)`;
  - a revision that changes domain moves the file, keeps the stem and the id, and leaves
    `distilled_note` valid;
  - startup does not create `Notes/`;
  - a top-level `Notes/` with a `.md` file is reported in `unmigrated_folders`; `Tech/`
    is not;
  - schema 4 stamp → writes refused, and the message names `migrate-v5`.

#### Step 4. Index scan and vector-preserving moves

- Files: `src/second_brain/index.py`, `tests/test_retrieval.py`, `tests/test_hybrid.py`.
- Change: `_note_files` already loops over `INDEXED_FOLDERS`, so it needs no code
  change. In `reindex`, before the delete loop, pair each vanished path with a new path
  that has the same `id` and `content_hash`. Run `UPDATE nodes SET path=...` for the pair
  and keep its chunks and vectors.
- Check:
  - a note under `Tech/Concepts/` is indexed as approved;
  - a note under a top-level `Notes/` is not indexed;
  - after a file move, `vector_stats()` reports the same embedded chunk count with no
    `embed` call.

#### Step 5. Readers: maps, validation, deletion, synthesis

- Files: `maps.py:68`, `validation.py:56,177,205`, `deletion.py:197,226`,
  `synthesis.py:116,156`, `mcp_server.py:125` (docstring), `api.py` docstrings, and
  tests `test_maps.py`, `test_validation.py`, `test_delete.py`, `test_synthesis.py`,
  `test_end_to_end.py`, `fakes_surface.py`.
- Change: replace each `vault / NOTES_FOLDER` scan with a loop over `APPROVED_ROOTS`
  using `rglob`. `_lint_folder` runs once per approved root and sums the results. Add a
  lint rule: `path.parent` must equal `approved_folder(domain, type)`. The finding text
  is `folder <X> does not match domain/type; expected <Y>`. In `synthesis._read_notes`,
  take a recursive flag for approved roots.
- Check:
  - a note moved by hand from `Tech/Concepts/` to `Personal/Concepts/` produces exactly
    one folder finding (must fail), and a correctly placed note produces none (must
    pass);
  - `report()` counts nested approved notes;
  - deletion finds a note in `Personal/Essays/` and archives it to `Archive/Notes/`;
  - maps list notes from both domains.

#### Step 6. `brain relocate` repair command

- Files: `src/second_brain/service.py` (`relocate(apply: bool)`), `cli.py`, new
  `tests/test_relocate.py`.
- Change: list approved notes whose folder disagrees with their frontmatter. With
  `--apply`, move each one under `VaultLock` with a stem kept unique, regenerate the
  maps, and make one commit. Do not expose it as an MCP tool. The vault rule says to
  report and not repair silently.
- Check: the dry run changes nothing (`git status` is clean). `--apply` moves the
  note, and the next `validate` has no folder finding.

#### Step 7. `migrate_v5.py` and `brain migrate-v5`

- Files: new `src/second_brain/migrate_v5.py`, `cli.py:66-99`, new
  `tests/test_migration_v5.py`.
- Design:
  - `plan(vault)`: needs stamp 4 (stamp 5 → "nothing to migrate", idempotent). Records
    `HEAD`. For each `Notes/**/*.md`, parse the frontmatter and compute
    `approved_folder(domain, type)/<stem>.md`. A missing or invalid domain or type, or a
    non-`approved` status, is a blocking error. Collisions (same target, or a
    case-insensitive stem clash) are blocking errors with no automatic renames, so links
    never break. Lists stale delete proposals. Lists the vault prose files that mention
    `Notes/`.
  - Dry-run output (JSON, and a table with `--human`): `moves: [{id, from, to}]`,
    `counts_by_folder`, `blocking`, `stale_delete_proposals`, `warnings`,
    `head`.
  - `apply(plan)`: needs a git repository, a clean tree, stamp 4 and `HEAD` equal to the
    planned head. Takes `VaultLock`. Runs `git mv` for each move. Removes the empty
    `Notes/`. Writes the stamp `{schema_version: 5, ...}`. Regenerates maps (the text
    should not change, because links are stems). Runs `git add` on the touched paths
    only, then one commit: `Migrate vault to schema 5`. Then reindexes with the
    vector-preserving path. On any exception, run `git reset --hard HEAD` and remove only
    the folders it created, as in `migrate_v4.py:992-1001`.
  - Rollback: `git revert <commit>` on the vault, then redeploy the old image. Document
    that the old runtime does not refuse the reverted schema-4 vault.
  - Prose files (`AGENTS.md`, `CLAUDE.md`, `README.md`, `Home.md`): the plan reports
    them, and a `--prose` option applies text from `deploy/vault/` in the same commit.
    Otherwise update them in a separate commit made through the tools.
- Check (tests):
  - fixture with 3 domains×types → expected paths;
  - a second `plan` after `apply` → nothing to migrate;
  - a dirty tree → refused;
  - a head change between plan and apply → refused;
  - a collision → blocking, and no files change;
  - an injected failure after half the moves → the tree equals the original HEAD;
  - `git revert` restores the old tree byte for byte;
  - `git log --follow` works on a moved note.

#### Step 8. Deploy, Hermes and docs

- Files:
  - `deploy/hermes/runtime-patch/extension/retention.py:4,97-106,178` and
    `extension/tests/test_retention.py`: accept `schema_version in (5,)`, scan approved
    roots recursively, and replace `note["folder"] == "Notes"` with "is under an approved
    root".
  - `deploy/hermes/skills/note-taking/second-brain-knowledge-capture/SKILL.md:24,134`,
    `deploy/hermes/runtime-patch/plugin/skills/lifecycle/SKILL.md:60`,
    `deploy/hermes/runtime-patch/README.md`: say approval moves a note to
    `<Domain>/<Type>/`.
  - `deploy/vault/AGENTS.md:62` and the vault layout table.
  - `docs/ARCHITECTURE.md`, `README.md`, `deploy/README.md`, and a new
    `docs/SCHEMA_V5.md` (short: layout, rules, migration, rollback).
    `docs/REDESIGN_V4.md` stays as history, with one line that points to v5.
  - `scripts/evaluate_retrieval.py:6,82,91`: build fixtures under `Tech/Concepts/`.
- Check: `grep -rn '"Notes"\|Notes/' src deploy scripts docs` hits only migration code
  and history. The retention tests pass with schema 5 and fail closed with schema 4.

#### Step 9. Version and image

- Files: `pyproject.toml` (version), `deploy/compose.second-brain.yaml:7,12`,
  `deploy/second-brain/Dockerfile:1-9,18,30` (comments and default ref).
- Change: tag `v5.0.0` on `master` after the merge. The image tag is
  `second-brain-runtime:5.0.0`.
- Check: CI is green. `docker build` from a local `git archive v5.0.0` export (the
  Dockerfile header documents this) succeeds. `brain doctor` in the image reports
  `schema_version: 5`.

#### Step 10. Rehearsal on a throwaway clone

Run this before any change to the real vault. It touches only `$TMP`.

```sh
TMP=$(mktemp -d)
git clone --no-hardlinks /Users/senzel/Documents/second-brain "$TMP/vault"
git -C "$TMP/vault" config user.email rehearsal@example.invalid
git -C "$TMP/vault" config user.name rehearsal
# Baseline with the old runtime (tag v4.0.2 in a temp worktree), lexical only.
git -C <runtime> worktree add "$TMP/rt4" v4.0.2
(cd "$TMP/rt4" && uv run brain --vault "$TMP/vault" reindex)
(cd "$TMP/rt4" && uv run brain --vault "$TMP/vault" validate) > "$TMP/before-validate.json"
sqlite3 "$TMP/vault/.second-brain/index.sqlite3" \
  "select id,status from nodes order by id" > "$TMP/before-ids.txt"
# Migrate with the v5 branch.
(cd <runtime>/.worktrees/v5 && uv run brain --vault "$TMP/vault" migrate-v5 --dry-run) > "$TMP/plan.json"
(cd <runtime>/.worktrees/v5 && uv run brain --vault "$TMP/vault" migrate-v5 --apply)
```

Set `SECOND_BRAIN_EMBED_MODEL`/`OLLAMA_URL` only if a local Ollama is wanted. The
lexical path is enough for the checks. Use the CLI's own option to turn off
embeddings if one exists; I did not confirm one.

Acceptance (each must hold on the clone):

1. `plan.json`: 82 moves, 0 blocking, counts per folder equal the section 2 vault
   facts, 6 stale delete proposals listed.
2. `find "$TMP/vault/Notes"` fails (folder gone). Every approved file sits at
   `approved_folder(domain, type)`. Check with a script over all `.md` files under
   `Tech/` and `Personal/`.
3. The `select id,status from nodes` output after migration equals
   `before-ids.txt` (82 approved and 20 inbox, plus any map or other rows the baseline
   has).
4. `validate` after migration: the same findings as before, minus path-prefix
   changes. 0 folder findings. `unmigrated_folders == []`. `schema_mismatch == null`.
5. `git -C "$TMP/vault" diff HEAD~1 --stat -M` shows renames only (R100), plus the
   stamp. Map files are unchanged.
6. Approve a test note: capture tech/concept, then approve with the CLI. It lands
   in `Tech/Concepts/`.
7. Move one approved note by hand to the wrong domain folder. `validate` reports one
   folder finding. `relocate --apply` fixes it.
8. A second `migrate-v5 --dry-run` reports nothing to migrate.
9. `git revert --no-edit HEAD~N..` restores a tree equal to the original HEAD
   (`git diff <orig-head>` is empty).
10. The v4.0.2 runtime against the migrated clone: `capture` is refused with the
    newer-schema message.

Delete `$TMP` and the `rt4` worktree afterwards.

#### Step 11. Production rollout

Order, with a stop point after each line:

1. The user restores the experiment in the vault (F2) and confirms `git status` is
   clean. Pause Obsidian Sync on all devices.
2. Build `second-brain-runtime:5.0.0` and the Hermes image with the new retention.py.
   Do not recreate the containers yet.
3. Stop the `second-brain` container (and the Hermes cron that calls retention).
4. Run the migration as a one-off job with the vault mounted:
   `docker run --rm -v <vault>:/vault second-brain-runtime:5.0.0 brain migrate-v5 --dry-run`.
   Review the output, then run it again with `--apply`.
5. Start the `second-brain` container on 5.0.0. Recreate Hermes. Run `brain embed`
   only if `vector_stats` shows missing vectors.
6. Run acceptance checks 2-7 against the live service through the MCP relay. For
   check 6, use a throwaway note. Discard it afterwards, or approve it only with the
   user's approval.
7. Resume Obsidian Sync.

Rollback: stop the container, run `git revert` on the migration commit, and start
image 4.0.1 (or 4.0.2) and the old Hermes image. Notes approved after migration
are in `<Domain>/<Type>/`. Before the revert, move them with `git mv` into `Notes/`
in the same revert commit. Otherwise the old runtime does not index them.

#### Step 12 (optional). Domain, type and tag filters

- Current state: none exist. `brain_find(query, limit)` (`mcp_server.py:70`),
  `brain_ask(query, max_tokens, hops)` (`mcp_server.py:76`), `BrainIndex.search(query,
  limit, hops, include_inbox)` (`index.py:504-512`). The `nodes` table has `note_type`
  but no `domain` or tags column (`index.py:204-214`).
- Size: 2 steps. (a) Add a `domain` column and an `index_version` bump that forces a
  rebuild. Read tags from frontmatter into a `node_tags` table. (b) Thread `domain`,
  `note_type` and `tags` (all optional) through `_search` as SQL filters on candidates,
  plus `api.find/ask`, `mcp_server` and the CLI. Ranking stays unchanged.
- Check: a filter on `domain=tech` returns no personal notes. With no filters, the
  results equal those before the change on the retrieval evaluation set
  (`scripts/evaluate_retrieval.py`).

### 4. Risks, ranked

1. A partial or concurrent write during migration (F11). Mitigation: stop the
   container, pause Sync, use `VaultLock`, use the clean-tree and head checks, and keep
   rollback on exception.
2. `migrate-v4` misstamps after the bump (F1). Mitigation: Step 1 lands first, with
   its test.
3. Hermes retention breaks silently (F4). Mitigation: ship both images in the same
   window, and test retention against the rehearsal clone.
4. Ambiguous links from cross-domain stem clashes (F5). Mitigation: the vault-wide
   unique stem rule, and blocking collisions in the plan.
5. Vector search degrades after migration (F10). Mitigation: vector-preserving
   moves, and a `vector_stats` check.
6. Stale delete proposals (F13). Low impact: they fail closed.

### 5. Effort

12 steps. Steps 1-9 are runtime changes, each one commit with tests. Steps 10-11 are
operations. Step 12 is optional. The largest are Step 3 (service), Step 5 (readers and
lint) and Step 7 (migration). Each is about the size of one `migrate_v4` subsystem.

### 6. Not verified

- The running container's image digest and its build tag. Docker commands were out of
  scope.
- Whether Obsidian resolves an ambiguous `[[stem]]` (inbox revision versus approved
  note) the same way after the move. The links do not change, so I infer it does.
- Whether the CLI has an option to turn embeddings off for the rehearsal.
- How the Hermes cron schedules retention, and so how to pause it during step 11.
