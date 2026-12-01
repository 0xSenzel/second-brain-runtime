"""Pin a test module to the image that owns it.

Capture image (hermes-video-capture): collectors, capture service, extractor
and process_video tests.
Hermes image (hermes-local:durable-video-*): the durable workflow and the
ffmpeg 7+ frame sampling that run in the Hermes worker.
Each module runs in exactly one image; the other image skips it with a reason.
"""
import os
import unittest

IN_HERMES_IMAGE = os.path.isdir("/opt/hermes/.venv")


def require_hermes_image(module_name):
    if not IN_HERMES_IMAGE:
        raise unittest.SkipTest(
            f"{module_name} runs in the Hermes image (workflow worker and its ffmpeg); "
            "see deploy/hermes/check.sh"
        )
