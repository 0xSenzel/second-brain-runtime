# Video capture architecture review

Review of commit `7e856bb` (December 1, 2026). Script paths are relative to
`deploy/hermes/video-capture/scripts/`; extension paths are relative to
`deploy/hermes/runtime-patch/extension/`. Nothing in this review changed code or the deployment.

## Status

The unified design (steps 3–7) was approved on December 1, 2026, without an Instagram login:
public Instagram share links open anonymously.

| Step | State | Fixes |
| --- | --- | --- |
| 1. Hotfix | Released as `20261201.3`. | C1, C3, C4; C2 for Douyin |
| 2. Release gate | Released with `20261201.4`. | O1 |
| Network isolation | Released as `20261201.4`. | S1, S3; TikTok first-lookup DNS failures |
| 3. Capture record | Released as `20261201.5`. | Per-platform modules; record in `job.json` |
| 4. Hermes consumers | Released as `20261201.5`. | C2 for TikTok; carousels report `unsupported` |
| 5. Intake and retention | Released as `20261201.5`. | Registry hosts and identity keys |
| 6. Limits and assets | Released as `20261201.5`. | S4; C5 pin and reuse; O3 one hash pass per asset |
| 7. Collector contract | Released as `20261201.5`. | `request.json` and shared result fields |
| Instagram | Released as `20261201.5` without a live test, by decision. | New platform, no login |
| Chromium sandbox | Released as `20261201.6`. | S2 |
| Worker loop | Released as `20261201.7`. | O2: batches run off the loop; health check reads heartbeat age |
| Service lock | Released as `20261201.7`. | O3: pin and reuse hash outside the lock |
| Health counters | Released as `20261201.7`. | O4: rebuilt from saved job outcomes at startup |
| Test images | Released as `20261201.7`. | O5: the whole suite runs in both images |

Steps 3–7 passed real YouTube, TikTok, and Douyin captures end to end on a throwaway copy of
the deployment, then real TikTok and Douyin captures in production after the release. Instagram
shipped without a live capture: its page-data fixtures are synthetic, so the first real
Instagram link is its first live test.

Open: O6. Hermes loads its skills from `/opt/data/skills` on the data volume, a third copy
that has drifted from both repo trees (`deploy/hermes/skills` and `video-capture/skills`).
Choosing the source of truth needs a decision; the data volume is not edited by hand.

The TikTok DNS lead had a cause after all: the first lookups in a fresh container sometimes
fail. The gateway retries a failed lookup twice. Network isolation also exposed a Douyin
dependency on IPv6: its CDN is several times slower over IPv4 from this host, and pages
stalled until the gateway connected over IPv6 first.

## Architecture

The following diagram shows the deployed flow and its trust boundaries. The dashed red edge
is gap S1.

```mermaid
flowchart LR
  tg[Telegram link] --> gw
  subgraph hermes [Hermes container]
    gw[Gateway and durable-video plugin]
  end
  subgraph worker [video-worker container]
    run[runner.py] --> wf[social_video_workflow.py]
    wf --> an[Analysis: decode, frames, speech]
  end
  subgraph capture [video-capture container: no credentials]
    svc[capture_service.py] --> reg[capture_platforms.py verifier]
    svc --> col[Collector subprocess: yt-dlp, TikTok, Douyin]
  end
  gw -- work item --> run
  wf -- POST /jobs, long poll --> svc
  col -- guarded egress --> web[(Public web)]
  col --> media[(capture-media volume, 6-hour scratch)]
  media --> wf
  an --> vision[(Remote vision provider)]
  an --> res[result.json] --> gw
  gw -- brain_capture --> vault[(Vault Inbox)]
  col -. TCP reachable .-> gw
```

## Summary

- **Fix Douyin first.** Since the December 1 release, every Douyin video fails in the Hermes
  workflow. The Douyin collector never writes a `platform` field, and the Hermes extractor
  now rejects results without one. No Douyin link has run since the release, so nothing has
  failed yet.
- **A unified entry point already exists at the HTTP level** (`POST /jobs`, `capture.py`).
  What's missing is a uniform collector contract and a single home for each platform's rules.
  Platform knowledge is spread over 11 places in two images. Adding Instagram today touches
  about 10 code and documentation files, plus two skill trees and tests.
- **Recommendation:** keep collectors as separate processes. Add a versioned collector
  contract and a normalized capture record that the service builds and stamps. Make Hermes
  consume only that record. Migrate in seven releasable steps, starting with a small hotfix.

## Gaps

Each gap lists its evidence. "Reproduced" means a script in this review showed the failure.
"Read" means the conclusion comes from reading the code. "Inference" marks a conclusion
that this review didn't test.

