"""TikTok: single videos and photo carousels, captured by a headless browser (capture-post.py)."""
from __future__ import annotations

import re
from pathlib import Path

from capture_base import Platform, build_record, check_post_identity, host_under, inside, validate_first_party_url

MIN_VIDEO_BYTES = 100_000
MIN_SLIDE_BYTES = 10_000
VIDEO_SOURCE = "matched-tiktok-post-id-post-metadata-media-field"
CAROUSEL_SOURCE = "matched-tiktok-post-id-post-metadata-slide-images"


def verify(platform: Platform, result: dict, outdir, requested_url: str | None) -> None:
    """Bind a TikTok video or photo carousel to the requested post and first-party media."""
    requested_url = requested_url or result.get("submitted_url", "")
    kind = result.get("kind", "video")
    if kind not in {"video", "note"}:
        raise ValueError("TikTok capture supports single videos and photo carousels only")
    source_label = VIDEO_SOURCE if kind == "video" else CAROUSEL_SOURCE
    if (result.get("platform") != "tiktok" or result.get("submitted_url") != requested_url
            or result.get("media_source_verified") is not True
            or result.get("post_metadata_verified") is not True
            or result.get("source_verification") != source_label):
        raise ValueError("capture did not verify TikTok post metadata and media")
    if kind == "video" and result.get("media_source_field") not in {"playAddr", "downloadAddr", "urls"}:
        raise ValueError("capture did not verify TikTok post metadata and media field")
    post_id = check_post_identity(platform, result, requested_url)
    source = result.get("post_metadata_source") or {}
    source_id = re.search(r"/(?:video|photo|embed)(?:/v2)?/(\d+)(?:/|$)", str(source.get("path") or ""))
    if (source.get("scheme") != "https" or source.get("port") not in (None, 443)
            or not host_under(source.get("host"), platform.metadata_roots)
            or not source_id or source_id.group(1) != post_id):
        raise ValueError("capture metadata did not come from the requested TikTok post")
    if kind == "note":
        verify_carousel(platform, result, outdir, post_id)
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
    if (not inside(path, outdir) or path.stem != post_id
            or size <= MIN_VIDEO_BYTES or path.stat().st_size != size):
        raise ValueError("TikTok media is missing or does not match its report")


def verify_carousel(platform: Platform, result: dict, outdir, post_id: str) -> None:
    """Every slide must be present, in order, inside the job directory, from first-party image hosts."""
    files, slides = result.get("files"), result.get("slides")
    expected = result.get("expected_count")
    if (not isinstance(files, list) or not isinstance(slides, list) or not isinstance(expected, int)
            or isinstance(expected, bool) or expected < 1 or expected > platform.max_assets
            or result.get("missing_slides") or result.get("downloaded_count") != expected
            or len(files) != expected or len(slides) != expected or len(set(files)) != expected):
        raise ValueError("TikTok carousel did not capture every slide")
    for number, (filename, slide) in enumerate(zip(files, slides), 1):
        path = Path(str(filename)).resolve()
        if (not isinstance(slide, dict) or slide.get("slide") != number or slide.get("downloaded") is not True
                or slide.get("file") != filename):
            raise ValueError("TikTok carousel slides are incomplete or out of order")
        if (not inside(path, outdir) or path.stem != f"{post_id}_{number - 1}"
                or path.stat().st_size < MIN_SLIDE_BYTES):
            raise ValueError("TikTok carousel slide is missing or does not belong to this post")
        if (slide.get("source_scheme") != "https" or slide.get("download_scheme") != "https"
                or not host_under(slide.get("source_host"), platform.image_roots)
                or not host_under(slide.get("download_host"), platform.image_roots)):
            raise ValueError("TikTok carousel slide did not come from an HTTPS first-party image host")


def normalize(platform: Platform, job: dict, result: dict, hashes: dict) -> dict:
    carousel = result.get("kind") == "note"
    if carousel:
        files = list(result.get("files") or [])
        media = [{"index": i, "source_host": s.get("source_host"), "download_host": s.get("download_host")}
                 for i, s in enumerate(result.get("slides") or [])]
    else:
        files = [result["file"]]
        media = [{"index": 0, "field": result.get("media_source_field"),
                  "source_host": result.get("media_source_host"), "download_host": result.get("media_download_host")}]
    return build_record(
        platform, job, result, kind="carousel" if carousel else "video",
        canonical_id=str(result.get("post_id") or ""), canonical_url=result.get("final_url"),
        files=files, media_type="image" if carousel else "video",
        metadata={"creator": result.get("creator"), "description": result.get("description")},
        provenance={"verification": result.get("source_verification"),
                    "metadata_source": result.get("post_metadata_source"), "media": media},
        # The collector checks the MP4 header only; Hermes decodes the full file before analysis.
        integrity={"full_decode": False},
        hashes=hashes,
    )


def _validate(url: str) -> None:
    validate_first_party_url(PLATFORM, url)


PLATFORM = Platform(
    "tiktok", "capture-post.py", roots=("tiktok.com",),
    validate_url=_validate, verifier=verify, normalize=normalize,
    post_id_re=re.compile(r"/(?:video|photo)/(\d+)(?:/|$)"),
    media_roots=("tiktok.com", "tiktokcdn.com", "tiktokv.com"),
    image_roots=("tiktok.com", "tiktokcdn.com", "tiktokcdn-us.com", "tiktokv.com"),
    metadata_roots=("tiktok.com",), kinds=("video", "carousel"),
)
