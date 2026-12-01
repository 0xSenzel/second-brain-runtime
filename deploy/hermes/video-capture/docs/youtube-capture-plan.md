# YouTube video capture implementation plan

Status: Design approved, implemented, and deployed on October 27, 2026. Both live capture checks pass.

Implementation owner: Luna (`gpt-6-luna`) with `xhigh` reasoning, as requested. The primary agent reviews the changes and independently verifies critical checks.

## Approved behavior

Capture one public, completed YouTube video or Short per submitted link. Download audio and video at up to 1080p. Enforce a 2 GiB media limit. Exclude playlists, active livestreams, and videos that require sign-in. Do not import account cookies or configure user-supplied or external egress proxies.

Verify the requested video ID, metadata duration, and a full audio/video decode before reporting success. Preserve the submitted URL, canonical URL, video ID, title, creator, duration, and verification evidence. Distinguish capture success from transcription and visual analysis success.

Reuse the private capture service, saved job IDs, progress reporting, reconnect behavior, one-worker queue policy, shared media directory, and six-hour scratch retention. Feed verified media into the existing transcription and frame-analysis pipeline. Preserve the Douyin behavior.

## Runtime design

Add a YouTube collector using yt-dlp in the capture container. Pin yt-dlp, its matching EJS challenge scripts, and a supported JavaScript runtime during the image build. Use the existing dependency lock and update workflow. Do not install dependencies during a capture or modify the official Hermes Python environment.

Pin yt-dlp to `2026.08.19`, yt-dlp-ejs to `0.8.0`, and Deno to `2.9.8`. Verify Deno downloads against fixed official checksums. Route downloader HTTPS connections through a per-job loopback gate inside the capture container. The gate resolves each allowlisted destination once and connects only to the vetted public addresses.

Route YouTube URLs to the collector through the capture service. Keep each platform's identity and provenance checks explicit. Reuse the standard-library Hermes client and add a clearly named YouTube entry point. Update managed client installation and rollback manifests together.

Keep the capture service private. Treat the added outbound network path as security-sensitive. Validate YouTube entry hosts and supported URL forms before starting a job. Block private, loopback, link-local, and metadata destinations for extractor requests, media requests, and redirects. Prevent environment proxies, arbitrary extractors, remote configuration, and external downloaders from bypassing these checks. Keep FFmpeg media processing local and restrict its protocols. Redact signed media URLs and secrets from public reports.

Enforce the media limit during download, including when the server omits content length. Account for separate audio/video streams and intermediate files. Keep partial files inside the job directory. Reject a different video ID, an incomplete download, a missing required audio stream, a duration mismatch, or a failed decode. If a supported format is unavailable, return an explicit failure rather than a false success.

Report rate limits, access blocks, unavailable content, unsupported sources, size limits, and timeouts with stable error codes and useful messages. Bound transient retries and stop repeated requests after an access block. Preserve failure reasons through the service and client without exposing signed URLs. Keep the existing one-hour worker deadline.

## Implementation steps

1. Record the starting files and repository changes before editing.
2. Add failing regression tests for YouTube URL routing, downloader behavior, verification, errors, and network restrictions.
3. Implement the collector and pinned runtime dependencies.
4. Extend the service and result validation for YouTube.
5. Extend the client, integrated extractor, installer, and rollback records.
6. Update the YouTube and capture skill instructions and runtime documentation.
7. Run focused tests and the complete capture test suite.
8. Build the capture image and run its tests without external network access.
9. If the service is idle, deploy through the existing updater with rollback records.
10. Capture the original YouTube URL and verify the saved media through the deployed Hermes client.
11. Verify Douyin compatibility and service health.

Use `https://youtu.be/0M7EXtYko04` for the live YouTube acceptance check. Do not treat a caption response as a successful video capture. If YouTube blocks the live check, retain the implementation and report that acceptance check as blocked.

## Verification requirements

