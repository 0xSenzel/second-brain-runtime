# Verified video capture

This repository owns the Douyin, Instagram, TikTok, and YouTube collectors, their private capture service,
the Hermes clients, and the media-processing scripts. The Hermes-side scripts are baked into the
Hermes image at `/opt/video-capture/scripts/`; the capture service has its own image. See
`../runtime-patch/README.md` for the Hermes image build.

## Runtime boundaries

| Component | Responsibility | Persistent data |
| --- | --- | --- |
| Official Hermes container | Agent, transcription, visual analysis, and standard-library capture client | `hermes-data` |
| `hermes-video-capture` | Browser navigation, YouTube download, matched metadata, and full audio/video decode | `hermes-capture-state` |
| `hermes-capture-gateway` | API relay to the capture service, and the only egress proxy | None |
| Shared video cache | Captured media available at the same path in both containers | `hermes-capture-media` |

The capture image extends Microsoft's Playwright Python image, pinned by version and
digest. Its Python dependencies use a lockfile with hashes. The build checks headed
Chromium, a writable profile, and full audio/video decode as the runtime user.

The capture service has no published port, Docker socket, Hermes credentials, or vault
mount. Its container sits only on the internal `capture-backend` network, so it can't open
connections to Hermes, the host, or the internet. The capture gateway is its only way in
and out:

| Network | Internal | Members |
| --- | --- | --- |
| `capture` | Yes | `hermes`, `video-worker`, gateway (alias `video-capture`) |
| `capture-backend` | Yes | gateway, `video-capture` |
| `capture-egress` | No | gateway |

- **API relay (port 8080).** Hermes and the worker use `VIDEO_CAPTURE_URL=http://video-capture:8080`,
  which resolves to the gateway. The gateway forwards to `hermes-video-capture:8080`.
- **Egress proxy (port 3128).** Collectors set `CAPTURE_EGRESS_PROXY=http://capture-gateway:3128`.
  The proxy accepts HTTPS `CONNECT` to port 443 only. It resolves each hostname once, refuses
  any private or reserved answer, and connects to the address it checked, IPv6 first. It logs
  every refusal with the destination, never a path or query. A failed lookup is retried twice.

Capture browsers run with Chromium's sandbox on, so a page that exploits a renderer bug
stays inside a namespace with almost no rights. The capture container uses
`docker/chromium-seccomp.json`: Docker's default seccomp profile plus one rule that lets
the sandbox create namespaces and `chroot` into them. `make_chromium_seccomp.py` rebuilds it
from a new Docker engine's default profile. `CAPTURE_CHROMIUM_SANDBOX=0` turns the sandbox off
for local debugging only.

Browser and media checks still run inside the collectors. Behind the proxy they skip local
DNS, because the proxy enforces the public-address rule. YouTube requests also pass through
a short-lived local CONNECT gate that allows only YouTube hosts, and that gate forwards
through the egress proxy. Users submit HTTPS Douyin, Instagram, TikTok, or YouTube URLs.

The YouTube worker uses pinned yt-dlp `2026.08.19`, yt-dlp-ejs `0.8.0`, and Deno `2.9.8`.
It accepts one public, completed video or Short at up to 1080p and 2 GiB. It uses no account
cookies or user-supplied proxy settings. YouTube can block anonymous automated requests;
the service reports those blocks separately from sign-in requirements.

The virtual display belongs to the service lifetime. Ubuntu's `xvfb-run` merges its
child's standard error into standard output. Running that wrapper outside the service
keeps each capture's JSON result separate from its progress log.

The service also captures TikTok videos and photo carousels with `capture-post.py`, using the
image's pinned Playwright browser. `capture_platforms.py` holds every platform rule, and the
service verifies each result once with it. It accepts a TikTok result only when the post ID,
first-party post metadata, and HTTPS TikTok media hosts match the requested post; a carousel
also needs every slide present in the job directory. Hermes has no local TikTok browser runner,
so every saved `capture_job_id` is a service job ID. Hermes submits and waits through
`capture_remote.CaptureClient`, and `capture.py` is the command-line client for all platforms
(`capture-douyin.py` and `capture-youtube.py` remain as aliases).

## Capture and reconnect

