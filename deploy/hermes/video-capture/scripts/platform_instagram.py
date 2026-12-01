"""Instagram: public posts and Reels, captured anonymously by a headless browser.

Public share links open without an account, so the collector never signs in and the
capture container holds no Instagram credentials. A post that shows a login wall fails
with ``access_required`` (code ``blocked_access``).

Identity is the shortcode in the URL (``/p/CODE/``, ``/reel/CODE/``, ``/reels/CODE/``,
``/tv/CODE/``, with or without a ``/USERNAME/`` prefix). Shortcodes are not numeric, so
retention matches them through the registry's ``identity_keys``.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

from capture_base import Platform, build_record, check_post_identity, host_under, inside, validate_first_party_url

VIDEO_SOURCE = "matched-instagram-shortcode-post-metadata-full-decode"
CAROUSEL_SOURCE = "matched-instagram-shortcode-post-metadata-slide-media"
MIN_VIDEO_BYTES = 50_000
MIN_IMAGE_BYTES = 5_000
SHORTCODE = re.compile(r"/(?:p|reels?|tv)/([A-Za-z0-9_-]{5,})(?:/|$)")


def verify(platform: Platform, result: dict, outdir, requested_url: str | None) -> None:
    requested_url = requested_url or result.get("submitted_url", "")
    kind = result.get("kind")
    if kind not in {"video", "note"}:
        raise ValueError("Instagram capture supports videos, Reels, and carousels only")
    label = VIDEO_SOURCE if kind == "video" else CAROUSEL_SOURCE
    if (result.get("platform") != "instagram" or result.get("submitted_url") != requested_url
            or result.get("media_source_verified") is not True
            or result.get("post_metadata_verified") is not True
            or result.get("source_verification") != label):
        raise ValueError("capture did not verify Instagram post metadata and media")
    post_id = check_post_identity(platform, result, requested_url)
    source = result.get("post_metadata_source") or {}
    if (source.get("scheme") != "https" or source.get("port") not in (None, 443)
            or not host_under(source.get("host"), platform.metadata_roots)):
        raise ValueError("capture metadata did not come from Instagram over HTTPS")
    if kind == "note":
        verify_carousel(platform, result, outdir, post_id)
        return
    if (result.get("media_source_scheme") != "https" or result.get("media_download_scheme") != "https"
            or not host_under(result.get("media_source_host"), platform.media_roots)
            or not host_under(result.get("media_download_host"), platform.media_roots)):
        raise ValueError("capture did not prove an HTTPS first-party Instagram media source")
    integrity = result.get("integrity") or {}
    if integrity.get("full_decode") is not True:
        raise ValueError("Instagram video did not pass a full decode")
    duration_ms = result.get("duration_ms")
    if duration_ms is not None:
        expected, actual = float(duration_ms) / 1000, float(result["media_duration_s"])
        if not all(math.isfinite(v) and v > 0 for v in (expected, actual)):
            raise ValueError("capture returned an invalid video duration")
        if abs(expected - actual) > max(1.0, expected * 0.01):
            raise ValueError("video duration does not match post metadata")
    path = Path(str(result.get("file") or "")).resolve()
    try:
        size = int(result["bytes"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Instagram capture returned an invalid media size") from exc
    if (not inside(path, outdir) or path.stem != post_id
            or size < MIN_VIDEO_BYTES or size > platform.max_bytes or path.stat().st_size != size):
        raise ValueError("Instagram media is missing or does not match its report")


def verify_carousel(platform: Platform, result: dict, outdir, post_id: str) -> None:
    """Every slide present, in order, in the job directory, from first-party media hosts."""
    files, slides = result.get("files"), result.get("slides")
    expected = result.get("expected_count")
    if (not isinstance(files, list) or not isinstance(slides, list) or not isinstance(expected, int)
            or isinstance(expected, bool) or not 1 <= expected <= platform.max_assets
            or result.get("missing_slides") or result.get("downloaded_count") != expected
            or len(files) != expected or len(slides) != expected or len(set(files)) != expected):
        raise ValueError("Instagram carousel did not capture every slide")
    for number, (filename, slide) in enumerate(zip(files, slides), 1):
        path = Path(str(filename)).resolve()
        if (not isinstance(slide, dict) or slide.get("slide") != number or slide.get("downloaded") is not True
                or slide.get("file") != filename or slide.get("media_type") not in {"video", "image"}):
            raise ValueError("Instagram carousel slides are incomplete or out of order")
        minimum = MIN_VIDEO_BYTES if slide["media_type"] == "video" else MIN_IMAGE_BYTES
        if not inside(path, outdir) or path.stem != f"{post_id}_{number - 1}" or path.stat().st_size < minimum:
            raise ValueError("Instagram carousel slide is missing or does not belong to this post")
        if (slide.get("source_scheme") != "https" or slide.get("download_scheme") != "https"
                or not host_under(slide.get("source_host"), platform.media_roots)
                or not host_under(slide.get("download_host"), platform.media_roots)):
            raise ValueError("Instagram carousel slide did not come from an HTTPS first-party host")


def normalize(platform: Platform, job: dict, result: dict, hashes: dict) -> dict:
    carousel = result.get("kind") == "note"
    duration_ms = result.get("duration_ms")
    if carousel:
        files = list(result.get("files") or [])
        slides = result.get("slides") or []
        media_types = [slide.get("media_type") for slide in slides]
        media = [{"index": i, "source_host": s.get("source_host"), "download_host": s.get("download_host")}
                 for i, s in enumerate(slides)]
    else:
        files, media_types = [result["file"]], "video"
        media = [{"index": 0, "source_host": result.get("media_source_host"),
                  "download_host": result.get("media_download_host")}]
    return build_record(
        platform, job, result, kind="carousel" if carousel else "video",
        canonical_id=str(result.get("post_id") or ""), canonical_url=result.get("final_url"),
        files=files, media_type=media_types,
        metadata={"creator": result.get("creator"), "description": result.get("description"),
                  "duration_s": float(duration_ms) / 1000 if duration_ms else None},
        provenance={"verification": result.get("source_verification"),
                    "metadata_source": result.get("post_metadata_source"), "media": media},
        integrity={"full_decode": (result.get("integrity") or {}).get("full_decode") is True,
                   "media_duration_s": result.get("media_duration_s")},
        hashes=hashes,
    )


def _validate(url: str) -> None:
    validate_first_party_url(PLATFORM, url)
    if not SHORTCODE.search(url.split("?", 1)[0]):
        raise ValueError("Instagram URL must name one post or Reel (/p/, /reel/, or /tv/)")


PLATFORM = Platform(
    "instagram", "capture-instagram.py", roots=("instagram.com",),
    validate_url=_validate, verifier=verify, normalize=normalize,
    post_id_re=SHORTCODE,
    media_roots=("cdninstagram.com", "fbcdn.net"),
    image_roots=("cdninstagram.com", "fbcdn.net"),
    metadata_roots=("instagram.com",), kinds=("video", "carousel"),
)