### Correctness

| # | Gap | Evidence | Effect |
| --- | --- | --- | --- |
| C1 | Douyin results have no `platform` field. `_capture_through_service` rejects them with "Capture job platform does not match the submitted URL". | Reproduced with a stub client. All 21 Douyin jobs among the 25 newest live `job.json` files have `result.platform: null`. Check added in `04a9e86` at `extract_video_info.py:217`. | Every Douyin video fails as `collector_failed` after a full capture. |
| C2 | `process_video.py prepare --capture-job-id` rejects TikTok and Douyin. It requires the Douyin-only label `matched-aweme-detail-media-full-decode` and `integrity.full_decode`, which TikTok never sets. It also requires `result.platform`, which Douyin never sets. | Read: `process_video.py:321-327`, `:795-810`. | The long-video path works only for YouTube. |
| C3 | A full queue (HTTP 409) or a low-disk refusal at submit permanently fails the work item. `CaptureClient` raises a plain `RuntimeError`, which the workflow classifies as `collector_failed`. HTTP 400 gets the same code instead of `unsupported`. | Reproduced in the Hermes image: `state: failed`, `error_code: collector_failed`, no retry. | A burst of more than 16 links loses work items. |
| C4 | The service chooses the verifier from the collector's own `platform` field and falls back to Douyin's verifier when that field is missing. | Read: `capture_platforms.py:339`. | Verification depends on what the collector reports, not on the job. C1 is a symptom of the same missing stamp. |
| C5 | TikTok and Douyin carousels have no `file` or `sha256`. The service can't pin or reuse them, and the workflow fails them as `collector_failed` instead of `unsupported`. | Read: `capture_service.py:283-284`, `:461`; `extract_video_info.py:212`. | Confirms the handoff lead. Carousel links produce a misleading failure. |

### Security

| # | Gap | Evidence |
| --- | --- | --- |
| S1 | The capture container can open TCP connections to the Hermes dashboard (`hermes:9119`) and to host ports through `host.docker.internal` (`0.250.250.254:9119`). | Reproduced with a TCP connect from inside `hermes-video-capture`. The `capture` network is shared with `hermes`, and `capture-egress` is an ordinary bridge. I didn't test whether the dashboard requires authentication. |
| S2 | Both browser collectors run Chromium with `--no-sandbox`. A renderer exploit on a hostile page then runs as the `capture` user, with the reach in S1. | Read: `capture-post.py:186`, `capture-douyin.py:366`. |
| S3 | The private-address guard runs inside the browser process, not at the network layer. It resolves DNS separately from Chromium, so a rebinding host can pass the check and then resolve privately (inference). The TikTok collector installs the guard on the page only and doesn't block service workers; Playwright documents that `page.route` doesn't see service-worker requests (inference, not tested). Douyin installs the guard on the context and blocks service workers. | Read: `browser_network_guard.py:81-93`, `capture-post.py:218`, `capture-douyin.py:362-367`. |
| S4 | TikTok and Douyin downloads have no byte cap. TikTok reads the whole response into memory. Only YouTube enforces the 2 GiB limit. | Read: `capture-post.py:340`, `capture-douyin.py:252`, `capture_service.py:125-159`. |

The YouTube egress gate (`youtube_egress.py`) resolves once and connects to the vetted
address, so it has no rebinding gap. Use it as the model for S3.

### Operability

| # | Gap | Evidence |
| --- | --- | --- |
| O1 | The next `release.sh` run fails at its first step. `release.sh` runs `check.sh` before it builds, and `check.sh` defaults to the `20261201.1` tags, which no longer exist locally. Exporting the new tag doesn't help, because the image isn't built yet. | Read: `release.sh:56-62`, `check.sh:16-17`; `docker image inspect` confirms the tag is absent. |
| O2 | The worker loop blocks for a whole batch. `runner.py:176` calls `run_pending` synchronously, so intake, heartbeat, and pruning stop until every item in the batch finishes (up to a one-hour capture plus analysis). The health check tests only that the process exists, so the stall is invisible. | Read: `runner.py:162-201`, `social_video_workflow.py:204-214`, `compose.yaml` health check. |
| O3 | The service holds its global lock while it hashes media. `pin` hashes the full file, and reuse in `submit` hashes it twice. Every API call, including `/health`, waits. At 2 GiB, this could exceed the 5-second health check timeout (inference). | Read: `capture_service.py:313`, `:459-461`. |
| O4 | `/health` counters are in memory and reset on restart. The SQLite index already stores job status but not `error_code`. | Read: `capture_service.py:380-398`, `capture_index.py:14-22`. Confirms the handoff lead. |
| O5 | Tests didn't catch C1 because fixtures are hand-written: they include `"platform": "douyin"`, which the real collector never emits. Extractor and `process_video` tests run in the capture image, but production runs those scripts in the Hermes image (different Python and ffmpeg). | Read: `test_capture_service.py:164`, `test_capture_platforms.py:135`, `check.sh` header. |
| O6 | Two skill trees diverge: `deploy/hermes/skills/` and `deploy/hermes/video-capture/skills/` differ in five files. | `diff -rq`. |

