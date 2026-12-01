#!/usr/bin/env python3
"""Capture and verify one public YouTube video through the private service."""
from __future__ import annotations

import argparse
import importlib.metadata
import json
import math
import os
import re
import resource
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from youtube_egress import YouTubeEgressProxy
from youtube_urls import MAX_MEDIA_BYTES, YouTubeUrlError, parse_youtube_url

MAX_DOWNLOAD_BLOCK = 64 * 1024
MAX_TEMPORARY_BYTES = MAX_MEDIA_BYTES
MIN_DISK_RESERVE_BYTES = 256 * 1024 * 1024
EXPECTED_YT_DLP = "2026.08.19"
EXPECTED_YT_DLP_EJS = "0.8.0"
EXPECTED_DENO = "2.9.8"
TRANSIENT_RETRIES = 1


class SizeLimitExceeded(RuntimeError):
    pass


class CaptureRejected(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def directory_bytes(directory: Path) -> int:
    total = 0
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise ValueError("capture directory contains an unexpected symbolic link")
        if path.is_file():
            total += path.stat().st_size
    return total


def directory_usage(directory: Path) -> tuple[int, int]:
    """Return (temporary bytes, final-media bytes) without combining their caps."""
    temporary = final_media = 0
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise ValueError("capture directory contains an unexpected symbolic link")
        if not path.is_file():
            continue
        name = path.name.lower()
        split_stream = bool(re.search(r"\.f\d+\.", name))
        partial = name.endswith((".part", ".ytdl", ".temp")) or ".part." in name
        if path.suffix.lower() in {".mp4", ".m4v", ".mov", ".mkv", ".webm"} and not split_stream and not partial:
            final_media += path.stat().st_size
        else:
            temporary += path.stat().st_size
    return temporary, final_media


class SizeBudget:
    """Bound all download parts and the merger output inside one job directory."""

    def __init__(self, directory: Path, maximum: int = MAX_MEDIA_BYTES,
                 block_size: int = MAX_DOWNLOAD_BLOCK, temporary_max: int = MAX_TEMPORARY_BYTES):
        self.directory = directory
        self.maximum = maximum
        self.block_size = block_size
        self.temporary_max = temporary_max
        self.merge_limit = None

    def check_download_progress(self, status: dict[str, Any]) -> None:
        stage = status.get("status")
        if stage not in {"downloading", "finished"}:
            return
        temporary, final_media = directory_usage(self.directory)
        free = shutil.disk_usage(self.directory).free
        if temporary > self.temporary_max - self.block_size:
            raise SizeLimitExceeded("YouTube split-stream inputs exceeded the 2 GiB temporary budget.")
        if final_media > self.maximum:
            raise SizeLimitExceeded("YouTube final media exceeded the 2 GiB limit.")
        if free <= MIN_DISK_RESERVE_BYTES + self.block_size:
            raise SizeLimitExceeded("YouTube capture stopped to preserve the configured free-space reserve.")

    def postprocess(self, ydl, status: dict[str, Any]) -> None:
        if str(status.get("postprocessor", "")).lower() != "merger":
            return
        if status.get("status") == "started":
            temporary, final_media = directory_usage(self.directory)
            free = shutil.disk_usage(self.directory).free
            available = min(self.maximum - final_media, free - MIN_DISK_RESERVE_BYTES)
            if temporary > self.temporary_max:
                raise SizeLimitExceeded("YouTube split-stream inputs exceeded the 2 GiB temporary budget.")
            if available <= 0:
                raise SizeLimitExceeded("The capture volume has no bounded space for a verified merge.")
            soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
            self.merge_limit = soft
            bounded_soft = min(available, soft if soft != resource.RLIM_INFINITY else available)
            resource.setrlimit(resource.RLIMIT_FSIZE, (bounded_soft, hard))
            args = ydl.params.setdefault("postprocessor_args", {})
            args["merger+ffmpeg_i"] = ["-protocol_whitelist", "file,pipe"]
            args["merger+ffmpeg_o"] = ["-fs", str(available)]
        elif status.get("status") == "finished" and self.merge_limit is not None:
            self.restore_merge_limit()

    def restore_merge_limit(self) -> None:
        if self.merge_limit is None:
            return
        _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        resource.setrlimit(resource.RLIMIT_FSIZE, (self.merge_limit, hard))
        self.merge_limit = None


def clear_proxy_environment() -> None:
    """Keep user and system proxy variables out of the YouTube worker."""
    blocked = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
    for key in list(os.environ):
        if key.lower() in blocked:
            os.environ.pop(key, None)


def runtime_versions() -> dict[str, str]:
    yt_dlp_version = importlib.metadata.version("yt-dlp")
    ejs_version = importlib.metadata.version("yt-dlp-ejs")
    deno = shutil.which("deno")
    if not deno:
        raise CaptureRejected("runtime_unavailable", "The pinned JavaScript runtime is unavailable.")
    output = subprocess.run([deno, "--version"], check=True, capture_output=True,
                            text=True, timeout=5, stdin=subprocess.DEVNULL).stdout
    match = re.search(r"(?m)^deno\s+(\S+)", output)
    deno_version = match.group(1) if match else "unknown"
    def version_parts(value: str) -> tuple[int, ...]:
        match = re.fullmatch(r"(\d+(?:\.\d+)+)", value)
        if not match:
            return ()
        return tuple(int(part) for part in match.group(1).split("."))

    if (version_parts(yt_dlp_version) != version_parts(EXPECTED_YT_DLP)
            or version_parts(ejs_version) != version_parts(EXPECTED_YT_DLP_EJS)
            or deno_version != EXPECTED_DENO):
        raise CaptureRejected("runtime_mismatch", "The capture runtime does not match its pinned versions.")
    return {"yt_dlp": yt_dlp_version, "yt_dlp_ejs": ejs_version, "deno": deno_version}


def metadata_duration(info: dict[str, Any]) -> float:
    try:
        duration = float(info.get("duration") or 0)
    except (TypeError, ValueError) as exc:
        raise CaptureRejected("unsupported_format", "YouTube did not provide a valid video duration.") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise CaptureRejected("unsupported_format", "YouTube did not provide a valid video duration.")
    return duration


def validate_metadata(info: dict[str, Any] | None, expected_id: str) -> float:
    if not isinstance(info, dict):
        raise CaptureRejected("unavailable", "YouTube did not return video metadata.")
    if info.get("_type") in {"playlist", "multi_video"} or info.get("entries") is not None:
        raise CaptureRejected("playlist_not_supported", "Submit a URL that identifies one video; playlists are not supported.")
    if str(info.get("id") or "") != expected_id:
        raise CaptureRejected("video_id_mismatch", "YouTube returned a different video ID.")
    if info.get("availability") != "public" or info.get("is_private") is True or info.get("is_unlisted") is True:
        raise CaptureRejected("access_required", "This video is not publicly available without an account.")
    try:
        age_limit = int(info.get("age_limit") or 0)
    except (TypeError, ValueError):
        age_limit = 1
    if age_limit > 0:
        raise CaptureRejected("access_required", "This video requires an age-verified account.")
    live_status = str(info.get("live_status") or "").lower()
    if info.get("is_live") is True or live_status in {"is_live", "is_upcoming", "upcoming"}:
        raise CaptureRejected("live_stream_active", "Active and upcoming livestreams are not supported.")
    if live_status and live_status not in {"not_live", "was_live", "post_live", "post_live_dvr"}:
        raise CaptureRejected("unsupported_source", "YouTube did not identify this as a completed video.")
    return metadata_duration(info)


def classify_error(exc: Exception, proxy: YouTubeEgressProxy | None = None) -> tuple[str, str]:
    if isinstance(exc, (YouTubeUrlError, CaptureRejected)):
        return exc.code, str(exc)
    if isinstance(exc, SizeLimitExceeded):
        return "size_limit_exceeded", "YouTube media exceeded the 2 GiB limit."
    if proxy and proxy.last_block:
        return "network_policy_blocked", "The requested network destination was blocked by capture policy."
    message = str(exc).lower()
    name = type(exc).__name__.lower()
    if "429" in message or "too many requests" in message or "rate limit" in message:
        return "rate_limited", "YouTube limited this request. Wait before trying again."
    if any(term in message for term in (
        "not a bot", "unusual traffic", "automated requests", "confirm you're not",
        "confirm you’re not", "bot challenge", "challenge required",
    )):
        return "request_blocked", "YouTube blocked this automated request. Wait before trying again."
    if any(term in message for term in ("sign in", "private video", "members-only", "age-restricted", "login required")):
        return "access_required", "This video requires account access and cannot be captured anonymously."
    if "http error 403" in message or "http 403" in message:
        return "request_blocked", "YouTube blocked this automated request. Wait before trying again."
    if any(term in message for term in ("not available", "video unavailable", "removed by the uploader")):
        return "unavailable", "This YouTube video is unavailable."
    if "live" in message and any(term in message for term in ("stream", "upcoming", "broadcast")):
        return "live_stream_active", "Active livestreams are not supported."
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) or "timed out" in message:
        return "timeout", "The YouTube capture request timed out."
    if "format" in message or "ffmpeg" in message or "codec" in message:
        return "unsupported_format", "YouTube did not provide a supported audio and video format."
    if isinstance(exc, OSError) or "transport" in name or "network" in name:
        return "network_error", "The capture service could not reach YouTube."
    return "capture_failed", "The YouTube capture failed. The private progress record includes its failure stage and error code."


