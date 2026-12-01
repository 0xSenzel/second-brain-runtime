FROM nousresearch/hermes-agent:v0.22.5@sha256:9c5561579f3ffdf333401797094ac3a743738d6c25d40f4331c7bf77b694238d

# Inherit the official USER, ENTRYPOINT, CMD and environment unchanged.
# The base must use root during the build. This assertion prevents a silent
# ownership change if the pinned base is replaced during a later update.
RUN /opt/hermes/.venv/bin/python -c 'import os; assert os.geteuid() == 0, "runtime patch build requires the official root user"'
COPY manifest.json apply_runtime.py selfcheck.py test_apply_runtime.py /opt/hermes-runtime/
COPY patched/ /opt/hermes-runtime/patched/
COPY extension/ /opt/durable-video/
COPY plugin/ /opt/hermes/plugins/durable-video/
RUN --network=none /opt/hermes/.venv/bin/python /opt/hermes-runtime/apply_runtime.py \
    && /opt/hermes/.venv/bin/python -m unittest discover -s /opt/hermes-runtime -p test_apply_runtime.py \
    && /opt/hermes/.venv/bin/python /opt/hermes-runtime/selfcheck.py
