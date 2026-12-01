---
name: second-brain-knowledge-capture
description: Stage, review, approve, and verify second-brain notes or revisions from extracted source material.
version: 1.1.0
author: Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [second-brain, knowledge-capture, review-workflow, obsidian]
    related_skills: [obsidian, short-video-capture, social-video-content, youtube-content]
---

# Second-brain knowledge capture

Use this skill for reviewed note capture, revisions, and post-commit verification.
Source-specific extraction belongs in the media or document skill. A recap request needs
only a response in chat; a save request needs a proposal and approval of that exact proposal.

## Design the note for reuse

Name the note for the problem or task it helps with. Separate three fields:

- `summary`: concise prose for search and map listings, without Markdown headings,
  at most 1,500 characters.
- `body`: the complete reviewed Markdown saved in the canonical note. Include the
  usable method, worked example or exact prompt, limits, and evidence pointers.
- `content_or_url`: raw source material, kept in the linked source record. For video,
  preserve the timestamped transcript, captions, slide text, and extraction caveats.

Use the following body structure when its sections add useful content:

```markdown
## Use this when
[Situation, prerequisites, and expected outcome]

## Method
1. [Concrete action supported by the source]
2. [How to check the result]

## Example or reusable material
[Worked example, checklist, command, or complete original prompt]

## Limits
[Failure cases, costs, risks, and unverified claims]

## Evidence
- [Key point] — [timestamp or slide], [speech / screen / caption]
```

Attribute creator claims, extracted observations, agent inference, and independent
verification separately. Preserve exact original prompt wording; label translations and
adaptations. If timestamps are unavailable, identify the slide or evidence surface.
Avoid inventing a step, example, or time to complete the template.

For tools, explain when installation adds value over the user's existing stack, setup
requirements, and whether you recommend installation or retaining it as a reference.

## Inspect existing knowledge

1. Search with `brain_find` before proposing a note.
2. Read any approved note you plan to revise.
3. Choose useful connections and at least one map.
4. Call `brain_list_tags` before choosing registered tags.

Prefer a revision when an approved note covers the same method. Preserve its identity,
useful metadata, body, and source references in the proposed replacement. Read it before
merging. Omit `body` to retain its existing Details section; supply a complete body to
replace it, or an empty string to propose its removal. Confirm `is_revision: true` when
targeting an existing note. If independent methods need separate notes from one source,
verify that their destinations are distinct before requesting approval.

Use at least two precise registered tags and two aliases, including original-language
search phrasing where useful. If suitable tags are missing, propose their names and
meanings and wait for approval before `brain_register_tags`. Tag approval is separate
from note approval. Keep the extracted material available while review is pending.

## Prepare the proposal

1. Choose `note_type`: `concept`, `prompt`, `skill`, `project`, or `essay`.
2. Choose `domain`: `personal` or `tech`.
3. Pass plain map titles and structured connection objects.
4. Preserve explicit canonical provenance.
5. Stage the material with `brain_prepare_save`.
6. Resolve every `blocking_problem` before requesting approval.

The folder is `<Domain>/<Type>/`: Personal or Tech, followed by Notes, Prompts, Skills,
Projects, or Essays. Topic belongs in tags. Use `note_type: "prompt"` for prompts;
`kind` and `resource` are obsolete save parameters.

Pass `maps_json` as plain titles, such as `["AI Coding Tools"]`. Pass connections as
objects with `relation`, `target`, and optional `reason`; avoid wrapping targets in
wikilinks. Use relations the tool schema accepts, such as `about` or `supports`.
Say explicitly when no existing note supports a useful connection.

When source material is local, verify the file exists and contains the intended text.
Pass its absolute path as `content_or_url` and set `source_url`, `source_kind`, and
`source_creator` explicitly. Include submitted and canonical URLs, post ID, account,
original language, and extraction date in the source record. A scratch path alone is
insufficient provenance. Use real newlines in text fields.

Re-preparing identical source content retires its earlier proposal. If you explicitly
reject an older proposal, account for capture-cache cleanup: reject first, then recreate
and verify replacement working files. A metadata-valid proposal can still contain the
wrong source material; inspect it before requesting approval.

## Review and commit

Present the proposal ID, title, destination, `note_type`, domain, tags, aliases, maps,
connections, provenance, and blockers. Reproduce `summary` and `body` verbatim in full;
those are the actual note the user accepts. Retrieve the exact staged
`Reviews/Pending/<proposal_id>.md` through a read-only vault or resource mechanism,
and print its full Markdown inline in chat. If the message is too long, split it
across messages. A file attachment, download link, metadata recap, or tool response
cannot replace the inline review. If you cannot read the review file, report the
access blocker and stop before approval or commit. Avoid truncating or paraphrasing it.

After the user explicitly approves that exact proposal, call `brain_commit_save` with
its ID and `user_approved: true`. Approval of a different proposal or tag registration
provides no approval for this note. Never write approved vault files by another path.

## Verify the result

After success or a commit error, verify the canonical note's summary and body, linked
source and provenance, Approved review, one intended map entry, updated search result,
and absence of new findings from `brain_validate`.

A failed indexing step can follow successful file writes. Inspect the result before
retrying and follow [Commit and index repair](references/commit-and-index-repair.md).
Avoid deleting or merging vault files without explicit approval.