From the host, start a capture through Hermes (Douyin, Instagram, TikTok, or YouTube):

```sh
docker exec --user hermes hermes /opt/video-capture/scripts/capture.py \
  'https://v.douyin.com/xPT6-IlysBI/'
```

The client prints a job ID before waiting. After a client timeout or disconnection,
inspect the saved job:

```sh
docker exec --user hermes hermes /opt/video-capture/scripts/capture.py --status JOB_ID
```

To wait for that job's result, run:

```sh
docker exec --user hermes hermes /opt/video-capture/scripts/capture.py --wait JOB_ID
```

Replace `JOB_ID` with the reported capture job ID. The service runs one capture at a time
and keeps up to 16 pending jobs. It matches reusable captures by platform and canonical
video ID. A verified completed capture can be reused while its media remains available.
Client termination does not stop a capture. A service restart marks an interrupted job as
failed and retains its progress. Cancel a queued or running job with `capture.py
--cancel JOB_ID`.

Media files use `/opt/data/cache/videos/JOB_ID/`. An independent cleanup loop removes
owned completed or failed scratch media older than six hours. Reports remain with
`status: expired`. Unknown legacy directories remain untouched. The final media limit is
2 GiB. YouTube split streams and merge files use a separate 2 GiB temporary budget. The
service refuses a capture when the volume lacks enough free space.

Prepare a retained analysis job before scratch expiration. It copies and checksums the
full source into `/opt/data/video-jobs/`. Resume that job after scratch expiration. Its
public processing policy remains valid only while the retained source hash matches the
capture service's verified SHA-256.

To capture a YouTube video or Short, run:

```sh
docker exec --user hermes hermes /opt/video-capture/scripts/capture.py \
  'https://youtu.be/0M7EXtYko04'
```

To pass verified YouTube media into the transcription and frame-analysis pipeline, run:

```sh
docker exec --user hermes hermes /opt/hermes/.venv/bin/python \
  /opt/video-capture/scripts/extract_video_info.py 'https://youtu.be/0M7EXtYko04'
```

The integrated extractor reports capture, transcription, and visual-analysis results
separately. `status: partial` means at least one analysis component needs review. A capture
with `error_code: request_blocked` means YouTube blocked the anonymous request; it does not
prove that the video requires sign-in. Use `capture.py --status JOB_ID` or
`--wait JOB_ID` to inspect or reconnect to a saved job.

Check the installed analysis runtime without processing media:

```sh
docker exec --user hermes hermes /opt/hermes/.venv/bin/python \
  /opt/video-capture/scripts/extract_video_info.py --preflight
```

For a video longer than 10 minutes or a captured file of at least 30 MiB, capture it first
with `capture.py`. Prepare a retained analysis job by capture job ID:

```sh
docker exec --user hermes hermes /opt/hermes/.venv/bin/python \
  /opt/video-capture/scripts/process_video.py prepare --capture-job-id JOB_ID --visual-mode speech
```

Replace `JOB_ID` with the completed capture's service job ID. Use `--start-s` and
`--duration-s` to process a bounded excerpt. The job retains the full source checksum
and reports excerpt timestamps against the original timeline. Start and inspect the job
with `process_video.py start JOB_DIR` and `process_video.py status JOB_DIR`. Status separates
generated frames from frames sent to vision. Resume the same job after an interruption.

Run `process_video.py review JOB_DIR` to stage a local review proposal. The analysis job
does not commit a note. Pass actual second-brain tool results to `record-evidence` to track
the proposal ID, save result, file readback, links, and exact-path search separately. Give
the exact proposal its required user approval before any real save. Use
`process_video.py close-review JOB_DIR --outcome dismissed` when you close a review without
saving. This releases only that job's capture pin. A saved review releases its pin only
after its recorded save, file, summary, link, and search checks pass.

### Platforms, capture records, and the collector contract

`capture_platforms.py` is the registry. Each platform is one module, `platform_NAME.py`, with
its URL rules, post-ID rule, media hosts, byte limit, verifier, and `normalize` function. The
service, Telegram intake (`inbox.py`), retention (`retention.py`), and Hermes read everything
else from the registry.