- Accept supported watch, short-link, Shorts, embed, and completed live-replay URL forms for one video. Reject unrelated hosts, credential-bearing URLs, unsupported ports, playlist-only URLs, and malformed IDs.
- Verify that a watch URL with a playlist parameter captures only its identified video.
- Exercise downloader and HTTP boundaries with substituted responses. Cover redirects to private networks, oversized chunked responses, partial files, wrong IDs, missing media, duration mismatch, decode failure, access blocks, retry limits, and timeout cleanup.
- Verify that a disconnected client can reconnect and that a service restart records interruption.
- Verify YouTube installer backups and rollback without changing unrelated files.
- Run the existing Douyin, image, source-policy, sampling, and long-video tests.
- Verify the live YouTube result has audio and video, a matching video ID and duration, and successful full decode.
- Inspect the deployed files and health status. Confirm that Hermes keeps running throughout the capture update.

## Deployment and rollback

Use `/Users/senzel/.hermes/deployment/update-video-capture.sh`. Extend its existing checks only where the YouTube runtime requires them. Update the capture release tag. Rebuild and recreate only capture; install the managed Hermes client files and instructions with backups.

Retain the previous capture image under the existing rollback tag and keep the exact installer with the client backup. If deployment fails, restore only this task's changes through the established rollback path. Preserve pre-existing repository changes, shared media, profiles, and user data. Never reset the repository, delete volumes, or recreate Hermes.

## Completion evidence

The `.3` updater run passed 113 offline image tests with no skips. A post-deployment run against `.3`, with the current source and test files mounted read-only, passed 114 tests with no skips. The local suite passes 114 tests with four environment-only skips. The candidate update keeps yt-dlp `2026.8.19`, yt-dlp-ejs `0.8.0`, and Deno `2.9.8`; no runtime pins changed.

The active image is `hermes-video-capture:20261027.3`. The prior image remains `hermes-video-capture:20261027.1`, and the immediate rollback tag `hermes-video-capture:rollback` points to `20261027.2`. Hermes kept container ID `08866e3fb7c202fa6688bf891d6b3e8ec69ecd4f69f36ea7f706c25d79828672` and remained running. The capture service reports `ready`, with no active or queued work.

| Live check | Job ID | Result |
| --- | --- | --- |
| YouTube `0M7EXtYko04` | `904cb3a52d55478d93c5308c69e32737` | 1080p, 83,765,825 bytes, 1538.108 seconds, audio and video present, matching ID and duration, full decode passed |
| Douyin `7700306112087723314` | `bb2f2d24b07f4eb689af38047bfcd8cc` | Matched detail metadata, 286,228,563 bytes, 449.465 seconds, full decode passed |

The bounded live analysis reused the verified YouTube capture without downloading it again. It analyzed source seconds 0–45 from the 1538.108-second file. Local faster-whisper `base` produced 15 English segments across 45.063 seconds. Gemini `gemini-3.5-flash` analyzed two batches with all 16 generated frames; no batch had missing timestamps. This excerpt result does not claim whole-video coverage.

The local review proposal is ready at `/opt/data/video-jobs/0M7EXtYko04-4fd0016d1f/review-proposal.json`. Its state remains unapproved and unsaved; file, link, and text-search checks remain unverified. No vault note was committed. The capture remains pinned to this pending review.

The first hardening deployment record is `/Users/senzel/.hermes/deployment/backups/capture-update-20261027T053747Z`; its client backup is `/opt/data/backups/video-capture-client/20261027T053808Z`. The final deployment record is `/Users/senzel/.hermes/deployment/backups/capture-update-20261027T054339Z`; its client backup is `/opt/data/backups/video-capture-client/20261027T054402Z`. Source and installed hashes match for all 11 managed files; `capture-douyin.py` intentionally installs from the shared `capture_remote.py` source. The updater recreated only capture. No commits or pushes were made.

## Harden the complete capture flow

Status: Implemented, tested, and deployed in `hermes-video-capture:20261027.3` on October 27, 2026. The offline image suite passes 113 tests with no skips. The local suite passes 113 tests with four environment-only skips. The final live analysis used a bounded 45-second excerpt.

