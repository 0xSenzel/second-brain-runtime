"""Private, single-worker capture service. No Hermes dependencies or credentials."""
from __future__ import annotations

import json
import hashlib
import inspect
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
from urllib.parse import urlsplit

import capture_platforms
from youtube_urls import MAX_MEDIA_BYTES, parse_youtube_url

MEDIA_ROOT = Path("/opt/data/cache/videos")
STATE_ROOT = Path("/var/lib/capture")
CAPTURE_SECONDS = 3600
RETENTION_SECONDS = 6 * 3600
YOUTUBE_MEDIA_LIMIT = MAX_MEDIA_BYTES
TEMPORARY_MEDIA_LIMIT = 2 * 1024 * 1024 * 1024
MIN_CAPTURE_FREE_BYTES = YOUTUBE_MEDIA_LIMIT + TEMPORARY_MEDIA_LIMIT + 256 * 1024 * 1024
MAX_PENDING_JOBS = 16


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
    return capture_platforms.get(platform).identity(url)


TIKTOK_MEDIA_ROOTS = capture_platforms.get("tiktok").media_roots
WORKERS = {name: platform.worker for name, platform in capture_platforms.PLATFORMS.items()}
_host_under = capture_platforms.host_under


def validate_capture_url(url):
    platform = capture_platforms.detect(url)
    capture_platforms.get(platform).validate_url(url)
    return platform


def validate_result(result, outdir, requested_url=None):
    """Verify a collector report once, with the shared platform rules."""
    capture_platforms.verify_result(result, outdir, requested_url)


validate_youtube_result = validate_tiktok_result = validate_result


def run_capture(url, outdir, progress_path, cancel_event=None):
    try:
        platform = validate_capture_url(url)
    except ValueError:
        platform = capture_platforms.detect(url, default="douyin")
    worker = capture_platforms.get(platform).worker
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
                    raise RuntimeError("capture process exceeded its one-hour worker deadline")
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
    def __init__(self, state_root=STATE_ROOT, media_root=MEDIA_ROOT, *, runner=run_capture):
        self.state_root = Path(state_root)
        self.media_root = Path(media_root)
        self.job_root = self.state_root / "jobs"
        self.job_root.mkdir(parents=True, exist_ok=True)
        self.media_root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.active = None
        self.worker_running = False
        self.runner = runner
        self.pending = []
        self.cancel_events = {}
        for path in self.job_root.glob("*/job.json"):
            job = json.loads(path.read_text())
            if job["status"] == "running":
                job.update(status="failed", error="capture interrupted by service restart", finished_at=time.time())
                self.save(job)
            elif job["status"] == "queued":
                self.pending.append(job["id"])
        self._start_worker_locked()
        threading.Thread(target=self._cleanup_loop, daemon=True, name="capture-cleanup").start()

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
            job.update(status="failed", error="captured media checksum changed after verification")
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
            for path in self.job_root.glob("*/job.json"):
                job = json.loads(path.read_text())
                if (job["status"] not in {"complete", "failed", "cancelled"}
                        or time.time() - job.get("finished_at", time.time()) < RETENTION_SECONDS):
                    continue
                if job.get("pinned"):
                    continue
                media = self.media_root / job["id"]
                if (job.get("owns_media") is True and media.is_dir() and not media.is_symlink()
                        and not (media / ".pinned-for-review").exists()):
                    shutil.rmtree(media)
                job.update(status="expired", error="scratch media expired after six hours; capture again")
                self.save(job)

    def _cleanup_loop(self):
        while True:
            time.sleep(300)
            try:
                self.prune()
            except Exception:
                # A cleanup failure must not stop the capture worker.
                continue

    def _start_worker_locked(self):
        if self.active is None and self.pending and not self.worker_running:
            self.worker_running = True
            threading.Thread(target=self._worker_loop, daemon=True, name="capture-queue").start()

    def _worker_loop(self):
        while True:
            with self.lock:
                job = None
                while self.pending:
                    job_id = self.pending.pop(0)
                    try:
                        candidate = self.get(job_id)
                    except (ValueError, FileNotFoundError):
                        continue
                    if candidate.get("status") == "queued":
                        job = candidate
                        break
                if job is None:
                    self.active = None
                    self.worker_running = False
                    return
                free = shutil.disk_usage(self.media_root).free
                if free < MIN_CAPTURE_FREE_BYTES:
                    job.update(status="failed", error="insufficient free space for a bounded 2 GiB final file and 2 GiB temporary merge budget",
                               finished_at=time.time(), error_code="insufficient_space")
                    self.save(job)
                    continue
                job.update(status="running", started_at=time.time())
                self.active = job["id"]
                self.cancel_events[job["id"]] = threading.Event()
                self.save(job)
            self._run(job, self.cancel_events[job["id"]])

    def submit(self, url):
        platform = validate_capture_url(url)
        canonical_id = _canonical_identity(url, platform)
        with self.lock:
            self.prune()
            for path in self.job_root.glob("*/job.json"):
                existing = json.loads(path.read_text())
                old_platform = existing.get("platform")
                try:
                    old_id = existing.get("canonical_id") or _canonical_identity(existing.get("url", ""), old_platform)
                except (ValueError, TypeError):
                    continue
                alias = canonical_id if canonical_id.startswith("alias:") else None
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
            self._start_worker_locked()
            return dict(job)

    def cancel(self, job_id):
        with self.lock:
            job = self.get(job_id)
            if job.get("status") == "queued":
                job.update(status="cancelled", error="capture cancelled before it started", finished_at=time.time())
                self.pending = [item for item in self.pending if item != job_id]
                self.save(job)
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
        except Exception as exc:
            # Browser/client errors can contain signed URLs. Detailed browser
            # logs stay in the private state volume, not the HTTP response.
            job.update(status="failed", error=f"capture worker failed: {type(exc).__name__}; inspect service logs")
            with (self.directory(job["id"]) / "progress.jsonl").open("a") as progress:
                progress.write(json.dumps({"stage": "worker_failed", "error_type": type(exc).__name__}) + "\n")
        finally:
            with self.lock:
                job["finished_at"] = time.time()
                self.save(job)
                self.active = None
                self.cancel_events.pop(job["id"], None)
                self._start_worker_locked()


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
            if self.path == "/health":
                self.reply(200, {"status": "ready", "active_job": jobs.active,
                                 "queued_jobs": len(jobs.pending),
                                 "worker_running": jobs.worker_running})
                return
            if not self.path.startswith("/jobs/"):
                self.reply(404, {"error": "unknown endpoint"})
                return
            try:
                self.reply(200, jobs.get(self.path.removeprefix("/jobs/")))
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
