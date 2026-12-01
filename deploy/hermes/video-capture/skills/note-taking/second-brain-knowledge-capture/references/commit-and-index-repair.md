# Commit and index repair

Use this when `brain_commit_save` raises after the proposal was explicitly approved. The save path may write the canonical note, source note, maps, and Approved review before the index transaction fails.

## Diagnose before retrying

1. Check whether the pending review still exists or has moved to `Reviews/Approved/`.
2. Read the canonical target and source note. Confirm whether the intended revision already landed.
3. Inspect each named map for the new entry.
4. Do not retry a proposal that is no longer pending; repair the post-write failure instead.

## Common metadata-induced index failure

A map or connection name already wrapped in `[[...]]` can be rendered again and create a malformed path such as:

```text
Maps/[[AI Coding Tools]].md
```

If the correct `Maps/AI Coding Tools.md` also exists, both may carry the same frontmatter ID (`map-ai-coding-tools`). SQLite indexing then fails with:

```text
UNIQUE constraint failed: nodes.id
```

## Repair procedure

1. Enumerate duplicate frontmatter IDs across indexed Markdown notes, excluding review and internal directories.
2. Read every duplicate file. Identify the canonical path and whether unique content must be merged.
3. Ask for explicit user approval before deleting or merging any vault file.
4. Preserve the canonical map and ensure it contains the intended note exactly once.
5. Remove only the malformed duplicate after approval.
6. Trigger a fresh reindex through `brain_find` or `brain_ask`.
7. Run `brain_validate`.
8. Verify the target note appears in search and report the validation counts.

## Prevention

- `maps_json`: JSON array of plain titles, e.g. `["AI Coding Tools"]`.
- `connections_json`: JSON array of objects whose `target` is a plain note title.
- Let the renderer add `[[wikilinks]]`.
- Use actual newlines in summaries; do not send literal backslash-n sequences.

## Success criteria

- One canonical file per frontmatter ID.
- One map entry for the note.
- Search returns the revised note and current excerpt.
- `brain_validate` reports no new findings.