def clean_text(value: Any, maximum: int) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    text = "".join(char for char in text if char.isprintable())
    return text[:maximum] or None


def final_media_path(info: dict[str, Any], output: Path, video_id: str) -> Path:
    candidates = []
    names = [info.get("filepath"), info.get("_filename")]
    for name in names:
        if name:
            path = Path(str(name)).resolve()
            if path.is_relative_to(output.resolve()) and path.is_file() and path not in candidates:
                candidates.append(path)
    if not candidates:
        candidates = [path for path in output.iterdir() if path.is_file()
                     and path.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}
                     and not path.name.endswith((".part", ".temp"))]
    matching = [path for path in candidates if path.stem == video_id]
    if len(matching) != 1:
        raise CaptureRejected("download_incomplete", "YouTube did not produce one complete video file.")
    path = matching[0]
    if not path.resolve().is_relative_to(output.resolve()):
        raise CaptureRejected("download_incomplete", "The downloaded file is outside its job directory.")
    return path


def result_failure(url: str, parsed: dict[str, str] | None, error: Exception,
                   proxy: YouTubeEgressProxy | None = None,
                   failed_stage: str | None = None) -> dict[str, Any]:
    code, message = classify_error(error, proxy)
    return {
        "ok": False, "status": "failed", "platform": "youtube", "kind": "video",
        "submitted_url": url,
        "canonical_url": parsed.get("canonical_url") if parsed else None,
        "video_id": parsed.get("video_id") if parsed else None,
        "media_source_verified": False, "post_metadata_verified": False,
        "error_code": code, "error": message, "failed_stage": failed_stage,
    }


