"""Private capture service (one worker by default). No Hermes dependencies or credentials."""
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
from urllib.parse import parse_qs, urlsplit

import capture_platforms
from capture_classify import classify_exception, result_failure, stored_failure_code
from capture_errors import CaptureError
from capture_index import JobIndex
from youtube_urls import MAX_MEDIA_BYTES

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


def _outcome_of(job):
    """How a job finished. Saved separately because expiry later rewrites status and error_code."""
    return {"status": job.get("status"), "error_code": job.get("error_code")}


def _canonical_identity(url, platform):
    return capture_platforms.get(platform).identity(url)


TIKTOK_MEDIA_ROOTS = capture_platforms.get("tiktok").media_roots
WORKERS = {name: platform.worker for name, platform in capture_platforms.PLATFORMS.items()}
_host_under = capture_platforms.host_under


def validate_capture_url(url):
    platform = capture_platforms.detect(url)
    capture_platforms.get(platform).validate_url(url)
    return platform


def validate_result(result, outdir, requested_url=None, platform=None):
    """Verify a collector report once, with the shared platform rules."""
    capture_platforms.verify_result(result, outdir, requested_url, platform)


def stamp_result(result, job):
    """Record the job's platform and submitted URL on its result.

    Collectors do not all report these (the Douyin collector reports neither), and Hermes
    requires both. A collector value that differs is kept so verification rejects it.
    """
    if isinstance(result, dict):
        result.setdefault("platform", job["platform"])
        result.setdefault("submitted_url", job["url"])
    return result


validate_youtube_result = validate_tiktok_result = validate_result


SCAN_SECONDS = 1.0
FINAL_MEDIA_SUFFIXES = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".webp", ".jpg", ".jpeg", ".png", ".heic"}


def _scratch_usage(outdir: Path) -> tuple[int, int]:
    """(final media bytes, temporary bytes) in a job directory. A symbolic link counts as over budget."""
    final_total = temporary_total = 0
    try:
        for path in outdir.rglob("*"):
            if path.is_symlink():
                return 0, TEMPORARY_MEDIA_LIMIT + 1
            if not path.is_file():
                continue
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                continue  # a downloader may atomically replace a .part file during a scan
            name = path.name.lower()
            split_stream = bool(re.search(r"\.f\d+\.", name))
            partial = name.endswith((".part", ".ytdl", ".temp"))
            if path.suffix.lower() in FINAL_MEDIA_SUFFIXES and not split_stream and not partial:
                final_total += size
            else:
                temporary_total += size
    except FileNotFoundError:
        pass  # the worker may remove or recreate its scratch directory during cleanup
    return final_total, temporary_total


