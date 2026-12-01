"""Private capture service (one worker by default). No Hermes dependencies or credentials."""
from __future__ import annotations

import json
import hashlib
import inspect
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from browser_network_guard import validate_capture_entry_url
from capture_classify import classify_exception, result_failure, sanitize_message, stored_failure_code
from capture_errors import CaptureError
from capture_index import JobIndex
from youtube_urls import MAX_MEDIA_BYTES, YouTubeUrlError, is_youtube_host, parse_youtube_url

MEDIA_ROOT = Path("/opt/data/cache/videos")
STATE_ROOT = Path("/var/lib/capture")
CAPTURE_SECONDS = 3600
RETENTION_SECONDS = 6 * 3600
YOUTUBE_MEDIA_LIMIT = MAX_MEDIA_BYTES
TEMPORARY_MEDIA_LIMIT = 2 * 1024 * 1024 * 1024
MIN_CAPTURE_FREE_BYTES = YOUTUBE_MEDIA_LIMIT + TEMPORARY_MEDIA_LIMIT + 256 * 1024 * 1024
MAX_PENDING_JOBS = 16
MAX_LONG_POLL_SECONDS = 30


class CaptureBusy(Exception):
    pass


class CapturePlatformMismatch(ValueError):
    pass


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _canonical_identity(url, platform):
    if platform == "youtube":
        return parse_youtube_url(url)["video_id"]
    match = re.search(r"/(?:video|note|photo)/(\d+)(?:/|$)", urlsplit(url).path)
    if match:
        return match.group(1)
    # A short link has no post ID until the collector follows its validated
    # redirect. Keep its normalized submitted-link alias until then.
    parsed = urlsplit(url)
    query = f"?{parsed.query}" if parsed.query else ""
    return "alias:" + (parsed.hostname or "").lower().rstrip(".") + parsed.path + query


TIKTOK_MEDIA_ROOTS = ("tiktok.com", "tiktokcdn.com", "tiktokv.com")
WORKERS = {"youtube": "capture_youtube.py", "douyin": "capture-douyin.py", "tiktok": "capture-post.py"}


def _host_under(host, roots):
    host = str(host or "").lower().rstrip(".")
    return any(host == root or host.endswith("." + root) for root in roots)


def validate_capture_url(url):
    parsed = urlsplit(url)
    if is_youtube_host(parsed.hostname):
        parse_youtube_url(url)
        return "youtube"
    if _host_under(parsed.hostname, ("tiktok.com",)):
        validate_capture_entry_url(url, "tiktok")
        return "tiktok"
    validate_capture_entry_url(url, "douyin")
    return "douyin"


def validate_youtube_result(result, outdir, requested_url):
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
    if (not path.is_relative_to(Path(outdir).resolve()) or not path.is_file()
            or path.stem != video_id or path.stat().st_size != size):
        raise ValueError("YouTube media is missing or does not match its report")