def downloader_options(output: Path, proxy_url: str, ffmpeg: str, deno: str) -> dict[str, Any]:
    """Build the fixed yt-dlp options used by the isolated worker."""
    return {
        "allowed_extractors": [r"(?i)^youtube$"],
        "ignoreconfig": True,
        "plugin_dirs": [],
        "remote_components": set(),
        "js_runtimes": {"deno": {"path": deno}},
        "proxy": proxy_url,
        "format": "bestvideo[height<=1080][protocol=https]+bestaudio[protocol=https]/best[height<=1080][protocol=https]",
        "noplaylist": True,
        "extract_flat": False,
        "allow_playlist_files": False,
        "outtmpl": str(output / "%(id)s.%(ext)s"),
        "paths": {"home": str(output), "temp": str(output)},
        "merge_output_format": "mp4/mkv",
        "ffmpeg_location": ffmpeg,
        "postprocessor_args": {
            "merger+ffmpeg_i": ["-protocol_whitelist", "file,pipe"],
            "merger+ffmpeg_o": ["-protocol_whitelist", "file,pipe", "-fs", str(MAX_MEDIA_BYTES)],
        },
        "buffersize": MAX_DOWNLOAD_BLOCK,
        "noresizebuffer": True,
        "max_filesize": MAX_MEDIA_BYTES,
        "continuedl": False,
        "nopart": False,
        "concurrent_fragment_downloads": 1,
        "retries": TRANSIENT_RETRIES,
        "extractor_retries": TRANSIENT_RETRIES,
        "fragment_retries": 0,
        "file_access_retries": 0,
        "socket_timeout": 20,
        "cachedir": False,
        "quiet": True,
        "no_warnings": True,
        "verbose": False,
        "logger": type("QuietLogger", (), {
            "debug": lambda self, message: None,
            "info": lambda self, message: None,
            "warning": lambda self, message: None,
            "error": lambda self, message: None,
        })(),
        "external_downloader": None,
        "hls_prefer_native": True,
        "fixup": "never",
        "writeinfojson": False,
        "writedescription": False,
        "writethumbnail": False,
        "writesubtitles": False,
        "writeautomaticsub": False,
        "usenetrc": False,
    }


