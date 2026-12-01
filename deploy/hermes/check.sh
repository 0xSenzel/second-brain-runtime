#!/bin/sh
# Test gate for the Hermes deployment. Runs every suite in the image that owns it
# and exits non-zero if any suite fails. All containers run offline with read-only
# source mounts and never touch running containers or ~/.hermes.
#
#   capture image : video-capture collectors, capture service, extractor,
#                   process_video (every tests/test_*.py except the four below)
#   Hermes image  : video-capture workflow and frame sampling
#                   (test_video_sampling, test_workflow_runtime,
#                   test_social_video_workflow, test_capture_deadline_workflow)
#                   and the runtime-patch extension tests
#
# The images default to the release tags in compose.yaml, the images release.sh
# builds and ships. Override them with CAPTURE_IMAGE and HERMES_IMAGE.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
CAPTURE_IMAGE=${CAPTURE_IMAGE:-$(docker compose -f "$here/compose.yaml" config --images video-capture)}
HERMES_IMAGE=${HERMES_IMAGE:-$(docker compose -f "$here/compose.yaml" config --images hermes)}
HERMES_PYTHON=/opt/hermes/.venv/bin/python
HERMES_MODULES="test_video_sampling test_workflow_runtime test_social_video_workflow test_capture_deadline_workflow"

capture_dir=$here/video-capture
patch_dir=$here/runtime-patch

for image in "$CAPTURE_IMAGE" "$HERMES_IMAGE"; do
    docker image inspect "$image" >/dev/null 2>&1 || {
        echo "check.sh: image $image is not available locally" >&2
        exit 1
    }
done

ro() { printf 'type=bind,source=%s,target=%s,readonly' "$1" "$2"; }
failed=0

run() {
    label=$1
    shift
    echo "== $label"
    if "$@"; then
        echo "-- $label: ok"
    else
        echo "-- $label: FAILED" >&2
        failed=1
    fi
}

run "video-capture suite in $CAPTURE_IMAGE" \
    docker run --rm --network none \
    --mount "$(ro "$capture_dir/scripts" /app/scripts)" \
    --mount "$(ro "$capture_dir/tests" /app/tests)" \
    --mount "$(ro "$capture_dir/skills" /app/skills)" \
    --mount "$(ro "$capture_dir/docker" /app/docker)" \
    --entrypoint python "$CAPTURE_IMAGE" -B -m unittest discover -s /app/tests

# shellcheck disable=SC2086 # the module list is intentionally word-split
run "video-capture workflow and sampling in $HERMES_IMAGE" \
    docker run --rm --network none \
    --mount "$(ro "$capture_dir/scripts" /app/scripts)" \
    --mount "$(ro "$capture_dir/tests" /app/tests)" \
    --mount "$(ro "$capture_dir/skills" /app/skills)" \
    --mount "$(ro "$capture_dir/docker" /app/docker)" \
    --workdir /app/tests \
    --entrypoint "$HERMES_PYTHON" "$HERMES_IMAGE" -B -m unittest $HERMES_MODULES

run "runtime-patch extension in $HERMES_IMAGE" \
    docker run --rm --network none \
    --mount "$(ro "$patch_dir/extension" /opt/durable-video)" \
    --mount "$(ro "$patch_dir/plugin" /opt/hermes/plugins/durable-video)" \
    --mount "$(ro "$capture_dir/scripts" /opt/video-capture/scripts)" \
    --workdir /opt/durable-video \
    --entrypoint "$HERMES_PYTHON" "$HERMES_IMAGE" \
    -B -m unittest discover -s tests -p 'test_*.py'

if [ "$failed" -ne 0 ]; then
    echo "check.sh: FAILED" >&2
    exit 1
fi
echo "check.sh: all suites passed"