| Platform | Collector | Browser | Kinds |
| --- | --- | --- | --- |
| YouTube | `capture_youtube.py` | None (yt-dlp) | video |
| TikTok | `capture-post.py` | Headless | video, carousel |
| Douyin | `capture-douyin.py` | Headed, persistent profile | video, carousel |
| Instagram | `capture-instagram.py` | Headless, no login | video, carousel |

For each job, the service writes `request.json` (schema, job ID, URL, platform, output
directory, deadline, byte limit) and starts the collector with `--request PATH`. A collector
prints one JSON result with `ok`, `status`, `error_code`, `error`, `platform`, `submitted_url`,
and its own evidence fields; progress goes to standard error as JSON lines. You can still run
a collector by hand with `URL [OUTDIR]`.

The service verifies the result once with the job's platform, hashes every asset, and stores
a capture record in `job.json`: `kind` (`video` or `carousel`), canonical ID and URL, metadata,
assets with their media type and SHA-256, provenance, and integrity. Hermes reads only this
record: it checks job ownership and asset hashes, analyzes videos, and reports a carousel as
`unsupported`.

To add a platform:

1. Write `scripts/platform_NAME.py` with one `PLATFORM`, and add the module to `_MODULES` in
   `capture_platforms.py`.
2. Write the collector named by `PLATFORM.worker`. Read input with
   `capture_base.collector_request` and wrap the result with `capture_base.envelope`.
3. Add tests for URL rules, page-data matching, verification, and the record.

Instagram needs no login: the collector opens the public share link the way a visitor's
browser does. A post that shows a login wall fails with `blocked_access`.

### Hermes skills

`skills/` is the source of truth for the Hermes skills (`short-video-capture`,
`social-video-content`, `youtube-content`, and `second-brain-knowledge-capture`). The Hermes
image bakes it at `/opt/video-capture/skills`. On each release, `release.sh` runs
`runtime-patch/extension/skills_install.py`, which adds that folder to `skills.external_dirs`
with `hermes config set` and moves any local copy in `/opt/data/skills` with the same skill
name to `/opt/data/backups/skills-shadowed-STAMP/`, because a local copy would hide the
repository version. The release record keeps the report in `skills-install.json`. Hermes's
curator treats external skills as read-only, so change a skill here and release it.

Rolling Hermes back to an image without `/opt/video-capture/skills` also needs the moved local
copies back from the backup folder named in `skills-install.json`.

### Error codes, queue, and health

Every failed, cancelled, or expired job has an `error_code` from `scripts/capture_errors.py`
and a safe `error` message (no URL queries, cookies, or tokens). `capture_classify.py` holds
the mapping from collector codes and exceptions to those codes. The client and the CLI JSON
output return the same `error_code`. The workflow retries only retryable codes, with
exponential backoff (30 s, then 60 s, 120 s, ... capped at 30 min) and stops after 5 attempts.
When the service refuses a new job because the queue is full or disk space is low (HTTP 409),
the client raises `service_busy`, which is retryable. A rejected URL (HTTP 400) is `unsupported`.

The service stamps each result with its job's `platform` and `submitted_url` when the collector
omits them, and verifies the result with the job's platform. A result that names a different
platform fails with `verification_failed`.

The service keeps a SQLite lookup index at `/var/lib/capture/jobs.sqlite3`. `job.json` stays
the source of truth, and the service rebuilds the index from those files at startup. Queued
jobs resume in submission order after a restart. `CAPTURE_WORKERS` (default `1`, maximum `8`)
sets how many jobs run at once. At most one job runs per platform at a time.

`GET /jobs/JOB_ID?wait=SECONDS` returns when the job leaves `queued` or `running`, or after
the timeout (at most 30 s). The client uses it and falls back to polling on an older service.
`GET /health` lists, per platform, completed jobs, failed jobs by `error_code`, the last failure,
and the consecutive failure count. The service rebuilds these from every finished job on disk at
startup, so a restart keeps them; `counters_since` is the oldest finished job counted. Each job
saves its `outcome`, which expiry never overwrites.

## Update capture

Run the ordered release from `deploy/hermes`:

```sh
deploy/hermes/release.sh
```