### Repair the analysis runtime

Prefer the installed Hermes modules over the legacy `/opt/data/hermes-agent` checkout. Preserve an explicit validated source override. The deployed default loader fails with `No module named 'yaml'`; a temporary `HERMES_AGENT_SOURCE=/opt/hermes` process imports the official tools successfully. Add a live runtime preflight that checks the actual interpreter, configuration, local speech runtime, and configured vision provider without printing secrets or installing packages during a job.

### Retain one analysis job and its evidence

Connect capture, source retention, transcription, frame analysis, and review preparation through a persistent job interface. Preserve submitted and canonical URLs, platform/video ID, creator, verified capture report, source checksum, processing policy, and component versions. Resume successful stages without downloading or analyzing them again. Record transcription and visual analysis separately; generated frames are not analyzed frames. Use the existing long-video worker and extraction functions where practical instead of adding another framework.

### Preserve speech and visible detail

Handle explicit successful no-speech results as completed silent chunks. Keep empty or malformed provider failures distinct. Verify the runtime's actual speech-helper output before selecting the no-speech evidence contract. Select and retain `speech`, `slides`, or `demo` visual modes in the job. Analyze the sampled frames, checkpoint each successful batch, and report timestamps, sampling limits, failed batches, and exact-text uncertainty. Keep source speech, screen text, creator claims, and agent inference separate. Preserve the local-file remote-processing approval boundary.

### Bound media and scratch storage

Keep the advertised 2 GiB final-media limit. Account separately for split-stream inputs and temporary merge output. Check free space before large writes and enforce a bounded temporary budget. Run scratch cleanup independently of new submissions. Pin media that active analysis or pending review needs. Preserve unknown legacy retained jobs and user files; do not introduce broad deletion of existing data. Apply a storage quota or refuse new work when space is insufficient instead of deleting unrelated retained material.

### Reuse and control jobs

Match reusable captures by validated platform and canonical video ID. Reuse only existing, verified, unexpired media with matching identity and integrity. Add cancellation and a bounded persistent queue. Report queued, running, complete, failed, cancelled, and expired states accurately. Preserve one active collector, the network boundary, disconnect/reconnect behavior, and useful failure codes. Cancel only this job's process group and preserve successful analysis checkpoints.

### Verify the saving boundary

Represent review-ready, approved, saved, links-verified, and searchable states separately. Keep exact-proposal approval mandatory before a real note commit. Add read-only checks and substituted save/index tests that distinguish file-write success from graph and index success. Preserve source and extraction artifacts while review is pending. Do not auto-approve or commit an actual vault note to test the flow; prepare a concrete review if a live proposal is useful, and report the approval-dependent save step accurately.

### Maintain tested runtime upgrades

Provide a repeatable candidate-version check/build/test path for yt-dlp, EJS, and Deno. Keep deployed versions pinned, verify fixed artifact hashes, and require reference-video acceptance before promoting a candidate. Add offline tests for the maintenance path. Do not silently update dependencies during capture, auto-promote a release, or create a recurring automation without a requested schedule.

### Verification checklist

Reproduce each confirmed bug before its fix. Test stage resume, provenance and checksums, silence, visual batches, provider failures, privacy policy, storage and cleanup, capture reuse, queue persistence and cancellation, source identity, and save/index distinctions. Run the full image suite and the actual Hermes analysis preflight. Reuse the captured `0M7EXtYko04` media where it exists; do not redownload it merely for testing. Complete a real transcription and visual-analysis run on a bounded excerpt from the public capture, then verify a retained long-video job or its staged checkpoints as resources permit. Clearly distinguish an excerpt acceptance check from whole-video analysis. Verify the installed files, capture service health, Douyin compatibility, and rollback records. Preserve existing repository changes and do not commit or push.

All implementation and verification criteria above passed. The actual vault-save step remains approval-dependent: the excerpt's local proposal is ready, but the user has not approved that exact note. No vault commit was attempted.
