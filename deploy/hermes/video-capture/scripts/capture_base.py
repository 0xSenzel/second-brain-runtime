"""Shared pieces for platform modules: the Platform type, the capture record, and helpers.

A platform module (``platform_NAME.py``) defines one ``PLATFORM``. ``capture_platforms``
collects them into the registry. Standard library only, so both images can import it.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from capture_errors import CaptureError

RECORD_SCHEMA = 1
MAX_MEDIA_BYTES = 2 * 1024 * 1024 * 1024
KINDS = ("video", "carousel")


class VerificationFailed(CaptureError, ValueError):
    """``CaptureError("verification_failed")`` that older callers can still catch as ``ValueError``."""

    def __init__(self, message: str = ""):
        super().__init__("verification_failed", message)


def host_under(host, roots) -> bool:
    """True when ``host`` equals a root or is a subdomain of one."""
    host = str(host or "").lower().rstrip(".")
    return any(host == root or host.endswith("." + root) for root in roots)


def hostname(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def validate_first_party_url(platform: "Platform", url: str) -> None:
    """HTTPS, no credentials, default port, host under the platform root."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Malformed capture URL") from exc
    if parsed.scheme.lower() != "https" or not host or parsed.username or parsed.password:
        raise ValueError("Capture URL must be HTTPS without embedded credentials")
    if not platform.matches_host(host):
        raise ValueError(f"Capture URL must use an allowlisted {platform.name} host")
    if port not in (None, 443):
        raise ValueError("Capture URL may not use a non-standard port")


def inside(path: Path, outdir) -> bool:
    return path.is_relative_to(Path(outdir).resolve()) and path.is_file()


def check_post_identity(platform: "Platform", result: dict, requested_url: str) -> str:
    """Bind a result to one post ID across the page URL, the metadata, and the request."""
    post_id = str(result.get("post_id") or "")
    final_url = str(result.get("final_url") or "")
    platform.validate_url(final_url)
    final_id = platform.post_id(final_url)
    requested_id = platform.post_id(requested_url) if requested_url else None
    if not post_id or not final_id or final_id != post_id or (requested_id and requested_id != post_id):
        raise ValueError("capture page and metadata post IDs do not match")
    return post_id


def build_record(platform: "Platform", job: dict, result: dict, *, kind: str, canonical_id: str,
                 canonical_url: str, files: list, media_type, metadata: dict, provenance: dict,
                 integrity: dict, hashes: dict | None = None) -> dict:
    """The capture record every consumer reads.

    ``media_type`` is one type for every file, or a list with one type per file (a mixed
    carousel). ``hashes`` maps a file path to its SHA-256.
    """
    if kind not in KINDS:
        raise ValueError(f"unsupported capture kind: {kind}")
    hashes = hashes or {}
    types = list(media_type) if isinstance(media_type, (list, tuple)) else [media_type] * len(files)
    if len(types) != len(files) or any(kind_ not in {"video", "image"} for kind_ in types):
        raise ValueError("every asset needs a media type of video or image")
    assets = []
    for index, path in enumerate(files):
        entry = {"index": index, "path": str(path), "media_type": types[index], "sha256": hashes.get(str(path))}
        try:
            entry["bytes"] = Path(path).stat().st_size
        except OSError:
            entry["bytes"] = int(result["bytes"]) if len(files) == 1 and result.get("bytes") else None
        assets.append(entry)
    return {
        "schema": RECORD_SCHEMA,
        "platform": platform.name,
        "kind": kind,
        "capture_job": job.get("id"),
        "submitted_url": job.get("url"),
        "canonical_id": str(canonical_id),
        "canonical_url": canonical_url,
        "metadata": {key: value for key, value in metadata.items() if value is not None},
        "assets": assets,
        "provenance": provenance,
        "integrity": integrity,
    }


@dataclass(frozen=True)
class Platform:
    name: str
    worker: str                       # collector script the service runs
    roots: tuple[str, ...]            # host roots: the host or any subdomain is accepted
    validate_url: Callable[[str], None]
    verifier: Callable[..., None]
    normalize: Callable[..., dict]    # (platform, job, result, hashes) -> capture record
    post_id_re: re.Pattern | None = None
    post_id_from: Callable[[str], str | None] | None = None
    exact_hosts: frozenset[str] = frozenset()   # hosts accepted without subdomain matching
    media_roots: tuple[str, ...] = ()           # first-party video hosts; empty means not allowlisted
    image_roots: tuple[str, ...] = ()           # first-party image hosts for carousels
    metadata_roots: tuple[str, ...] = ()        # hosts that may serve post metadata
    source_type: str = "social_url"             # result.json source.type for this platform
    max_bytes: int = MAX_MEDIA_BYTES            # final media budget for one capture
    max_assets: int = 35                        # carousel slides
    kinds: tuple[str, ...] = ("video",)
    extra: dict = field(default_factory=dict)

    def matches_host(self, host) -> bool:
        host = str(host or "").lower().rstrip(".")
        return host in self.exact_hosts or host_under(host, self.roots)

    def post_id(self, url: str) -> str | None:
        """The platform's own post or video ID in ``url``, or None for a short link."""
        if self.post_id_from:
            return self.post_id_from(url)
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

    def identity_keys(self, url: str) -> set[str]:
        """Keys that name this post in other records: its ID when the URL carries one."""
        try:
            post_id = self.post_id(url)
        except (ValueError, TypeError):
            return set()
        return {post_id} if post_id else set()

    def is_media_host(self, host) -> bool:
        return host_under(host, self.media_roots)

    def is_image_host(self, host) -> bool:
        return host_under(host, self.image_roots)

    def verify(self, result: dict, outdir, requested_url: str | None = None) -> None:
        self.verifier(self, result, outdir, requested_url)

    def record(self, job: dict, result: dict, hashes: dict | None = None) -> dict:
        return self.normalize(self, job, result, hashes or {})


REQUEST_SCHEMA = 1


def collector_request(argv: list[str], default_outdir: str = "/opt/data/cache/videos") -> dict:
    """Read a collector's input: ``--request PATH`` (from the service) or ``URL [OUTDIR]`` by hand.

    The request names the job, URL, platform, output directory, deadline, and byte limit.
    A collector stamps ``platform`` and ``submitted_url`` from it on every result.
    """
    if len(argv) == 2 and argv[0] == "--request":
        request = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        if request.get("schema") != REQUEST_SCHEMA or not request.get("url") or not request.get("outdir"):
            raise ValueError("collector request must have schema 1, url, and outdir")
        return request
    if not argv or argv[0].startswith("-"):
        raise ValueError("usage: COLLECTOR URL [OUTDIR] | COLLECTOR --request PATH")
    return {"schema": REQUEST_SCHEMA, "url": argv[0], "outdir": argv[1] if len(argv) > 1 else default_outdir,
            "platform": None, "job_id": None, "deadline_s": None, "max_bytes": None}


def envelope(result: dict, request: dict) -> dict:
    """Add the shared result fields every collector reports."""
    if request.get("platform"):
        result.setdefault("platform", request["platform"])
    result.setdefault("submitted_url", request["url"])
    return result
