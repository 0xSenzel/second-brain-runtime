"""Douyin: videos and image posts, captured by a headed browser with a persistent profile."""
from __future__ import annotations

import math
import re
from pathlib import Path

from capture_base import Platform, build_record, check_post_identity, host_under, inside, validate_first_party_url

VIDEO_SOURCE = "matched-aweme-detail-media-full-decode"
IMAGE_SOURCE = "matched-post-image-metadata"


def verify(platform: Platform, result: dict, outdir, requested_url: str | None) -> None:
    if result.get("media_source_verified") is not True or result.get("post_metadata_verified") is not True:
        raise ValueError("capture did not verify matched post metadata")
    post_id = check_post_identity(platform, result, requested_url or "")
    source = result.get("post_metadata_source") or {}
    if (source.get("scheme") != "https" or source.get("port") != 443
            or source.get("path") != "/aweme/v1/web/aweme/detail"
            or not host_under(source.get("host"), platform.metadata_roots)):
        raise ValueError("capture metadata did not come from Douyin's HTTPS detail endpoint")
    files = [result["file"]] if result.get("file") else result.get("files", [])
    if not files:
        raise ValueError("capture returned no media")
    if len(files) > platform.max_assets:
        raise ValueError("capture returned more images than the post limit")
    for filename in files:
        if not inside(Path(filename).resolve(), outdir):
            raise ValueError("captured media is missing or outside its job directory")
    if result.get("kind") == "video":
        integrity = result.get("integrity") or {}
        if (result.get("source_verification") != VIDEO_SOURCE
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
        if (result.get("source_verification") != IMAGE_SOURCE
                or result.get("expected_count_known") is not True
                or result.get("expected_count") != len(files)
                or result.get("missing_slides")):
            raise ValueError("capture did not verify all post images")
    else:
        raise ValueError("capture returned an unsupported media kind")


def normalize(platform: Platform, job: dict, result: dict, hashes: dict) -> dict:
    carousel = result.get("kind") == "note"
    integrity = result.get("integrity") or {}
    duration_ms = result.get("duration_ms")
    if carousel:
        files = list(result.get("files") or [])
        media = []
    else:
        files = [result["file"]]
        media = [{"index": 0, "field": result.get("media_source_field"),
                  "source_host": result.get("media_source_host"), "download_host": result.get("media_download_host")}]
    return build_record(
        platform, job, result, kind="carousel" if carousel else "video",
        canonical_id=str(result.get("post_id") or ""), canonical_url=result.get("final_url"),
        files=files, media_type="image" if carousel else "video",
        metadata={"creator": result.get("creator"), "creator_id": result.get("creator_id"),
                  "description": result.get("description"), "stats": result.get("stats"),
                  "duration_s": float(duration_ms) / 1000 if duration_ms else None},
        provenance={"verification": result.get("source_verification"),
                    "metadata_source": result.get("post_metadata_source"), "media": media},
        integrity={"full_decode": integrity.get("full_decode") is True,
                   "media_duration_s": result.get("media_duration_s")},
        hashes=hashes,
    )


def _validate(url: str) -> None:
    validate_first_party_url(PLATFORM, url)


PLATFORM = Platform(
    "douyin", "capture-douyin.py", roots=("douyin.com",),
    validate_url=_validate, verifier=verify, normalize=normalize,
    post_id_re=re.compile(r"/(?:video|note|photo)/(\d+)(?:/|$)"),
    metadata_roots=("douyin.com", "iesdouyin.com"), kinds=("video", "carousel"),
)