def capture(url: str, output: Path, _progress_path: Path) -> dict[str, Any]:
    parsed = None
    proxy = None
    stage = "url_validation"
    output = Path(output).resolve()
    try:
        parsed = parse_youtube_url(url)
        output.mkdir(parents=True, exist_ok=True)
        if any(output.iterdir()):
            raise CaptureRejected("job_directory_not_empty", "The YouTube job directory is not empty.")
        stage = "runtime_check"
        runtime = runtime_versions()
        clear_proxy_environment()

        import yt_dlp

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise CaptureRejected("runtime_unavailable", "The capture runtime does not include FFmpeg.")
        deno = shutil.which("deno")
        if not deno:
            raise CaptureRejected("runtime_unavailable", "The pinned JavaScript runtime is unavailable.")

        budget = SizeBudget(output)

        def report(event: dict[str, Any]) -> None:
            print(json.dumps(event, separators=(",", ":")), file=sys.stderr, flush=True)

        def progress_hook(status: dict[str, Any]) -> None:
            budget.check_download_progress(status)
            phase = "download" if status.get("status") == "downloading" else "download_complete"
            event = {"stage": phase, "downloaded_bytes": int(status.get("downloaded_bytes") or 0)}
            total = status.get("total_bytes") or status.get("total_bytes_estimate")
            if total:
                event["percent"] = round(100 * event["downloaded_bytes"] / total, 1)
            report(event)

        def postprocess_hook(ydl, event: dict[str, Any]) -> None:
            budget.postprocess(ydl, event)
            if str(event.get("postprocessor", "")).lower() == "merger":
                report({"stage": "merge", "status": event.get("status")})

        report({"stage": "metadata"})
        stage = "egress_gate"
        with YouTubeEgressProxy() as proxy:
            stage = "metadata"
            params = downloader_options(output, proxy.url, ffmpeg, deno)
            params["postprocessor_hooks"] = [lambda event: postprocess_hook(ydl, event)]
            params["progress_hooks"] = [progress_hook]
            with yt_dlp.YoutubeDL(params) as ydl:
                info = ydl.extract_info(parsed["canonical_url"], download=False)
                duration = validate_metadata(info, parsed["video_id"])
                report({"stage": "metadata_verified", "video_id": parsed["video_id"],
                        "duration_s": duration})
                if not info.get("formats"):
                    raise CaptureRejected("unsupported_format", "YouTube did not provide a supported audio and video format.")
                stage = "download"
                try:
                    result_info = ydl.process_ie_result(info, download=True)
                finally:
                    budget.restore_merge_limit()
                if not isinstance(result_info, dict) or str(result_info.get("id") or "") != parsed["video_id"]:
                    raise CaptureRejected("video_id_mismatch", "YouTube returned a different video ID during capture.")

        stage = "media_inspection"
        media = final_media_path(result_info, output, parsed["video_id"])
        size = media.stat().st_size
        temporary, final_media = directory_usage(output)
        if size <= 0 or size > MAX_MEDIA_BYTES or final_media > MAX_MEDIA_BYTES:
            raise SizeLimitExceeded("YouTube final media exceeded the 2 GiB limit.")
        if temporary > MAX_TEMPORARY_BYTES:
            raise SizeLimitExceeded("YouTube temporary split-stream files exceeded the 2 GiB budget.")
        from extract_video_info import probe_media, validate_media_info, verify_full_decode

        try:
            media_info = validate_media_info(probe_media(media))
        except Exception as exc:
            raise CaptureRejected("decode_failed", "The captured YouTube file failed media inspection.") from exc
        if not media_info["has_audio"]:
            raise CaptureRejected("missing_audio", "The captured YouTube video has no audio stream.")
        try:
            height = int(media_info.get("height") or 0)
        except (TypeError, ValueError) as exc:
            raise CaptureRejected("unsupported_format", "The captured video has no valid height.") from exc
        if not 1 <= height <= 1080:
            raise CaptureRejected("unsupported_format", "The captured video exceeds the 1080p limit.")
        tolerance = max(1.0, duration * 0.01)
        if abs(media_info["duration_seconds"] - duration) > tolerance:
            raise CaptureRejected("duration_mismatch", "The captured media duration does not match YouTube metadata.")
        stage = "full_decode"
        report({"stage": "full_decode", "status": "started"})
        try:
            verify_full_decode(media, media_info)
        except Exception as exc:
            raise CaptureRejected("decode_failed", "The captured YouTube audio or video did not decode fully.") from exc
        report({"stage": "full_decode", "status": "complete"})

        # Remove only downloader side files after the final media passes all checks.
        for path in output.iterdir():
            if path != media and path.is_file():
                path.unlink()

        return {
            "ok": True, "status": "complete", "platform": "youtube", "kind": "video",
            "submitted_url": url, "canonical_url": parsed["canonical_url"],
            "final_url": parsed["canonical_url"], "video_id": parsed["video_id"],
            "availability": "public",
            "title": clean_text(result_info.get("title") or info.get("title"), 500),
            "creator": clean_text(result_info.get("channel") or result_info.get("uploader")
                                   or info.get("channel") or info.get("uploader"), 200),
            "duration_s": duration, "media_duration_s": media_info["duration_seconds"],
            "file": str(media), "bytes": size, "height": height,
            "media_source_verified": True, "post_metadata_verified": True,
            "source_verification": "matched-youtube-video-id-duration-full-audio-video-decode",
            "integrity": {
                "requested_video_id": parsed["video_id"],
                "extracted_video_id": str(result_info.get("id")),
                "video_id_matches": True,
                "metadata_duration_s": duration,
                "media_duration_s": media_info["duration_seconds"],
                "duration_matches_metadata": True,
                "full_audio_video_decode": True,
                "has_audio": media_info["has_audio"],
                "has_video": media_info["has_video"],
                "height": height,
                "bytes": size,
                "runtime": runtime,
            },
        }
    except Exception as exc:
        code, _ = classify_error(exc, proxy)
        print(json.dumps({
            "stage": "worker_error", "capture_stage": stage,
            "error_type": type(exc).__name__, "error_code": code,
        }, separators=(",", ":")), file=sys.stderr, flush=True)
        return result_failure(url, parsed, exc, proxy, failed_stage=stage)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("outdir", nargs="?", default="/opt/data/cache/videos")
    args = parser.parse_args(argv)
    result = capture(args.url, Path(args.outdir), Path("/dev/stderr"))
    print(json.dumps(result, ensure_ascii=False))
    # The service stores structured failures returned by the worker.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
