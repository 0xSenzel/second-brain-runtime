"""One definition of every capture platform: URL rules, media hosts, collector, and verifier.

The capture service calls ``verify_result`` once, on the collector's report. Nothing else
re-implements these rules. A Hermes-side caller only checks what can change after capture
(job ownership, file location, size, SHA-256).

This module uses only the standard library, ``capture_errors``, and ``youtube_urls`` so both
the capture image and the Hermes image can import it.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from capture_errors import CaptureError
from youtube_urls import MAX_MEDIA_BYTES, YOUTUBE_HOSTS, parse_youtube_url

YOUTUBE_MEDIA_LIMIT = MAX_MEDIA_BYTES
TIKTOK_MIN_VIDEO_BYTES = 100_000
TIKTOK_MIN_SLIDE_BYTES = 10_000
TIKTOK_VIDEO_SOURCE = "matched-tiktok-post-id-post-metadata-media-field"
TIKTOK_CAROUSEL_SOURCE = "matched-tiktok-post-id-post-metadata-slide-images"


class VerificationFailed(CaptureError, ValueError):
    """``CaptureError("verification_failed")`` that older callers can still catch as ``ValueError``."""

    def __init__(self, message: str = ""):
        super().__init__("verification_failed", message)


def host_under(host, roots) -> bool:
    """True when ``host`` equals a root or is a subdomain of one."""
    host = str(host or "").lower().rstrip(".")
    return any(host == root or host.endswith("." + root) for root in roots)


def _hostname(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


# --- URL validation -------------------------------------------------------------------

def _validate_first_party_url(platform: "Platform", url: str) -> None:
    """HTTPS, no credentials, default port, host under the platform root."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Malformed capture URL") from exc
    if parsed.scheme.lower() != "https" or not host or parsed.username or parsed.password:
        raise ValueError("Capture URL must be HTTPS without embedded credentials")
    if not host_under(host, platform.roots):
        raise ValueError(f"Capture URL must use an allowlisted {platform.name} host")
    if port not in (None, 443):
        raise ValueError("Capture URL may not use a non-standard port")


def _validate_youtube_url(platform: "Platform", url: str) -> None:
    parse_youtube_url(url)


# --- verification helpers -------------------------------------------------------------

def _inside(path: Path, outdir) -> bool:
    return path.is_relative_to(Path(outdir).resolve()) and path.is_file()


def _check_post_identity(platform: "Platform", result: dict, requested_url: str) -> str:
    """Bind a TikTok or Douyin result to one post ID across the page URL and metadata source."""
    post_id = str(result.get("post_id") or "")
    final_url = str(result.get("final_url") or "")
    platform.validate_url(final_url)
    final_id = platform.post_id(final_url)
    requested_id = platform.post_id(requested_url) if requested_url else None
    if not post_id or not final_id or final_id != post_id or (requested_id and requested_id != post_id):
        raise ValueError("capture page and metadata post IDs do not match")
    return post_id


# --- YouTube --------------------------------------------------------------------------

