# Verified video capture

This repository owns the Douyin, TikTok, and YouTube collectors, their private capture service,
the Hermes clients, and the media-processing scripts. The main Hermes service uses the
official Hermes image. Capture updates do not rebuild Hermes or change its Python environment.

## Runtime boundaries

| Component | Responsibility | Persistent data |
| --- | --- | --- |
| Official Hermes container | Agent, transcription, visual analysis, and standard-library capture client | `hermes-data` |
| `hermes-video-capture` | Browser navigation, YouTube download, matched metadata, and full audio/video decode | `hermes-capture-state` |
| Shared video cache | Captured media available at the same path in both containers | `hermes-capture-media` |

The capture image extends Microsoft's Playwright Python image, pinned by version and
digest. Its Python dependencies use a lockfile with hashes. The build checks headed
Chromium, a writable profile, and full audio/video decode as the runtime user.

The capture service has a private Docker interface and no published port. It has no
Docker socket, Hermes credentials, or vault mount. Browser and media checks cover public
destinations and redirects. YouTube requests pass through a short-lived local CONNECT
gate that allows only YouTube hosts resolved to public addresses. This gate is an internal
worker boundary, not an external proxy. The client uses the private service address
supplied by `VIDEO_CAPTURE_URL`; users submit HTTPS Douyin, TikTok, or YouTube URLs.

The YouTube worker uses pinned yt-dlp `2026.08.19`, yt-dlp-ejs `0.8.0`, and Deno `2.9.8`.
It accepts one public, completed video or Short at up to 1080p and 2 GiB. It uses no account
cookies or user-supplied proxy settings. YouTube can block anonymous automated requests;
the service reports those blocks separately from sign-in requirements.

The virtual display belongs to the service lifetime. Ubuntu's `xvfb-run` merges its
child's standard error into standard output. Running that wrapper outside the service
keeps each capture's JSON result separate from its progress log.

The service also captures single TikTok videos with `capture-post.py`, using the image's
pinned Playwright browser. It accepts a TikTok result only when the post ID, first-party
post metadata, and HTTPS TikTok media hosts match the requested post. Hermes has no local
TikTok browser runner, so every saved `capture_job_id` is a service job ID.

## Capture and reconnect

From the host, start a Douyin capture through Hermes:

```sh
docker exec --user hermes hermes /opt/data/scripts/capture-douyin.py \
  'https://v.douyin.com/xPT6-IlysBI/'
```

The client prints a job ID before waiting. After a client timeout or disconnection,
inspect the saved job:

```sh
docker exec --user hermes hermes /opt/data/scripts/capture-douyin.py --status JOB_ID
```

To wait for that job's result, run:

```sh
docker exec --user hermes hermes /opt/data/scripts/capture-douyin.py --wait JOB_ID
```

Replace `JOB_ID` with the reported capture job ID. The service runs one capture at a time
and keeps up to 16 pending jobs. It matches reusable captures by platform and canonical
video ID. A verified completed capture can be reused while its media remains available.
Client termination does not stop a capture. A service restart marks an interrupted job as
failed and retains its progress. Cancel a queued or running job with `capture-youtube.py
--cancel JOB_ID` or `capture-douyin.py --cancel JOB_ID`.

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
docker exec --user hermes hermes /opt/data/scripts/capture-youtube.py \
  'https://youtu.be/0M7EXtYko04'
```

To pass verified YouTube media into the transcription and frame-analysis pipeline, run:

```sh
docker exec --user hermes hermes /opt/hermes/.venv/bin/python \
  /opt/data/scripts/extract_video_info.py 'https://youtu.be/0M7EXtYko04'
```

The integrated extractor reports capture, transcription, and visual-analysis results
separately. `status: partial` means at least one analysis component needs review. A capture
with `error_code: request_blocked` means YouTube blocked the anonymous request; it does not
prove that the video requires sign-in. Use `capture-youtube.py --status JOB_ID` or
`--wait JOB_ID` to inspect or reconnect to a saved job.

Check the installed analysis runtime without processing media:

```sh
docker exec --user hermes hermes /opt/hermes/.venv/bin/python \
  /opt/data/scripts/extract_video_info.py --preflight
