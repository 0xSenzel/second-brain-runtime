"""YouTube: one public, completed video or Short, downloaded by yt-dlp."""
from __future__ import annotations

import math
from pathlib import Path

from capture_base import Platform, build_record, inside
from youtube_urls import MAX_MEDIA_BYTES, YOUTUBE_HOSTS, parse_youtube_url

SOURCE = "matched-youtube-video-id-duration-full-audio-video-decode"


def verify(platform: Platform, result: dict, outdir, requested_url: str | None) -> None:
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
            or result.get("source_verification") != SOURCE):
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
    if not 1 <= height <= 1080 or not 0 < size <= MAX_MEDIA_BYTES:
        raise ValueError("YouTube media exceeds the height or size limit")
    path = Path(str(result.get("file", ""))).resolve()
    if not inside(path, outdir) or path.stem != video_id or path.stat().st_size != size:
        raise ValueError("YouTube media is missing or does not match its report")


def normalize(platform: Platform, job: dict, result: dict, hashes: dict) -> dict:
    integrity = result.get("integrity") or {}
    return build_record(
        platform, job, result, kind="video", canonical_id=str(result.get("video_id") or ""),
        canonical_url=result.get("canonical_url"), files=[result["file"]], media_type="video",
        metadata={"title": result.get("title"), "creator": result.get("creator"),
                  "duration_s": result.get("duration_s"), "availability": result.get("availability")},
        provenance={"verification": result.get("source_verification"), "metadata_source": None, "media": []},
        integrity={"full_decode": integrity.get("full_audio_video_decode") is True,
                   "media_duration_s": result.get("media_duration_s"), "height": result.get("height")},
        hashes=hashes,
    )


def validate_url(url: str) -> None:
    parse_youtube_url(url)


PLATFORM = Platform(
    "youtube", "capture_youtube.py", roots=(), exact_hosts=frozenset(YOUTUBE_HOSTS),
    validate_url=validate_url,
    verifier=verify, normalize=normalize,
    post_id_from=lambda url: parse_youtube_url(url)["video_id"],
    source_type="youtube_video", max_bytes=MAX_MEDIA_BYTES,
)