def _verify_youtube(platform: "Platform", result: dict, outdir, requested_url: str | None) -> None:
    requested_url = requested_url or result.get("submitted_url", "")
    requested = parse_youtube_url(requested_url)
    canonical = parse_youtube_url(result.get("canonical_url", ""))
    video_id = str(result.get("video_id") or "")
    if (result.get("platform") != "youtube" or result.get("submitted_url") != requested_url
            or requested["video_id"] != video_id or canonical["video_id"] != video_id
            or canonical["canonical_url"] != result.get("canonical_url")):
        raise ValueError("capture and requested YouTube video IDs do not match")
    if (result.get("availability") != "public" or result.get("media_source_verified") is not True
            or result.get("post_metadata_verified") is not True
            or result.get("source_verification") != "matched-youtube-video-id-duration-full-audio-video-decode"):
        raise ValueError("capture did not verify public YouTube metadata and media")
    integrity = result.get("integrity") or {}
    if (integrity.get("requested_video_id") != video_id
            or integrity.get("extracted_video_id") != video_id
            or integrity.get("video_id_matches") is not True
            or integrity.get("full_audio_video_decode") is not True
            or integrity.get("has_audio") is not True
            or integrity.get("has_video") is not True
            or integrity.get("duration_matches_metadata") is not True):
        raise ValueError("YouTube capture did not verify identity, audio, video, and full decode")
    try:
        metadata_duration = float(result["duration_s"])
        media_duration = float(result["media_duration_s"])
        height = int(result["height"])
        size = int(result["bytes"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("YouTube capture returned invalid media evidence") from exc
    if (not all(math.isfinite(value) and value > 0 for value in (metadata_duration, media_duration))
            or abs(metadata_duration - media_duration) > max(1.0, metadata_duration * 0.01)):
        raise ValueError("YouTube media duration does not match its metadata")
    if not 1 <= height <= 1080 or not 0 < size <= YOUTUBE_MEDIA_LIMIT:
        raise ValueError("YouTube media exceeds the height or size limit")
    path = Path(str(result.get("file", ""))).resolve()
    if not _inside(path, outdir) or path.stem != video_id or path.stat().st_size != size:
        raise ValueError("YouTube media is missing or does not match its report")


# --- Douyin ---------------------------------------------------------------------------

def _verify_douyin(platform: "Platform", result: dict, outdir, requested_url: str | None) -> None:
    if result.get("media_source_verified") is not True or result.get("post_metadata_verified") is not True:
        raise ValueError("capture did not verify matched post metadata")
    post_id = _check_post_identity(platform, result, "")
    source = result.get("post_metadata_source") or {}
    if (source.get("scheme") != "https" or source.get("port") != 443
            or source.get("path") != "/aweme/v1/web/aweme/detail"
            or not host_under(source.get("host"), platform.metadata_roots)):
        raise ValueError("capture metadata did not come from Douyin's HTTPS detail endpoint")
    files = [result["file"]] if result.get("file") else result.get("files", [])
    if not files:
        raise ValueError("capture returned no media")
    for filename in files:
        if not _inside(Path(filename).resolve(), outdir):
            raise ValueError("captured media is missing or outside its job directory")
    if result.get("kind") == "video":
        integrity = result.get("integrity") or {}
        if (result.get("source_verification") != "matched-aweme-detail-media-full-decode"
                or result.get("media_source_field") not in {"play_addr_h264", "play_addr", "download_addr"}
                or result.get("media_source_scheme") != "https" or result.get("media_download_scheme") != "https"
                or not result.get("media_source_host") or not result.get("media_download_host")
                or integrity.get("full_decode") is not True
                or integrity.get("duration_matches_post_metadata") is not True):
            raise ValueError("capture did not verify full video integrity and HTTPS media provenance")
        expected = float(result["duration_ms"]) / 1000
        actual = float(result["media_duration_s"])
        if not all(math.isfinite(v) and v > 0 for v in (expected, actual)):
            raise ValueError("capture returned an invalid video duration")
        if abs(expected - actual) > max(1.0, expected * 0.01):
            raise ValueError("video duration does not match post metadata")
        if Path(result["file"]).stem != post_id or Path(result["file"]).stat().st_size != result["bytes"]:
            raise ValueError("captured video identity or size does not match its report")
    elif result.get("kind") == "note":
        if (result.get("source_verification") != "matched-post-image-metadata"
                or result.get("expected_count_known") is not True
                or result.get("expected_count") != len(files)
                or result.get("missing_slides")):
            raise ValueError("capture did not verify all post images")
    else:
        raise ValueError("capture returned an unsupported media kind")


# --- TikTok ---------------------------------------------------------------------------

def _verify_tiktok(platform: "Platform", result: dict, outdir, requested_url: str | None) -> None:
    """Bind a TikTok video or photo carousel to the requested post and first-party media."""
    requested_url = requested_url or result.get("submitted_url", "")
    kind = result.get("kind", "video")
    if kind not in {"video", "note"}:
        raise ValueError("TikTok capture supports single videos and photo carousels only")
    source_label = TIKTOK_VIDEO_SOURCE if kind == "video" else TIKTOK_CAROUSEL_SOURCE
    if (result.get("platform") != "tiktok" or result.get("submitted_url") != requested_url
            or result.get("media_source_verified") is not True
            or result.get("post_metadata_verified") is not True
            or result.get("source_verification") != source_label):
        raise ValueError("capture did not verify TikTok post metadata and media")
    if kind == "video" and result.get("media_source_field") not in {"playAddr", "downloadAddr", "urls"}:
        raise ValueError("capture did not verify TikTok post metadata and media field")
    post_id = _check_post_identity(platform, result, requested_url)
    source = result.get("post_metadata_source") or {}
    source_id = re.search(r"/(?:video|photo|embed)(?:/v2)?/(\d+)(?:/|$)", str(source.get("path") or ""))
    if (source.get("scheme") != "https" or source.get("port") not in (None, 443)
            or not host_under(source.get("host"), platform.metadata_roots)
            or not source_id or source_id.group(1) != post_id):
        raise ValueError("capture metadata did not come from the requested TikTok post")
    if kind == "note":
        _verify_tiktok_carousel(platform, result, outdir, post_id)
        return
    if (result.get("media_source_scheme") != "https" or result.get("media_download_scheme") != "https"
            or not host_under(result.get("media_source_host"), platform.media_roots)
            or not host_under(result.get("media_download_host"), platform.media_roots)):
        raise ValueError("capture did not prove an HTTPS first-party TikTok media source")
    path = Path(str(result.get("file") or "")).resolve()
    try:
        size = int(result["bytes"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("TikTok capture returned an invalid media size") from exc
    if (not _inside(path, outdir) or path.stem != post_id
            or size <= TIKTOK_MIN_VIDEO_BYTES or path.stat().st_size != size):
        raise ValueError("TikTok media is missing or does not match its report")


def _verify_tiktok_carousel(platform: "Platform", result: dict, outdir, post_id: str) -> None:
    """Every slide must be present, in order, inside the job directory, from first-party image hosts."""
    files, slides = result.get("files"), result.get("slides")
    expected = result.get("expected_count")
    if (not isinstance(files, list) or not isinstance(slides, list) or not isinstance(expected, int)
            or isinstance(expected, bool) or expected < 1
            or result.get("missing_slides") or result.get("downloaded_count") != expected
            or len(files) != expected or len(slides) != expected or len(set(files)) != expected):
        raise ValueError("TikTok carousel did not capture every slide")
    for number, (filename, slide) in enumerate(zip(files, slides), 1):
        path = Path(str(filename)).resolve()
        if (not isinstance(slide, dict) or slide.get("slide") != number or slide.get("downloaded") is not True
                or slide.get("file") != filename):
            raise ValueError("TikTok carousel slides are incomplete or out of order")
        if (not _inside(path, outdir) or path.stem != f"{post_id}_{number - 1}"
                or path.stat().st_size < TIKTOK_MIN_SLIDE_BYTES):
            raise ValueError("TikTok carousel slide is missing or does not belong to this post")
        if (slide.get("source_scheme") != "https" or slide.get("download_scheme") != "https"
                or not host_under(slide.get("source_host"), platform.image_roots)
                or not host_under(slide.get("download_host"), platform.image_roots)):
            raise ValueError("TikTok carousel slide did not come from an HTTPS first-party image host")


# --- registry -------------------------------------------------------------------------

@dataclass(frozen=True)
class Platform:
    name: str
    worker: str                       # collector script the service runs
    roots: tuple[str, ...]            # host roots: the host or any subdomain is accepted
    validate_url: Callable[[str], None]
    verifier: Callable[..., None]
    post_id_re: re.Pattern | None = None
    exact_hosts: frozenset[str] = frozenset()   # hosts accepted without subdomain matching
    media_roots: tuple[str, ...] = ()           # first-party video hosts; empty means not allowlisted
    image_roots: tuple[str, ...] = ()           # first-party image hosts for carousels
    metadata_roots: tuple[str, ...] = ()        # hosts that may serve post metadata

    def matches_host(self, host) -> bool:
        host = str(host or "").lower().rstrip(".")
        return host in self.exact_hosts or host_under(host, self.roots)

    def post_id(self, url: str) -> str | None:
        """The platform's own post or video ID in ``url``, or None for a short link."""
        if self.name == "youtube":
            return parse_youtube_url(url)["video_id"]
        match = self.post_id_re.search(urlsplit(url).path) if self.post_id_re else None
        return match.group(1) if match else None

    def identity(self, url: str) -> str:
        """Stable identity used to reuse jobs: the post ID, else a normalized short-link alias."""
        post_id = self.post_id(url)
        if post_id:
            return post_id
        # A short link has no post ID until the collector follows its validated
        # redirect. Keep its normalized submitted-link alias until then.
        parsed = urlsplit(url)
        query = f"?{parsed.query}" if parsed.query else ""
        return "alias:" + (parsed.hostname or "").lower().rstrip(".") + parsed.path + query

    def is_media_host(self, host) -> bool:
        return host_under(host, self.media_roots)

    def is_image_host(self, host) -> bool:
        return host_under(host, self.image_roots)

    def verify(self, result: dict, outdir, requested_url: str | None = None) -> None:
        self.verifier(self, result, outdir, requested_url)


_POST_ID_DOUYIN = re.compile(r"/(?:video|note|photo)/(\d+)(?:/|$)")
_POST_ID_TIKTOK = re.compile(r"/(?:video|photo)/(\d+)(?:/|$)")

PLATFORMS: dict[str, Platform] = {
    "youtube": Platform(
        "youtube", "capture_youtube.py", roots=(), exact_hosts=frozenset(YOUTUBE_HOSTS),
        validate_url=lambda url: _validate_youtube_url(PLATFORMS["youtube"], url),
        verifier=_verify_youtube,
    ),
    "tiktok": Platform(
        "tiktok", "capture-post.py", roots=("tiktok.com",),
        validate_url=lambda url: _validate_first_party_url(PLATFORMS["tiktok"], url),
        verifier=_verify_tiktok, post_id_re=_POST_ID_TIKTOK,
        media_roots=("tiktok.com", "tiktokcdn.com", "tiktokv.com"),
        image_roots=("tiktok.com", "tiktokcdn.com", "tiktokcdn-us.com", "tiktokv.com"),
        metadata_roots=("tiktok.com",),
    ),
    "douyin": Platform(
        "douyin", "capture-douyin.py", roots=("douyin.com",),
        validate_url=lambda url: _validate_first_party_url(PLATFORMS["douyin"], url),
        verifier=_verify_douyin, post_id_re=_POST_ID_DOUYIN,
        metadata_roots=("douyin.com", "iesdouyin.com"),
    ),
}


def get(name: str) -> Platform:
    try:
        return PLATFORMS[name]
    except KeyError:
        raise ValueError(f"unsupported capture platform: {name}") from None


def detect(url: str, default: str | None = None) -> str:
    """Name the platform whose host serves ``url``; ValueError for any other host.

    With ``default`` set, an unknown or malformed host returns the default instead.
    """
    host = _hostname(url)
    for platform in PLATFORMS.values():
        if platform.matches_host(host):
            return platform.name
    if default is not None:
        return default
    raise ValueError("URL host is not an allowlisted YouTube, TikTok, or Douyin domain")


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
        platform = get(platform)
    else:
        platform = PLATFORMS.get(result.get("platform")) or PLATFORMS["douyin"]
    try:
        platform.verify(result, outdir, requested_url)
    except CaptureError:
        raise
    except KeyError as exc:
        raise VerificationFailed(f"capture result is missing {exc}") from exc
    except (ValueError, TypeError, OSError) as exc:
        raise VerificationFailed(str(exc)) from exc
