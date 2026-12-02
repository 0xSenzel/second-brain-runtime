FROM nousresearch/hermes-agent:v0.22.5@sha256:9c5561579f3ffdf333401797094ac3a743738d6c25d40f4331c7bf77b694238d

# Inherit the official USER, ENTRYPOINT, CMD and environment unchanged.
# The base must use root during the build. This assertion prevents a silent
# ownership change if the pinned base is replaced during a later update.
RUN /opt/hermes/.venv/bin/python -c 'import os; assert os.geteuid() == 0, "runtime patch build requires the official root user"'
# Build context is deploy/hermes (see ../compose.yaml), so one image carries the
# runtime patch and the video-capture scripts. Select this file with
# `-f runtime-patch/Dockerfile`; Dockerfile.dockerignore limits what is sent.
COPY runtime-patch/manifest.json runtime-patch/apply_runtime.py runtime-patch/selfcheck.py runtime-patch/test_apply_runtime.py /opt/hermes-runtime/
COPY runtime-patch/patched/ /opt/hermes-runtime/patched/
COPY runtime-patch/extension/ /opt/durable-video/
COPY runtime-patch/plugin/ /opt/hermes/plugins/durable-video/
# Copy the video scripts before the self-check: intake and retention import the capture
# platform registry from them, and the self-check runs those tests.
COPY video-capture/scripts/ /opt/video-capture/scripts/
# Hermes skills: the repository is the source of truth. release.sh lists this folder in
# skills.external_dirs (read-only to Hermes's curator); see extension/skills_install.py.
COPY video-capture/skills/ /opt/video-capture/skills/
RUN --network=none /opt/hermes/.venv/bin/python /opt/hermes-runtime/apply_runtime.py \
    && /opt/hermes/.venv/bin/python -m unittest discover -s /opt/hermes-runtime -p test_apply_runtime.py \
    && /opt/hermes/.venv/bin/python /opt/hermes-runtime/selfcheck.py

# Hermes-side video scripts: code, immutable, root-owned. The data volume at
# /opt/data holds only data. The capture service has its own copy of scripts/
# in the capture image; its capture-douyin.py is the service worker. In Hermes,
# capture.py is the client, and capture-douyin.py is the legacy-name wrapper.
RUN --network=none cd /opt/video-capture/scripts \
    && mv capture-client-douyin.py capture-douyin.py \
    && chmod 0755 capture.py capture-douyin.py capture-youtube.py \
    && /opt/hermes/.venv/bin/python -m compileall -q . \
    && /opt/hermes/.venv/bin/python -c 'import runtime_paths, capture_errors, capture_platforms, social_video_workflow, extract_video_info, process_video, capture_remote' \
    && /opt/hermes/.venv/bin/python -c 'import sys; sys.path.insert(0, "/opt/durable-video"); import skills_install; names = skills_install.skill_names(skills_install.REPO_SKILLS); assert "short-video-capture" in names, names'
