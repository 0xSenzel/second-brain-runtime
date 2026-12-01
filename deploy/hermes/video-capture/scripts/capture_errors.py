"""Typed capture failures shared by collectors, the capture service, the client, and the workflow.

Decisions use ``code``, never the message text. Messages are safe to show to the user and
must not contain signed URLs, cookies, or tokens.
"""
from __future__ import annotations

# code -> retryable by the workflow without user action
CODES = {
    "not_found": True,            # the service has no record of a saved job ID
    "service_restart": True,      # the service restarted while the job ran
    "expired": True,              # scratch media expired before retention
    "transient_network": True,    # DNS, connection reset, HTTP 5xx, short-link resolution flake
    "tracking_interrupted": True, # the client lost contact; the job may still be running
    "service_busy": True,         # the service refused a new job: queue full or low disk
    "timeout": False,             # a collector exceeded its deadline
    "blocked_access": False,      # captcha, login, region or age gate
    "verification_failed": False, # identity, provenance, size, or checksum proof failed
    "unsupported": False,         # URL or media kind the service does not capture
    "cancelled": False,
    "insufficient_space": False,
    "size_limit": False,
    "collector_failed": False,    # any other collector failure
}


class CaptureError(RuntimeError):
    """A capture failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str = ""):
        if code not in CODES:
            raise ValueError(f"unknown capture error code: {code}")
        super().__init__(message or code)
        self.code = code

    @property
    def retryable(self) -> bool:
        return CODES[self.code]


def is_retryable(code: str | None) -> bool:
    return bool(code) and CODES.get(code, False)