### Data lifecycle

- **Identity has four definitions.** The registry (`Platform.identity`), the service's own
  regex (`capture_service.py:540`), intake's exact host list (`inbox.py:21-23`), and
  retention's `url_keys` (`retention.py:66-76`, numeric IDs of 10 or more digits plus YouTube
  IDs). Instagram shortcodes match none of the last three.
- **Hashing is repeated.** One capture gets six to seven full SHA-256 passes. Douyin and
  YouTube are also fully decoded twice: once in the collector and once in Hermes media
  validation (1–18 seconds per item in live timings).
- **Process_video matches expiry by message text** (`process_video.py:834`), not by
  `error_code`. Confirms the handoff lead.

### Leads that changed after verification

- **Retry cap.** The runner calls `run_pending` only when `/health` reports ready
  (`runner.py:175`). A full outage consumes no attempts. The cap applies to partial failures:
  restarts during a job, dropped long polls, and one-hour client waits.
- **Stale rollback notes.** The removed tags appear only in `.bak` files under
  `~/.hermes/deployment/`, not in the live README.
- **Analysis latency.** The 59-second TikTok analysis was 55 seconds of one remote vision
  request. Local work took about 3 seconds. Douyin clips of similar length took 11–30 seconds
  of vision time. The cause is on the provider side; I could not verify it.

## Optimizations

Ranked by value for effort:

1. **Stamp and normalize in the service** (fixes C1, C2, C4, C5). The service, not the
   collector, writes `platform`, `submitted_url`, and `capture_job`, then verifies by the
   job's platform.
2. **Type the client's HTTP errors** (fixes C3). Map 409 to a new retryable code
   `service_busy` and 400 to `unsupported`.
3. **Fix the release order** (fixes O1). Build, run `check.sh` against the built tags, then
   recreate. Read tags from `compose config --images` instead of hard-coding them.
4. **Unblock the worker loop** (fixes O2). Run `run_pending` in its own thread and make the
   health check test heartbeat age.
5. **Hash once per copy** (fixes O3). Hash at completion in the service and at copy time in
   Hermes, and record the result. Move any rehash outside the lock. This cuts six or seven
   passes to two or three.
6. **Delete duplicate verifiers.** Remove the regex checks in `capture_service._run` and the
   re-verification in `process_video.py`. Hermes then checks only job ownership and asset
   hashes. Keep the Hermes decode as a media-safety step for its own ffmpeg.
7. **Persist health counters** (fixes O4). Add `error_code` to the job index and derive
   counters from it at startup.
8. **Remove fixed waits.** The TikTok collector sleeps 12 seconds per launch and can launch
   three browsers. Waiting for the post state instead could save about 10 seconds per capture
   (inference).
9. **Keep one skill tree** (fixes O6).

## Unified capture design

### Recommendation

Yes: one entry point, with each platform as an extension. Build it on the existing
`capture_platforms` registry and keep collectors as separate processes. The work is a
contract and a relocation, not a rewrite.

### Separate processes or in-process plugins

Keep separate processes:

- **Isolation.** Chromium runs without a sandbox (S2). A process per capture limits a crash
  or leak to one job. A shared browser pool would carry cookies, memory, and any compromise
  across jobs and platforms.
- **Different browsers.** Douyin needs headed Chromium with a persistent profile. TikTok
  runs headless. YouTube needs no browser.
- **Low payoff.** Browser launch costs a few seconds. Fixed waits and remote analysis
  dominate capture and processing time.

Put pure logic in process: URL rules, identity, normalization, and verification are
standard-library functions that both images import.

### Platform module

Each platform is one module that registers one `Platform`:

```text
scripts/platforms/
  __init__.py   registry: detect(url), get(name), intake_hosts(), identity_keys(url)
  base.py       Platform, CaptureRecord, shared verification helpers
  youtube.py    PLATFORM = Platform(...), normalize(raw), verify(record, outdir)
  tiktok.py
  douyin.py
scripts/collectors/
  youtube.py  tiktok.py  douyin.py     run as: python -m collectors.tiktok
```

