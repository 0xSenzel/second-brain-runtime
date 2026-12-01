# Keep this version paired with playwright in requirements.in and requirements.txt.
FROM mcr.microsoft.com/playwright/python:v1.64.0-noble@sha256:684df257a1fa0ef3fa288239819984008f560e8f8db5b635ee9e2a50cbcd2e23

ARG DENO_VERSION=2.9.8
ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl unzip \
    && rm -rf /var/lib/apt/lists/*
RUN set -eu; \
    case "$TARGETARCH" in \
      arm64) DENO_TARGET=aarch64-unknown-linux-gnu; DENO_SHA256=d49596c20b9788cf8f5d8ddf644103d4bde56ed239753f0bdb92ba9361d51905 ;; \
      amd64) DENO_TARGET=x86_64-unknown-linux-gnu; DENO_SHA256=e890975bc2549807bbcc0b584ffafda72cc7c93349dd99c80483dd784f6c4609 ;; \
      *) echo "Unsupported Deno target architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    DENO_ASSET="deno-$DENO_TARGET.zip"; \
    DENO_URL="https://github.com/denoland/deno/releases/download/v$DENO_VERSION/$DENO_ASSET"; \
    curl --fail --silent --show-error --location "$DENO_URL" --output "/tmp/$DENO_ASSET"; \
    echo "$DENO_SHA256  /tmp/$DENO_ASSET" | sha256sum --check -; \
    unzip -q "/tmp/$DENO_ASSET" deno -d /tmp; \
    install -m 0755 /tmp/deno /usr/local/bin/deno; \
    rm -f "/tmp/$DENO_ASSET" /tmp/deno
COPY docker/requirements.txt /app/requirements.txt
RUN python -m pip install --no-cache-dir --require-hashes -r /app/requirements.txt

RUN groupadd --gid 10000 capture && useradd --uid 10000 --gid capture --home-dir /var/lib/capture capture \
    && mkdir -p /var/lib/capture /opt/data/cache/videos \
    && chown -R capture:capture /var/lib/capture /opt/data/cache/videos
ENV HOME=/var/lib/capture \
    DOUYIN_PROFILE=/var/lib/capture/douyin-profile \
    DENO_DIR=/tmp/deno-cache \
    DENO_NO_UPDATE_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY scripts/ /app/scripts/
COPY docker/check_runtime.py /app/check_runtime.py
USER capture
RUN xvfb-run -a python /app/check_runtime.py
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3).close()"
# Own one display for the service lifetime. Ubuntu's xvfb-run merges child
# stderr into stdout, so keep it outside the per-job JSON/progress boundary.
CMD ["xvfb-run", "-a", "python", "/app/scripts/capture_service.py"]