def validate_tiktok_result(result, outdir, requested_url):
    """Bind a TikTok video to the requested post, its first-party metadata, and HTTPS media."""
    if result.get("kind", "video") != "video":
        raise ValueError("TikTok capture supports single videos only")
    if (result.get("platform") != "tiktok" or result.get("submitted_url") != requested_url
            or result.get("media_source_verified") is not True
            or result.get("post_metadata_verified") is not True
            or result.get("source_verification") != "matched-tiktok-post-id-post-metadata-media-field"
            or result.get("media_source_field") not in {"playAddr", "downloadAddr", "urls"}):
        raise ValueError("capture did not verify TikTok post metadata and media field")
    post_id = str(result.get("post_id") or "")
    final_url = str(result.get("final_url") or "")
    validate_capture_entry_url(final_url, "tiktok")
    final = re.search(r"/(?:video|photo)/(\d+)(?:/|$)", urlsplit(final_url).path)
    requested = re.search(r"/(?:video|photo)/(\d+)(?:/|$)", urlsplit(requested_url).path)
    if not post_id or not final or final.group(1) != post_id or (requested and requested.group(1) != post_id):
        raise ValueError("capture page and metadata post IDs do not match")
    source = result.get("post_metadata_source") or {}
    source_id = re.search(r"/(?:video|photo|embed)(?:/v2)?/(\d+)(?:/|$)", str(source.get("path") or ""))
    if (source.get("scheme") != "https" or source.get("port") not in (None, 443)
            or not _host_under(source.get("host"), ("tiktok.com",))
            or not source_id or source_id.group(1) != post_id):
        raise ValueError("capture metadata did not come from the requested TikTok post")
    if (result.get("media_source_scheme") != "https" or result.get("media_download_scheme") != "https"
            or not _host_under(result.get("media_source_host"), TIKTOK_MEDIA_ROOTS)
            or not _host_under(result.get("media_download_host"), TIKTOK_MEDIA_ROOTS)):
        raise ValueError("capture did not prove an HTTPS first-party TikTok media source")
    path = Path(str(result.get("file") or "")).resolve()
    try:
        size = int(result["bytes"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("TikTok capture returned an invalid media size") from exc
    if (not path.is_relative_to(Path(outdir).resolve()) or not path.is_file()
            or path.stem != post_id or size <= 100_000 or path.stat().st_size != size):
        raise ValueError("TikTok media is missing or does not match its report")


def validate_result(result, outdir, requested_url=None):
    """Reject incomplete provenance and media outside this capture's directory."""
    if result.get("ok") is not True or result.get("status") != "complete":
        return
    if result.get("platform") == "youtube":
        validate_youtube_result(result, outdir, requested_url)
        return
    if result.get("platform") == "tiktok":
        validate_tiktok_result(result, outdir, requested_url or result.get("submitted_url", ""))
        return
    if result.get("media_source_verified") is not True or result.get("post_metadata_verified") is not True:
        raise ValueError("capture did not verify matched post metadata")
    post_id = str(result.get("post_id", ""))
    final_url = result.get("final_url", "")
    validate_capture_entry_url(final_url, "douyin")
    match = re.search(r"/(?:video|note|photo)/(\d+)(?:/|$)", urlsplit(final_url).path)
    if not match or match.group(1) != post_id:
        raise ValueError("capture page and metadata post IDs do not match")
    source = result.get("post_metadata_source") or {}
    host = str(source.get("host") or "").lower().rstrip(".")
    if (source.get("scheme") != "https" or source.get("port") != 443
            or source.get("path") != "/aweme/v1/web/aweme/detail"
            or not (host == "douyin.com" or host.endswith(".douyin.com")
                    or host == "iesdouyin.com" or host.endswith(".iesdouyin.com"))):
        raise ValueError("capture metadata did not come from Douyin's HTTPS detail endpoint")
    files = [result["file"]] if result.get("file") else result.get("files", [])
    if not files:
        raise ValueError("capture returned no media")
    for filename in files:
        path = Path(filename).resolve()
        if not path.is_relative_to(outdir.resolve()) or not path.is_file():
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


def run_capture(url, outdir, progress_path, cancel_event=None):
    try:
        platform = validate_capture_url(url)
    except (ValueError, YouTubeUrlError):
        host = ""
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            pass
        platform = ("youtube" if is_youtube_host(host) else
                    "tiktok" if _host_under(host, ("tiktok.com",)) else "douyin")
    worker = WORKERS[platform]
    command = [sys.executable, str(Path(__file__).with_name(worker)), url, str(outdir)]
    process = None

    def terminate_child():
        if process is None or process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()

    try:
        with (progress_path.parent / "result.json").open("w+") as output, progress_path.open("a") as progress:
            process = subprocess.Popen(command, stdout=output, stderr=progress, start_new_session=True)
            started = time.monotonic()
            while process.poll() is None:
                elapsed = time.monotonic() - started
                if cancel_event is not None and cancel_event.is_set():
                    terminate_child()
                    return {
                        "ok": False, "status": "cancelled", "platform": platform, "kind": "video",
                        "submitted_url": url, "media_source_verified": False,
                        "post_metadata_verified": False, "error_code": "cancelled",
                        "error": "Capture was cancelled.",
                    }
                if elapsed >= CAPTURE_SECONDS:
                    terminate_child()
                    if platform == "youtube":
                        return {
                            "ok": False, "status": "failed", "platform": "youtube", "kind": "video",
                            "submitted_url": url, "media_source_verified": False,
                            "post_metadata_verified": False, "error_code": "timeout",
                            "error": "YouTube capture exceeded the one-hour worker deadline.",
                        }
                    raise CaptureError("timeout", "capture process exceeded its one-hour worker deadline")
                if platform == "youtube":
                    temporary_total = 0
                    final_total = 0
                    try:
                        for path in Path(outdir).rglob("*"):
                            if path.is_symlink():
                                temporary_total = TEMPORARY_MEDIA_LIMIT + 1
                                break
                            if path.is_file():
                                try:
                                    size = path.stat().st_size
                                    name = path.name.lower()
                                    split_stream = bool(re.search(r"\.f\d+\.", name))
                                    partial = name.endswith((".part", ".ytdl", ".temp"))
                                    if path.suffix.lower() in {".mp4", ".m4v", ".mov", ".mkv", ".webm"} and not split_stream and not partial:
                                        final_total += size
                                    else:
                                        temporary_total += size
                                except FileNotFoundError:
                                    # yt-dlp may atomically replace a .part file during a scan.
                                    continue
                    except FileNotFoundError:
                        # The worker may remove or recreate its scratch directory during cleanup.
                        pass
                    if final_total > YOUTUBE_MEDIA_LIMIT or temporary_total > TEMPORARY_MEDIA_LIMIT:
                        terminate_child()
                        code = "size_limit_exceeded" if final_total > YOUTUBE_MEDIA_LIMIT else "temporary_space_limit_exceeded"
                        progress.write(json.dumps({"stage": code}) + "\n")
                        return {
                            "ok": False, "status": "failed", "platform": "youtube", "kind": "video",
                            "submitted_url": url, "media_source_verified": False,
                            "post_metadata_verified": False, "error_code": code,
                            "error": ("YouTube final media exceeded the 2 GiB limit." if final_total > YOUTUBE_MEDIA_LIMIT
                                      else "YouTube temporary split-stream or merge files exceeded the 2 GiB temporary budget."),
                        }
                time.sleep(0.05)
            if process.returncode:
                raise RuntimeError(f"capture process exited with status {process.returncode}; inspect its progress log")
            output.seek(0)
            result = json.load(output)
    finally:
        # Preserve cleanup if a directory scan, output read, or other step fails.
        terminate_child()
    return result


class CaptureJobs:
    def __init__(self, state_root=STATE_ROOT, media_root=MEDIA_ROOT, *, runner=run_capture, workers=None):
        self.state_root = Path(state_root)
        self.media_root = Path(media_root)
        self.job_root = self.state_root / "jobs"
        self.job_root.mkdir(parents=True, exist_ok=True)
        self.media_root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.workers = self._worker_count(workers)
        self.running = {}  # job ID -> platform; at most one job per platform
        self.runner = runner
        self.pending = []
        self._queued_platform = {}
        self.cancel_events = {}
        self.started_at = time.time()
        self.stats = {}
        self.index = JobIndex(self.state_root / "jobs.sqlite3")
        self._recover()
        with self.lock:
            self._dispatch_locked()
        threading.Thread(target=self._cleanup_loop, daemon=True, name="capture-cleanup").start()

    @staticmethod
    def _worker_count(workers):
        if workers is None:
            try:
                workers = int(os.environ.get("CAPTURE_WORKERS", "1"))
            except ValueError:
                workers = 1
        return max(1, min(int(workers), 8))

    @property
    def active(self):
        return next(iter(self.running), None)

    @property
    def worker_running(self):
        return bool(self.running)

    def _index(self, job):
        canonical = job.get("canonical_id")
        if not canonical and job.get("url"):
            try:
                canonical = _canonical_identity(job["url"], job.get("platform"))
            except (ValueError, TypeError):
                canonical = None
        self.index.upsert(job, canonical)

    def _recover(self):
        """Rebuild the index from job.json (the source of truth) and re-queue what was waiting."""
        self.index.reset()
        for path in sorted(self.job_root.glob("*/job.json")):
            job = json.loads(path.read_text())
            if job["status"] == "running":
                job.update(status="failed", error="capture interrupted by service restart",
                           error_code="service_restart", finished_at=time.time())
                self.save(job)
            else:
                self._index(job)
        for job_id, platform in self.index.queued():
            self.pending.append(job_id)
            self._queued_platform[job_id] = platform

    def directory(self, job_id):
        if not re.fullmatch(r"[0-9a-f]{32}", job_id):
            raise ValueError("invalid capture job ID")
        return self.job_root / job_id

    def save(self, job):
        directory = self.directory(job["id"])
        directory.mkdir(parents=True, exist_ok=True)
        temporary = directory / "job.json.tmp"
        temporary.write_text(json.dumps(job, ensure_ascii=False, indent=2) + "\n")
        temporary.replace(directory / "job.json")
        self._index(job)

    def get(self, job_id):
        with self.lock:
            directory = self.directory(job_id)
            job = json.loads((directory / "job.json").read_text())
            if not job.get("canonical_id") and job.get("url"):
                try:
                    result = job.get("result") or {}
                    job["canonical_id"] = str(result.get("video_id") or result.get("post_id")
                                                or _canonical_identity(job["url"], job.get("platform")))
                    job.setdefault("submitted_aliases", [_canonical_identity(job["url"], job.get("platform"))])
                    self.save(job)
                except (ValueError, TypeError):
                    pass
            progress = directory / "progress.jsonl"
            if progress.is_file():
                with progress.open("rb") as stream:
                    stream.seek(max(0, progress.stat().st_size - 8192))
                    lines = stream.read().decode("utf-8", errors="replace").splitlines()
                for line in reversed(lines):
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(event, dict) and "stage" in event:
                        job["progress"] = event
                        break
            self._backfill_checksum(job)
            # Records saved before error codes existed still report a code.
            code = stored_failure_code(job)
            if code and not job.get("error_code"):
                job["error_code"] = code
            return job

    def _backfill_checksum(self, job, *, verify=False):
        result = job.get("result") or {}
        filename = result.get("file")
        if job.get("status") != "complete" or not filename:
            return
        path = Path(filename).resolve()
        if not path.is_file() or not path.is_relative_to((self.media_root / job["id"]).resolve()):
            return
        recorded = result.get("sha256") or (result.get("integrity") or {}).get("sha256")
        if recorded and not verify:
            return
        digest = _sha256(path)
        if recorded and recorded != digest:
            job.update(status="failed", error="captured media checksum changed after verification",
                       error_code="verification_failed")
            self.save(job)
            return
        if not recorded:
            result["sha256"] = digest
            result.setdefault("integrity", {})["sha256"] = digest
            job["result"] = result
            self.save(job)
        elif verify:
            result["sha256"] = digest

    def pin(self, job_id, reason="active analysis or pending review", owner="legacy"):
        if not isinstance(owner, str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,96}", owner):
            raise ValueError("invalid pin owner")
        with self.lock:
            job = self.get(job_id)
            if job.get("status") != "complete" or not (job.get("result") or {}).get("ok"):
                raise ValueError("only a verified completed capture can be pinned")
            self._backfill_checksum(job, verify=True)
            job = self.get(job_id)
            if job.get("status") != "complete" or not (job.get("result") or {}).get("sha256"):
                raise ValueError("capture checksum verification failed")
            media_dir = self.media_root / job_id
            if not media_dir.is_dir() or media_dir.is_symlink():
                raise ValueError("capture media directory is missing")
            (media_dir / ".pinned-for-review").write_text(str(reason)[:300] + "\n", encoding="utf-8")
            owners = set(job.get("pin_owners", []))
            if job.get("pinned") and not owners:
                job["legacy_pin"] = True
            owners.add(owner)
            job["pin_owners"] = sorted(owners)
            job["pinned"] = True
            job["pin_reason"] = str(reason)[:300]
            self.save(job)
            return {"id": job_id, "pinned": True, "pin_owners": job["pin_owners"]}

    def unpin(self, job_id, owner):
        if not isinstance(owner, str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,96}", owner):
            raise ValueError("invalid pin owner")
        with self.lock:
            job = self.get(job_id)
            owners = set(job.get("pin_owners", []))
            owners.discard(owner)
            job["pin_owners"] = sorted(owners)
            job["pinned"] = bool(owners) or bool(job.get("legacy_pin"))
            job.pop("pin_reason", None) if not job["pinned"] else None
            media_dir = self.media_root / job_id
            if media_dir.is_dir() and not media_dir.is_symlink():
                if job["pinned"]:
                    reasons = [job.get("pin_reason", "active analysis or pending review")]
                    (media_dir / ".pinned-for-review").write_text("\n".join(reasons)[:300] + "\n", encoding="utf-8")
                else:
                    (media_dir / ".pinned-for-review").unlink(missing_ok=True)
            self.save(job)
            return {"id": job_id, "pinned": job["pinned"], "pin_owners": job["pin_owners"]}

    def prune(self):
        with self.lock:
            for job_id in self.index.expirable(time.time() - RETENTION_SECONDS):
                try:
                    job = json.loads((self.directory(job_id) / "job.json").read_text())
                except (OSError, ValueError):
                    continue
                if (job["status"] not in {"complete", "failed", "cancelled"}
                        or time.time() - job.get("finished_at", time.time()) < RETENTION_SECONDS):
                    continue
                if job.get("pinned"):
                    continue
                media = self.media_root / job["id"]
                if (job.get("owns_media") is True and media.is_dir() and not media.is_symlink()
                        and not (media / ".pinned-for-review").exists()):
                    shutil.rmtree(media)
                job.update(status="expired", error="scratch media expired after six hours; capture again",
                           error_code="expired")
                self.save(job)

    def _cleanup_loop(self):
        while True:
            time.sleep(300)
            try:
                self.prune()
            except Exception:
                # A cleanup failure must not stop the capture worker.
                continue

    def _record_outcome(self, job):
        """Count one finished job for /health. Cancellations are neither successes nor failures."""
        entry = self.stats.setdefault(job.get("platform") or "unknown", {
            "completed": 0, "failed": {}, "last_failure": None, "consecutive_failures": 0})
        if job.get("status") == "complete":
            entry["completed"] += 1
            entry["consecutive_failures"] = 0
        elif job.get("status") == "failed":
            code = job.get("error_code") or "collector_failed"
            entry["failed"][code] = entry["failed"].get(code, 0) + 1
            entry["last_failure"] = {"code": code, "at": time.time()}
            entry["consecutive_failures"] += 1

    def health(self):
        with self.lock:
            return {"status": "ready", "active_job": self.active, "active_jobs": list(self.running),
                    "queued_jobs": len(self.pending), "worker_running": self.worker_running,
                    "workers": self.workers, "since": self.started_at,
                    "platforms": json.loads(json.dumps(self.stats))}

    def _dispatch_locked(self):
        """Start queued jobs while a worker slot is free; at most one running job per platform."""
        while len(self.running) < self.workers:
            busy = set(self.running.values())
            picked = next((job_id for job_id in self.pending
                           if self._queued_platform.get(job_id) not in busy), None)
            if picked is None:
                return
            self.pending.remove(picked)
            self._queued_platform.pop(picked, None)
            try:
                job = self.get(picked)
            except (ValueError, FileNotFoundError):
                continue
            if job.get("status") != "queued":
                continue
            free = shutil.disk_usage(self.media_root).free
            if free < MIN_CAPTURE_FREE_BYTES:
                job.update(status="failed", error="insufficient free space for a bounded 2 GiB final file and 2 GiB temporary merge budget",
                           finished_at=time.time(), error_code="insufficient_space")
                self.save(job)
                self._record_outcome(job)
                self.changed.notify_all()
                continue
            job.update(status="running", started_at=time.time())
            self.running[job["id"]] = job.get("platform")
            event = self.cancel_events[job["id"]] = threading.Event()
            self.save(job)
            self.changed.notify_all()
            threading.Thread(target=self._run, args=(job, event), daemon=True, name="capture-" + job["id"][:8]).start()

    def submit(self, url):
        platform = validate_capture_url(url)
        canonical_id = _canonical_identity(url, platform)
        alias = canonical_id if canonical_id.startswith("alias:") else None
        with self.lock:
            self.prune()
            for job_id in self.index.candidates(platform, canonical_id, alias):
                try:
                    existing = json.loads((self.directory(job_id) / "job.json").read_text())
                except (OSError, ValueError):
                    continue
                old_platform = existing.get("platform")
                try:
                    old_id = existing.get("canonical_id") or _canonical_identity(existing.get("url", ""), old_platform)
                except (ValueError, TypeError):
                    continue
                matches_identity = old_id == canonical_id
                matches_alias = alias and alias in existing.get("submitted_aliases", [])
                if old_platform != platform or not (matches_identity or matches_alias):
                    continue
                status = existing.get("status")
                if status in {"running", "queued"}:
                    return {**existing, "request_alias": url}
                if status == "complete" and time.time() - existing.get("finished_at", 0) < RETENTION_SECONDS:
                    result = existing.get("result") or {}
                    try:
                        source_dir = self.media_root / existing["id"]
                        validate_result(result, source_dir, existing["url"])
                        self._backfill_checksum(existing, verify=True)
                        result = existing.get("result") or {}
                        if result.get("ok") is True and result.get("sha256") == _sha256(Path(result["file"])):
                            self.save(existing)
                            return {**existing, "request_alias": url, "reused": True}
                    except (KeyError, OSError, TypeError, ValueError):
                        continue
            if len(self.pending) >= MAX_PENDING_JOBS:
                raise CaptureBusy("capture queue is full; retry after a job completes")
            free = shutil.disk_usage(self.media_root).free
            if free < MIN_CAPTURE_FREE_BYTES:
                raise CaptureBusy("insufficient free space for the bounded capture and merge budgets")
            job_id = uuid.uuid4().hex
            media_dir = self.media_root / job_id
            if media_dir.exists() or media_dir.is_symlink():
                raise CaptureBusy("could not allocate a unique media directory")
            job = {"id": job_id, "url": url, "platform": platform,
                   "canonical_id": canonical_id, "status": "queued", "created_at": time.time(),
                   "owns_media": True,
                   "submitted_aliases": [canonical_id] if canonical_id.startswith("alias:") else []}
            self.save(job)
            self.pending.append(job["id"])
            self._queued_platform[job["id"]] = platform
            self._dispatch_locked()
            return dict(job)

    def cancel(self, job_id):
        with self.lock:
            job = self.get(job_id)
            if job.get("status") == "queued":
                job.update(status="cancelled", error="capture cancelled before it started",
                           error_code="cancelled", finished_at=time.time())
                self.pending = [item for item in self.pending if item != job_id]
                self._queued_platform.pop(job_id, None)
                self.save(job)
                self.changed.notify_all()
                return job
            if job.get("status") != "running":
                return job
            event = self.cancel_events.get(job_id)
            if event is None:
                raise RuntimeError("active capture cancellation state is unavailable")
            event.set()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            state = self.get(job_id)
            if state.get("status") != "running":
                return state
            time.sleep(0.05)
        raise RuntimeError("capture worker did not stop after cancellation request")

    def wait_for(self, job_id, timeout):
        """Return the job once it leaves queued/running, or after timeout seconds (at most 30)."""
        deadline = time.monotonic() + max(0.0, min(float(timeout), MAX_LONG_POLL_SECONDS))
        with self.lock:
            while True:
                job = self.get(job_id)
                remaining = deadline - time.monotonic()
                if job.get("status") not in {"queued", "running"} or remaining <= 0:
                    return job
                self.changed.wait(remaining)

    def _run(self, job, cancel_event):
        try:
            outdir = self.media_root / job["id"]
            outdir.mkdir()
            progress = self.directory(job["id"]) / "progress.jsonl"
            parameters = inspect.signature(self.runner).parameters
            accepts_cancel = "cancel_event" in parameters or any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
            )
            if accepts_cancel:
                result = self.runner(job["url"], outdir, progress, cancel_event=cancel_event)
            else:
                result = self.runner(job["url"], outdir, progress)
            validate_result(result, outdir, job["url"])
            if job.get("platform") == "youtube":
                requested = parse_youtube_url(job["url"])
                if result.get("ok") is True and requested["video_id"] != str(result.get("video_id")):
                    raise ValueError("capture returned a different YouTube video than requested")
            else:
                requested = re.search(r"/(?:video|note|photo)/(\d+)(?:/|$)", urlsplit(job["url"]).path)
                if result.get("ok") is True and requested and requested.group(1) != str(result.get("post_id")):
                    raise ValueError("capture returned a different post from the requested URL")
            if result.get("ok") is True:
                file_value = result.get("file")
                if file_value:
                    result["sha256"] = _sha256(Path(file_value))
                    result.setdefault("integrity", {})["sha256"] = result["sha256"]
                result["capture_job"] = job["id"]
                if job.get("platform") in {"douyin", "tiktok"}:
                    job["canonical_id"] = str(result.get("post_id"))
                    alias = _canonical_identity(job["url"], job["platform"])
                    job.setdefault("submitted_aliases", [])
                    if alias.startswith("alias:") and alias not in job["submitted_aliases"]:
                        job["submitted_aliases"].append(alias)
            cancelled = cancel_event.is_set() or result.get("status") == "cancelled"
            job.update(result=result, status="cancelled" if cancelled else "complete" if result.get("ok") is True else "failed")
            if job["status"] != "complete":
                code, message = result_failure(result, cancelled=cancelled)
                job.update(error_code=code, error=message)
        except Exception as exc:
            # Browser/client errors can contain signed URLs. The stored message has URL
            # queries, cookies, and tokens removed; raw detail stays in the private logs.
            code, message = classify_exception(exc)
            job.update(status="failed", error=message, error_code=code)
            with (self.directory(job["id"]) / "progress.jsonl").open("a") as progress:
                progress.write(json.dumps({"stage": "worker_failed", "error_type": type(exc).__name__,
                                           "error_code": code}) + "\n")
        finally:
            with self.lock:
                try:
                    job["finished_at"] = time.time()
                    self.save(job)
                    self._record_outcome(job)
                finally:
                    # Free the worker slot even if the state write failed.
                    self.running.pop(job["id"], None)
                    self.cancel_events.pop(job["id"], None)
                    self.changed.notify_all()
                    self._dispatch_locked()


def make_server(jobs, *, host="0.0.0.0", port=8080):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Avoid logging request bodies or signed URL queries.

        def reply(self, status, body):
            data = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            parts = urlsplit(self.path)
            if parts.path == "/health":
                self.reply(200, jobs.health())
                return
            if not parts.path.startswith("/jobs/"):
                self.reply(404, {"error": "unknown endpoint"})
                return
            try:
                job_id = parts.path.removeprefix("/jobs/")
                wait = parse_qs(parts.query).get("wait", [None])[0]
                if wait is not None:
                    try:
                        wait = float(wait)
                    except ValueError:
                        self.reply(400, {"error": "wait must be a number of seconds"})
                        return
                if wait is None:
                    self.reply(200, jobs.get(job_id))
                else:
                    jobs.directory(job_id)  # reject malformed IDs before waiting
                    self.reply(200, jobs.wait_for(job_id, wait))
            except (ValueError, FileNotFoundError):
                self.reply(404, {"error": "capture job not found"})

        def do_POST(self):
            if self.path.startswith("/jobs/") and self.path.endswith("/cancel"):
                job_id = self.path.removeprefix("/jobs/").removesuffix("/cancel").rstrip("/")
                try:
                    self.reply(200, jobs.cancel(job_id))
                except (ValueError, FileNotFoundError):
                    self.reply(404, {"error": "capture job not found"})
                except RuntimeError as exc:
                    self.reply(409, {"error": str(exc)})
                return
            if self.path.startswith("/jobs/") and self.path.endswith("/pin"):
                job_id = self.path.removeprefix("/jobs/").removesuffix("/pin").rstrip("/")
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length)) if 0 < length <= 2048 else {}
                    self.reply(200, jobs.pin(job_id, str(body.get("reason") or "active analysis or pending review"),
                                             str(body.get("owner") or "legacy")))
                except (ValueError, FileNotFoundError, TypeError, json.JSONDecodeError):
                    self.reply(404, {"error": "verified capture job not found"})
                return
            if self.path.startswith("/jobs/") and self.path.endswith("/unpin"):
                job_id = self.path.removeprefix("/jobs/").removesuffix("/unpin").rstrip("/")
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length)) if 0 < length <= 2048 else {}
                    self.reply(200, jobs.unpin(job_id, str(body.get("owner") or "")))
                except (ValueError, FileNotFoundError, TypeError, json.JSONDecodeError):
                    self.reply(404, {"error": "capture pin owner not found"})
                return
            if self.path != "/jobs":
                self.reply(404, {"error": "unknown endpoint"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 8192:
                    raise ValueError("capture request must be between 1 and 8192 bytes")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict) or not isinstance(body.get("url"), str):
                    raise ValueError("capture request must contain a URL")
                requested_platform = body.get("platform")
                actual_platform = validate_capture_url(body["url"])
                if requested_platform and requested_platform != actual_platform:
                    raise CapturePlatformMismatch("capture platform does not match URL")
                job = jobs.submit(body["url"])
            except CaptureBusy as exc:
                self.reply(409, {"error": str(exc)})
            except CapturePlatformMismatch as exc:
                self.reply(400, {"error": str(exc)})
            except (ValueError, TypeError):
                self.reply(400, {"error": "provide one valid HTTPS Douyin, TikTok, or YouTube video URL"})
            else:
                self.reply(202, job)

    return ThreadingHTTPServer((host, port), Handler)


def main():
    jobs = CaptureJobs()
    server = make_server(jobs)

    def stop(*args):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    print("capture service ready on port 8080", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