`Platform` adds these fields to today's dataclass: `kinds` (`video`, `carousel`),
`limits` (maximum bytes, maximum assets, deadline), `intake_hosts`, and
`identity_keys(url)`. Intake (`inbox.py`) and retention (`retention.py`) read hosts and
identity keys from the registry instead of keeping their own lists.

### Collector contract

| Part | Contract |
| --- | --- |
| Input | One JSON object on standard input: `schema`, `job_id`, `url`, `platform`, `outdir`, `deadline_s`, `limits`. |
| Output | One JSON object on standard output: `schema`, `ok`, `kind`, `canonical_id`, `canonical_url`, `metadata` (title, creator, description, duration, stats), `assets` (each with `path`, `media_type`, `index`), `provenance` (metadata source and per-asset source and download hosts), `error_code` from `capture_errors.CODES`, `detail_code`, `error`. |
| Progress | JSON lines on standard error with a `stage` field, as today. |
| Deadline | The collector sizes its waits to `deadline_s`. The service sends SIGTERM at the deadline and SIGKILL 5 seconds later, as today. |
| Cancellation | SIGTERM. The collector exits without writing a result. |

### Service responsibilities

1. Validate the URL and choose the platform from the registry.
2. Run the collector and enforce `limits` for every platform. Generalize the YouTube byte scan.
3. Stamp `platform`, `submitted_url`, and `capture_job` from the job.
4. Verify by the job's platform, exactly once.
5. Hash every asset and store a `CaptureRecord` with a `schema` version in `job.json`.
6. Pin, reuse, and expire by assets, so carousels behave like videos.

### Hermes responsibilities

Hermes reads only `CaptureRecord`. It checks job ownership and asset hashes, then routes by
`kind`: video to analysis; carousel to the image path, or to an explicit `unsupported` result
until that path exists. Hermes has no platform branches.

### Adding Instagram

| | Today | With this design |
| --- | --- | --- |
| Code files | About 10: registry, new collector, `capture_service.py`, `extract_video_info.py`, `process_video.py`, `inbox.py`, `retention.py`, `capture_classify.py`, `capture_remote.py`, README | 2: `platforms/instagram.py`, `collectors/instagram.py` |
| Other | Two skill trees, tests | One skill reference, tests with recorded fixtures |

These Instagram requirements come from general knowledge, not from this review. A spike
must confirm them:

- **Login wall.** Anonymous access to Reels and posts is often blocked or rate-limited. A
  session cookie would be the first credential in the capture container, which breaks the
  no-credentials constraint.
- **Signed media URLs.** Media comes from `cdninstagram.com` and `fbcdn.net` with expiring
  signatures, so the collector must download inside the page session, as TikTok does.
- **Mixed carousels.** A post can mix images and videos, so `assets` needs a per-asset
  `media_type`.
- **Shortcode identity.** Posts use `/p/CODE/`, `/reel/CODE/`, and `/tv/CODE/`. Retention's
  numeric-ID rule doesn't match these.

## Migration path

Each step is releasable on its own through `release.sh`.

1. **Hotfix.** Stamp `platform` and `submitted_url` in `capture_service._run` before
   verification, and verify by the job's platform. Type the client's 409 and 400 errors. Add
   a test that runs a recorded Douyin collector output through the service and the
   extractor.
2. **Release gate.** Build before `check.sh` and read tags from Compose.
3. **Capture record.** Add `CaptureRecord` (schema 1) to `job.json`, built by a per-platform
   `normalize(raw)` adapter from today's collector output. Keep the old `result` field for
   compatibility. Old jobs without a record use the adapter on read.
4. **Hermes consumers.** Move `extract_video_info.py`, `process_video.py`, and the workflow
   `Runtime` to the record. Delete their platform branches and duplicate verifiers.
5. **Intake and retention.** Read hosts and identity keys from the registry. Keep the old
   `url_keys` rule as a fallback for work items created before this step.
6. **Generic limits and assets.** Enforce byte limits for every platform, hash per asset,
   and support carousel pinning and reuse.
7. **Native contract.** Move collectors to the stdin contract one at a time, then remove the
   adapters. Add Instagram after the login decision.

Run S1–S3 hardening in parallel with steps 3–7, because it doesn't depend on the contract.
Route browser traffic through an egress proxy container that resolves and connects once,
like `youtube_egress.py`. Remove direct routes from the capture container to Hermes and the
host. Turn the Chromium sandbox back on with a seccomp profile. These changes alter network
exposure, so treat them as security-sensitive.
