#!/bin/sh
# Ordered release: build capture, build Hermes, test those built images, require
# an idle capture service, tag rollback images, then recreate capture first and
# Hermes second.
# Secrets stay outside the repo: HERMES_ENV_FILE (default ~/.hermes/.env).
set -eu
umask 077

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ENV_FILE=${HERMES_ENV_FILE:-$HOME/.hermes/.env}
RECORDS=${HERMES_RELEASE_RECORDS:-$HOME/.hermes/deployment/backups}
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/Applications/OrbStack.app/Contents/MacOS/bin:$PATH"

compose() {
  docker compose --env-file "$ENV_FILE" -f "$HERE/compose.yaml" "$@"
}

check_idle() {
  if [ "$(docker inspect --format '{{.State.Running}}' hermes-video-capture 2>/dev/null || true)" = true ]; then
    docker exec hermes-video-capture python -c '
import json, sys, urllib.request
with urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=5) as response:
    health = json.load(response)
active = health.get("active_job")
queued = health.get("queued_jobs", 0)
worker_running = health.get("worker_running", False)
if active or queued or worker_running:
    detail = "active job " + str(active) if active else ""
    if queued:
        detail += (", " if detail else "") + str(queued) + " queued job(s)"
    if worker_running:
        detail += (", " if detail else "") + "queue worker running"
    sys.exit("Capture service is not idle (" + detail + "). Inspect pending work before releasing.")
'
  fi
}

# Tag the image a running container uses as <repository>:rollback, unless the
# release keeps that image. Prints one line for each tag it wrote.
tag_rollback() {
  container=$1
  repository=$2
  new=$3
  previous=$(docker inspect --format '{{.Image}}' "$container" 2>/dev/null || true)
  if [ -n "$previous" ] && [ "$previous" != "$new" ]; then
    docker tag "$previous" "$repository:rollback"
    printf '%s %s:rollback %s\n' "$container" "$repository" "$previous"
  fi
}

if [ ! -f "$ENV_FILE" ]; then
  echo "Env file not found: $ENV_FILE (set HERMES_ENV_FILE)." >&2
  exit 1
fi

# 1. Build capture, then Hermes. Neither build touches a running container.
compose build --provenance=false video-capture
compose build --provenance=false hermes
CAPTURE_IMAGE_REF=$(compose config --images video-capture)
HERMES_IMAGE_REF=$(compose config --images hermes)
NEW_CAPTURE=$(docker image inspect --format '{{.Id}}' "$CAPTURE_IMAGE_REF")
NEW_HERMES=$(docker image inspect --format '{{.Id}}' "$HERMES_IMAGE_REF")

# 2. Test the images just built, so the release ships exactly what passed.
# A failure stops here; no container has changed.
CAPTURE_IMAGE=$CAPTURE_IMAGE_REF HERMES_IMAGE=$HERMES_IMAGE_REF sh "$HERE/check.sh"

# 3. Capture must be idle before it is recreated.
check_idle

# 4. Tag rollback images: hermes-video-capture:rollback and hermes-local:rollback.
RECORD="$RECORDS/release-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$RECORD"
{
  tag_rollback hermes-video-capture hermes-video-capture "$NEW_CAPTURE"
  tag_rollback hermes hermes-local "$NEW_HERMES"
} > "$RECORD/rollback-images.txt"

# 5. Hermes loads its skills from the image (video-capture/skills). List that folder in
# skills.external_dirs and move aside local copies that would hide it; see skills_install.py.
docker run --rm --user hermes --env HERMES_HOME=/opt/data \
  --mount type=volume,source=hermes-data,target=/opt/data \
  --entrypoint /opt/hermes/.venv/bin/python "$HERMES_IMAGE_REF" /opt/durable-video/skills_install.py \
  > "$RECORD/skills-install.json"
cat "$RECORD/skills-install.json"

# 6. Capture first, then the Hermes services that call it.
compose up -d --no-deps --wait --wait-timeout 60 video-capture capture-gateway
compose up -d --no-deps hermes video-worker

printf 'Released capture %s and Hermes %s. Rollback records: %s\n' "$CAPTURE_IMAGE_REF" "$HERMES_IMAGE_REF" "$RECORD"
