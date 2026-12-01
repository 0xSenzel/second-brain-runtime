"""Validate one supported YouTube video URL and retain its identity."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit


VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}\Z")
YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "www.youtu.be",
}
MAX_MEDIA_BYTES = 2 * 1024 * 1024 * 1024


class YouTubeUrlError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def parse_youtube_url(url: str) -> dict[str, str]:
    """Return the single requested video ID and canonical watch URL."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except (AttributeError, TypeError, ValueError) as exc:
        raise YouTubeUrlError("invalid_url", "Provide one supported HTTPS YouTube video URL.") from exc

    if parsed.scheme.lower() != "https" or not host or parsed.username or parsed.password:
        raise YouTubeUrlError("invalid_url", "YouTube capture requires an HTTPS URL without embedded credentials.")
    if host not in YOUTUBE_HOSTS:
        raise YouTubeUrlError("unsupported_source", "Use a YouTube watch, short, Shorts, embed, or live URL.")
    if port not in (None, 443):
        raise YouTubeUrlError("invalid_url", "YouTube capture does not allow a non-standard port.")

    path = parsed.path.rstrip("/") or "/"
    video_id = None
    if host in {"youtu.be", "www.youtu.be"}:
        match = re.fullmatch(r"/([A-Za-z0-9_-]{11})", path)
        video_id = match.group(1) if match else None
    elif path == "/watch":
        values = parse_qs(parsed.query, keep_blank_values=True).get("v", [])
        video_id = values[0] if len(values) == 1 else None
    else:
        match = re.fullmatch(r"/(shorts|embed|live)/([A-Za-z0-9_-]{11})", path)
        video_id = match.group(2) if match else None

    if not video_id or not VIDEO_ID_RE.fullmatch(video_id):
        if path in {"/playlist", "/feed/playlists"} or "list" in parse_qs(parsed.query) and not parse_qs(parsed.query).get("v"):
            raise YouTubeUrlError("playlist_not_supported", "Submit a URL that identifies one video; playlists are not supported.")
        raise YouTubeUrlError("invalid_url", "The YouTube URL must identify one 11-character video ID.")

    return {
        "video_id": video_id,
        "canonical_url": f"https://www.youtube.com/watch?v={video_id}",
    }


def is_youtube_host(host: str | None) -> bool:
    return bool(host and host.lower().rstrip(".") in YOUTUBE_HOSTS)
