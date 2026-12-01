"""The capture platform registry. Each platform lives in its own ``platform_NAME.py``.

To add a platform, write ``platform_NAME.py`` (URL rules, verifier, normalizer) and its
collector, then list the module in ``_MODULES``. The capture service, intake, retention,
and Hermes read everything else from here.

The service calls ``verify_result`` once, on the collector's report, and stores the record
from ``record_for``. Hermes checks only what can change after capture: job ownership, file
location, size, and SHA-256. Standard library only, so both images can import it.
"""
from __future__ import annotations

import importlib

from capture_base import (  # noqa: F401  re-exported for existing callers
    MAX_MEDIA_BYTES, RECORD_SCHEMA, CaptureError, Platform, VerificationFailed, host_under, hostname,
)

_MODULES = ("platform_youtube", "platform_tiktok", "platform_douyin", "platform_instagram")
PLATFORMS: dict[str, Platform] = {}
for _name in _MODULES:
    _platform = importlib.import_module(_name).PLATFORM
    PLATFORMS[_platform.name] = _platform

# Constants that tests and collectors still import from here.
from platform_tiktok import (  # noqa: E402,F401
    CAROUSEL_SOURCE as TIKTOK_CAROUSEL_SOURCE, MIN_SLIDE_BYTES as TIKTOK_MIN_SLIDE_BYTES,
    MIN_VIDEO_BYTES as TIKTOK_MIN_VIDEO_BYTES, VIDEO_SOURCE as TIKTOK_VIDEO_SOURCE,
)
YOUTUBE_MEDIA_LIMIT = MAX_MEDIA_BYTES


def get(name: str) -> Platform:
    try:
        return PLATFORMS[name]
    except KeyError:
        raise ValueError(f"unsupported capture platform: {name}") from None


def detect(url: str, default: str | None = None) -> str:
    """Name the platform whose host serves ``url``; ValueError for any other host.

    With ``default`` set, an unknown or malformed host returns the default instead.
    """
    host = hostname(url)
    for platform in PLATFORMS.values():
        if platform.matches_host(host):
            return platform.name
    if default is not None:
        return default
    names = ", ".join(sorted(PLATFORMS))
    raise ValueError(f"URL host is not an allowlisted capture domain ({names})")


def recognizes(url: str) -> bool:
    """True when a registered platform serves ``url``'s host. Telegram intake uses this.

    Intake recognizes the link only; the workflow validates it, so a bad link of a known
    platform gets a visible ``unsupported`` result instead of being ignored.
    """
    return detect(url, default="") != ""


def accepts(url: str) -> bool:
    """True when some platform accepts ``url`` for capture."""
    try:
        get(detect(url)).validate_url(url)
    except ValueError:
        return False
    return True


def identity_keys(url: str) -> set[str]:
    """Post or video IDs in ``url`` for any platform. Retention matches vault notes with these."""
    try:
        return get(detect(url)).identity_keys(url)
    except ValueError:
        return set()


def verify_result(result: dict, outdir, requested_url: str | None = None,
                  platform: str | None = None) -> None:
    """Reject incomplete provenance and media outside this capture's directory.

    Incomplete or failed results are returned unchanged for the caller to report; only a
    result that claims success is verified. ``platform`` is the job's platform: when given,
    it selects the verifier and the result may not claim a different one. Raises
    ``CaptureError("verification_failed")``.
    """
    if result.get("ok") is not True or result.get("status") != "complete":
        return
    if platform is not None:
        if result.get("platform") not in (None, platform):
            raise VerificationFailed("capture result names a different platform than its job")
        chosen = get(platform)
    else:
        chosen = PLATFORMS.get(result.get("platform")) or PLATFORMS["douyin"]
    try:
        chosen.verify(result, outdir, requested_url)
    except CaptureError:
        raise
    except KeyError as exc:
        raise VerificationFailed(f"capture result is missing {exc}") from exc
    except (ValueError, TypeError, OSError) as exc:
        raise VerificationFailed(str(exc)) from exc


def record_for(job: dict, hashes: dict | None = None) -> dict | None:
    """The capture record of a completed job, or None.

    A job saved by the service since records existed carries ``record``. For an older job,
    build it from the stored result; its single-file hash comes from the result.
    """
    if job.get("record"):
        return job["record"]
    result = job.get("result") or {}
    if result.get("ok") is not True or job.get("status") not in {"complete", "expired"}:
        return None
    platform = PLATFORMS.get(job.get("platform"))
    if platform is None:
        return None
    if hashes is None:
        digest = result.get("sha256") or (result.get("integrity") or {}).get("sha256")
        hashes = {str(result["file"]): digest} if result.get("file") and digest else {}
    try:
        return platform.record(job, result, hashes)
    except (KeyError, TypeError, ValueError):
        return None