```

For a video longer than 10 minutes or a captured file of at least 30 MiB, capture it first
with `capture-youtube.py`. Prepare a retained analysis job by capture job ID:

```sh
docker exec --user hermes hermes /opt/hermes/.venv/bin/python \
  /opt/data/scripts/process_video.py prepare --capture-job-id JOB_ID --visual-mode speech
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

### Error codes, queue, and health

Every failed, cancelled, or expired job has an `error_code` from `scripts/capture_errors.py`
and a safe `error` message (no URL queries, cookies, or tokens). `capture_classify.py` holds
the mapping from collector codes and exceptions to those codes. The client and the CLI JSON
output return the same `error_code`. The workflow retries only retryable codes, with
exponential backoff (30 s, then 60 s, 120 s, ... capped at 30 min) and stops after 5 attempts.

The service keeps a SQLite lookup index at `/var/lib/capture/jobs.sqlite3`. `job.json` stays
the source of truth, and the service rebuilds the index from those files at startup. Queued
jobs resume in submission order after a restart. `CAPTURE_WORKERS` (default `1`, maximum `8`)
sets how many jobs run at once. At most one job runs per platform at a time.

`GET /jobs/JOB_ID?wait=SECONDS` returns when the job leaves `queued` or `running`, or after
the timeout (at most 30 s). The client uses it and falls back to polling on an older service.
`GET /health` lists, per platform since the service started, completed jobs, failed jobs by
`error_code`, the last failure, and the consecutive failure count.

## Update capture

For this deployment, run:

```sh
/Users/senzel/.hermes/deployment/update-video-capture.sh
```

The updater refuses while a capture is active, queued, or its queue worker is running. It builds the capture image and runs
its tests without external network access. If runtime files and settings match the
running image, it keeps that container and image. If client files also match, it skips
installation and creates no client backup. Build metadata alone does not cause a restart.

For a changed runtime, the updater retains one image under `hermes-video-capture:rollback`
and recreates only capture. For changed client files, it backs up and installs the eleven
managed client and skill files. Hermes keeps running. Unrelated scripts and user data remain unchanged.

When you change yt-dlp, EJS, or Deno pins, build and accept the candidate before updating:

```sh
python3 docker/candidate_runtime.py --image hermes-video-capture:CANDIDATE \
  --build --network deployment_capture --report /private/tmp/capture-candidate.json
VIDEO_CAPTURE_CANDIDATE_ACCEPTANCE=/private/tmp/capture-candidate.json \
  /Users/senzel/.hermes/deployment/update-video-capture.sh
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

Change the capture release tag in `docker/compose.yaml`, then run the updater. Keep the
browser image and Python Playwright version paired. For a patch that only changes capture
scripts, keep the runtime pins and run the updater.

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

Follow the [deployment update procedure](../deployment/README.md#routine-container-updates).
Pull and recreate only the `hermes` service. The capture image and its browser pins do
not change during a Hermes update. An in-container Hermes update is not this deployment's
backend update path.

## Roll back capture

The updater prints its records directory under `deployment/backups/`. It retains one
rollback image, `hermes-video-capture:rollback`, when the runtime changes. Tag that image
with the release tag in `docker/compose.yaml`, then recreate only `video-capture`. Keep
the service idle during rollback. An unchanged update needs no image rollback.

The client's installation record names its backup inside Hermes. That backup includes
the exact installer used for deployment. To restore the prior managed files, run:

```sh
docker exec --user hermes hermes /opt/hermes/.venv/bin/python \
  BACKUP_DIR/install_client.py --rollback BACKUP_DIR
```

Replace `BACKUP_DIR` with the recorded in-container backup directory. Rollback refuses
if a managed file changed after deployment. Preserve that change before resolving the
conflict. Keep both capture volumes; rollback does not require deleting profiles or media.

The initial migration backup is at
`/Users/senzel/.hermes/deployment/backups/20261026-capture-service/`. It contains the
prior Compose file, prior scripts, prior video cache, and a copy of the verified profile.
The prototype image, stopped test containers, and their anonymous volumes were removed
after verification. Their source changes, verified video, and profile backup remain preserved.
