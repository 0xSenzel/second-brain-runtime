"""Explicit mapping from collector results and exceptions to capture_errors codes.

Everything here is pure so it can be tested without a service. The mapping is a table,
not a text search: decisions never depend on message wording.
"""
from __future__ import annotations

import errno
import http.client
import json
import re
import socket
import subprocess
import urllib.error
from urllib.parse import urlsplit

from capture_errors import CODES, CaptureError

MESSAGE_LIMIT = 300

# Codes that collectors (capture-douyin.py, capture-post.py, capture_youtube.py) already emit.
COLLECTOR_CODES = {
    "request_blocked": "blocked_access",
    "access_required": "blocked_access",
    "rate_limited": "blocked_access",
    "network_policy_blocked": "blocked_access",
    "size_limit_exceeded": "size_limit",
    "temporary_space_limit_exceeded": "size_limit",
    "timeout": "timeout",
    "douyin_hydration_timeout": "timeout",
    "network_error": "transient_network",
    "unsupported_format": "unsupported",
    "playlist_not_supported": "unsupported",
    "live_stream_active": "unsupported",
    "unsupported_source": "unsupported",
    "video_id_mismatch": "verification_failed",
    "duration_mismatch": "verification_failed",
    "decode_failed": "verification_failed",
    "missing_audio": "verification_failed",
    "download_incomplete": "verification_failed",
}

# Transport failures. A plain TimeoutError here is a socket timeout; the capture deadline
# is raised as CaptureError("timeout") or subprocess.TimeoutExpired and is matched first.
NETWORK_ERRORS = (socket.gaierror, ConnectionError, urllib.error.URLError,
                  http.client.HTTPException, TimeoutError)

_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>)\]]+")
_SECRET = re.compile(r"(?i)\b(cookie|set-cookie|authorization|token|signature|sessionid|secret|x-bogus|msToken)"
                     r"\s*[:=]\s*[^\s;,]+")
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_QUERY = re.compile(r"\?[^\s'\"<>]*=[^\s'\"<>]*")


def _strip_url(match):
    try:
        parts = urlsplit(match.group(0))
        host = parts.hostname or ""
        return f"{parts.scheme}://{host}{parts.path}" if host else "[url]"
    except ValueError:
        return "[url]"


def sanitize_message(text, limit=MESSAGE_LIMIT) -> str:
    """Remove URL queries, fragments, credentials, and cookie or token values."""
    value = str(text or "")
    value = _URL.sub(_strip_url, value)
    value = _BEARER.sub("bearer [redacted]", value)
    value = _SECRET.sub(lambda m: m.group(1) + "=[redacted]", value)
    value = _QUERY.sub("", value)
    value = " ".join(value.split())
    return value[: limit - 1] + "…" if len(value) > limit else value


def normalize_collector_code(code) -> str:
    """Map a collector's own error_code to a shared code. Unknown or missing -> collector_failed."""
    code = str(code or "")
    if code in CODES:
        return code
    return COLLECTOR_CODES.get(code, "collector_failed")


def classify_exception(exc: BaseException) -> tuple[str, str]:
    """Return (code, safe message) for an exception raised while a job ran."""
    name = type(exc).__name__
    if isinstance(exc, CaptureError):
        return exc.code, sanitize_message(str(exc))
    if isinstance(exc, subprocess.TimeoutExpired):
        code = "timeout"
    elif isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        code = "insufficient_space"
    elif isinstance(exc, json.JSONDecodeError):
        code = "collector_failed"  # the collector produced unreadable output
    elif isinstance(exc, NETWORK_ERRORS):
        code = "transient_network"
    elif isinstance(exc, ValueError):
        code = "verification_failed"  # raised by validation of the collector's result
    else:
        code = "collector_failed"
    detail = sanitize_message(str(exc))
    return code, f"capture worker failed ({name}): {detail}" if detail else f"capture worker failed ({name})"


def result_failure(result: dict, *, cancelled: bool = False) -> tuple[str, str]:
    """Return (code, safe message) for a collector result that is not ok."""
    if cancelled or result.get("status") == "cancelled":
        return "cancelled", sanitize_message(result.get("error")) or "Capture was cancelled."
    code = normalize_collector_code(result.get("error_code"))
    return code, sanitize_message(result.get("error")) or "capture failed"


_LEGACY_STRINGS = {
    "capture interrupted by service restart": "service_restart",
    "captured media checksum changed after verification": "verification_failed",
}


def stored_failure_code(job: dict) -> str | None:
    """Code for a failed, cancelled, or expired job record, including records saved before codes."""
    status = job.get("status")
    if status not in {"failed", "cancelled", "expired"}:
        return None
    if job.get("error_code") in CODES:
        return job["error_code"]
    if status in {"cancelled", "expired"}:
        return status
    if job.get("error") in _LEGACY_STRINGS:
        return _LEGACY_STRINGS[job["error"]]
    result = job.get("result") or {}
    return normalize_collector_code(result.get("error_code"))