It builds the capture and Hermes images, refuses while a capture is active, queued, or its queue
worker is running, tags rollback images, then recreates capture first and Hermes after it.
`compose.yaml` and `docker/compose.yaml` are in this repository; the env file stays outside it.
Scripts in `scripts/` ship in both images, so a script change rebuilds both. Hermes no longer
has installed client files, install backups, or an installer: the data volume holds no code.

To build and test only the capture image offline:

```sh
docker build --provenance=false -f docker/Dockerfile -t hermes-video-capture:TEST .
docker run --rm --network none --mount type=bind,source="$PWD/tests",target=/app/tests,readonly \
  --mount type=bind,source="$PWD/skills",target=/app/skills,readonly \
  --mount type=bind,source="$PWD/docker",target=/app/docker,readonly \
  --entrypoint python hermes-video-capture:TEST -m unittest discover -s /app/tests
```

When you change yt-dlp, EJS, or Deno pins, build and accept the candidate before updating:

```sh
python3 docker/candidate_runtime.py --image hermes-video-capture:CANDIDATE \
  --build --network deployment_capture-backend --report /private/tmp/capture-candidate.json
VIDEO_CAPTURE_CANDIDATE_ACCEPTANCE=/private/tmp/capture-candidate.json \
  deploy/hermes/release.sh
```

The candidate workflow runs the offline suite, captures the pinned public reference video
inside the capture egress network, and validates its ID, checksum, duration, height, and
full-decode evidence. The updater refuses changed runtime pins without that acceptance
report. It does not install packages during capture or promote versions automatically.

For a browser upgrade, update the image version and digest in `docker/Dockerfile` and
the matching Playwright version in `docker/requirements.in`. For a YouTube runtime update,
pin yt-dlp and Deno in the Docker build, update the Deno architecture hashes, and update
the runtime checks. Regenerate the dependency lock from this repository:

```sh
uv pip compile docker/requirements.in --generate-hashes --python-version 3.12 \
  --python-platform aarch64-unknown-linux-gnu --output-file docker/requirements.txt --no-header
```

Change the capture release tag in `docker/compose.yaml` (or export `CAPTURE_IMAGE`), then run
`release.sh`. Keep the browser image and Python Playwright version paired.

After a runtime change, verify the reference post through the official Hermes image:

```sh
docker run --rm --user hermes --env HOME=/tmp \
  --env VIDEO_CAPTURE_URL=http://video-capture:8080 --network deployment_capture \
  --mount type=volume,source=hermes-capture-media,target=/opt/data/cache/videos \
  --mount type=bind,source=/Users/senzel/.hermes/video-saving,target=/verify,readonly \
  --entrypoint /opt/hermes/.venv/bin/python nousresearch/hermes-agent:v0.22.5 \
  /verify/docker/verify_service.py
```

The verifier requires post `7700306112087723314`, matched HTTPS detail metadata and media,
full decode, a duration match, and an existing MP4. It saves `JOB_ID.verification.json`
in the shared video cache. Pass `--job-id JOB_ID` to reconnect without another capture.
Use the official Hermes image selected in the main deployment when that release changes.

## Update Hermes

Rebuild the Hermes image from `deploy/hermes` (see `../runtime-patch/README.md`) and run
`release.sh`. The capture image and its browser pins do not change during a Hermes update.
An in-container Hermes update is not this deployment's backend update path.

## Roll back

`release.sh` retains `hermes-video-capture:rollback` and `hermes-local:rollback` when an image
changes, and lists them in `release-*/rollback-images.txt` under `~/.hermes/deployment/backups/`.
Tag the rollback image with the release tag in the compose file, then recreate only that service:

```sh
docker tag hermes-video-capture:rollback hermes-video-capture:RELEASE_TAG
docker compose --env-file ~/.hermes/.env -f deploy/hermes/compose.yaml up -d --no-deps video-capture
```

Keep the capture service idle during rollback. The same pattern restores Hermes with
`hermes-local:rollback`, `hermes` and `video-worker`; the Hermes image carries its scripts.
Keep both capture volumes; rollback does not delete profiles or media.

The initial migration backup is at
`/Users/senzel/.hermes/deployment/backups/20261026-capture-service/`. It contains the
prior Compose file, prior scripts, prior video cache, and a copy of the verified profile.
The prototype image, stopped test containers, and their anonymous volumes were removed
after verification. Their source changes, verified video, and profile backup remain preserved.