def run_capture(url, outdir, progress_path, cancel_event=None):
    try:
        platform = validate_capture_url(url)
    except ValueError:
        platform = capture_platforms.detect(url, default="douyin")
    rules = capture_platforms.get(platform)
    max_bytes = rules.max_bytes
    request_path = Path(progress_path).parent / "request.json"
    request_path.write_text(json.dumps({
        "schema": 1, "job_id": Path(outdir).name, "url": url, "platform": platform,
        "outdir": str(outdir), "deadline_s": CAPTURE_SECONDS, "max_bytes": max_bytes,
    }) + "\n", encoding="utf-8")
    command = [sys.executable, str(Path(__file__).with_name(rules.worker)), "--request", str(request_path)]
    process = None
    last_scan = float("-inf")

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
                    return {
                        "ok": False, "status": "failed", "platform": platform, "kind": "video",
                        "submitted_url": url, "media_source_verified": False,
                        "post_metadata_verified": False, "error_code": "timeout",
                        "error": "Capture exceeded the one-hour worker deadline.",
                    }
                if time.monotonic() - last_scan >= SCAN_SECONDS:
                    last_scan = time.monotonic()
                    final_total, temporary_total = _scratch_usage(Path(outdir))
                    if final_total > max_bytes or temporary_total > TEMPORARY_MEDIA_LIMIT:
                        terminate_child()
                        code = "size_limit_exceeded" if final_total > max_bytes else "temporary_space_limit_exceeded"
                        progress.write(json.dumps({"stage": code}) + "\n")
                        return {
                            "ok": False, "status": "failed", "platform": platform, "kind": "video",
                            "submitted_url": url, "media_source_verified": False,
                            "post_metadata_verified": False, "error_code": code,
                            "error": (f"Captured media exceeded the {max_bytes // 2**20} MiB limit."
                                      if final_total > max_bytes else
                                      "Temporary download or merge files exceeded the 2 GiB budget."),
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
        self.counters_since = None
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
        finished = []
        for path in sorted(self.job_root.glob("*/job.json")):
            job = json.loads(path.read_text())
            if job["status"] == "running":
                job.update(status="failed", error="capture interrupted by service restart",
                           error_code="service_restart", finished_at=time.time())
                job["outcome"] = _outcome_of(job)
                self.save(job)
            else:
                self._index(job)
            if job.get("finished_at"):
                finished.append(job)
        # /health counts every finished job on disk, in the order they finished, so a restart
        # keeps the counters, the last failure, and the consecutive-failure streak.
        for job in sorted(finished, key=lambda item: item["finished_at"]):
            self._record_outcome(job)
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
            if not job.get("record"):
                record = capture_platforms.record_for(job)
                if record:
                    job["record"] = record  # built on read for a job saved before records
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

    def _hashes_match(self, job):
        """Hash every asset in the job's record. Runs without the service lock.

        True when each asset sits in its job directory with its recorded SHA-256, False when
        an asset changed, and None when the record or a file is missing.
        """
        record = job.get("record") or capture_platforms.record_for(job)
        if not record or not record.get("assets"):
            return None
        root = (self.media_root / job["id"]).resolve()
        for asset in record["assets"]:
            path = Path(str(asset.get("path") or "")).resolve()
            if not asset.get("sha256") or not path.is_file() or not path.is_relative_to(root):
                return None
            if _sha256(path) != asset["sha256"]:
                return False
        return True

    def _mark_changed(self, job_id):
        """Fail a job whose media changed after verification, so it is never pinned or reused."""
        with self.lock:
            job = json.loads((self.directory(job_id) / "job.json").read_text())
            job.update(status="failed", error="captured media checksum changed after verification",
                       error_code="verification_failed")
            self.save(job)

    def pin(self, job_id, reason="active analysis or pending review", owner="legacy"):
        if not isinstance(owner, str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,96}", owner):
            raise ValueError("invalid pin owner")
        job = self.get(job_id)
        if job.get("status") != "complete" or not (job.get("result") or {}).get("ok"):
            raise ValueError("only a verified completed capture can be pinned")
        intact = self._hashes_match(job)  # outside the lock: a 2 GiB hash must not stall other requests
        if intact is False:
            self._mark_changed(job_id)
        with self.lock:
            job = self.get(job_id)
            if not intact or job.get("status") != "complete":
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
        """Count one finished job for /health. Cancellations are neither successes nor failures.

        The count uses the job's saved ``outcome``, which expiry never overwrites. A job saved
        before outcomes existed counts only while its status still says complete or failed.
        """
        outcome = job.get("outcome") or {"status": job.get("status"), "error_code": job.get("error_code")}
        if outcome.get("status") not in {"complete", "failed", "cancelled"}:
            return
        entry = self.stats.setdefault(job.get("platform") or "unknown", {
            "completed": 0, "failed": {}, "last_failure": None, "consecutive_failures": 0})
        if outcome["status"] == "cancelled":
            return
        at = job.get("finished_at") or time.time()
        self.counters_since = min(self.counters_since or at, at)
        if outcome["status"] == "complete":
            entry["completed"] += 1
            entry["consecutive_failures"] = 0
        else:
            code = outcome.get("error_code") or "collector_failed"
            entry["failed"][code] = entry["failed"].get(code, 0) + 1
            entry["last_failure"] = {"code": code, "at": at}
            entry["consecutive_failures"] += 1

    def health(self):
        with self.lock:
            return {"status": "ready", "active_job": self.active, "active_jobs": list(self.running),
                    "queued_jobs": len(self.pending), "worker_running": self.worker_running,
                    "workers": self.workers, "since": self.started_at, "counters_since": self.counters_since,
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
                job["outcome"] = _outcome_of(job)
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

    def _existing_job(self, platform, canonical_id, alias, *, reusable=True):
        """A queued or running job for this post, else (when ``reusable``) a fresh verified one.

        Call with the lock held. A complete job is returned unhashed; the caller hashes it
        outside the lock before reusing it.
        """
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
                return existing
            if (reusable and status == "complete"
                    and time.time() - existing.get("finished_at", 0) < RETENTION_SECONDS):
                result = stamp_result(existing.get("result") or {}, existing)
                try:
                    validate_result(result, self.media_root / existing["id"], existing["url"], platform)
                    self._backfill_checksum(existing)
                except (KeyError, OSError, TypeError, ValueError):
                    continue
                if result.get("ok") is True:
                    return existing
        return None

    def submit(self, url):
        platform = validate_capture_url(url)
        canonical_id = _canonical_identity(url, platform)
        alias = canonical_id if canonical_id.startswith("alias:") else None
        with self.lock:
            self.prune()
            existing = self._existing_job(platform, canonical_id, alias)
            if existing and existing.get("status") in {"running", "queued"}:
                return {**existing, "request_alias": url}
        if existing:
            intact = self._hashes_match(existing)  # outside the lock
            with self.lock:
                current = json.loads((self.directory(existing["id"]) / "job.json").read_text())
                if intact and current.get("status") == "complete":
                    self.save(current)
                    return {**current, "request_alias": url, "reused": True}
            if intact is False:
                self._mark_changed(existing["id"])
        with self.lock:
            # Another request may have queued this post while the media was hashed.
            active = self._existing_job(platform, canonical_id, alias, reusable=False)
            if active:
                return {**active, "request_alias": url}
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
            stamp_result(result, job)
            validate_result(result, outdir, job["url"], job["platform"])
            if result.get("ok") is True:
                files = [result["file"]] if result.get("file") else list(result.get("files") or [])
                hashes = {str(path): _sha256(Path(path)) for path in files}
                if result.get("file"):
                    result["sha256"] = hashes[str(result["file"])]
                    result.setdefault("integrity", {})["sha256"] = result["sha256"]
                result["capture_job"] = job["id"]
                job["record"] = capture_platforms.get(job["platform"]).record(job, result, hashes)
                job["canonical_id"] = job["record"]["canonical_id"]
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
                    job["outcome"] = _outcome_of(job)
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
