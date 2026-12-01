"""Single source for the data locations that scripts in this directory use.

The scripts are code and are baked into the Hermes image at an immutable path.
The data root is a separate volume. Override it with VIDEO_DATA_ROOT.
"""
from __future__ import annotations

import os
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
DATA_ROOT = Path(os.environ.get("VIDEO_DATA_ROOT") or "/opt/data")
MEDIA_CACHE = DATA_ROOT / "cache" / "videos"
WORK_ROOT = DATA_ROOT / "social-video-work"
JOBS_ROOT = DATA_ROOT / "video-jobs"
HF_CACHE = DATA_ROOT / "cache" / "huggingface"
ASR_PYTHON = DATA_ROOT / "venvs" / "short-video-asr" / "bin" / "python"
