"""Resume durable video jobs and prune decided or aged owned artifacts."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import threading
import time
import urllib.request

from inbox import Inbox, atomic_json, home_path, load_workflow
from retention import prune_owned


# Shared capture error codes (scripts/capture_errors.py). Strings, so this file needs no import.
RECAPTURE_CODES = {"service_restart", "not_found", "expired"}
LEGACY_RESTART_ERROR = "capture interrupted by service restart"  # records from a service without codes
ALERT_AFTER_FAILURES = 3
NEUTRAL_CODES = {"unsupported", "cancelled"}  # not a sign the capture path is unhealthy
TERMINAL_STATES = {"completed", "partial", "blocked", "failed"}

_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>)\]]+")
_SECRET = re.compile(r"(?i)\b(cookie|set-cookie|authorization|token|signature|sessionid|secret|api[_-]?key)"
                     r"\s*[:=]\s*[^\s;,]+")


def sanitize_error(text, limit=300) -> str:
    """Error text for status files: no URL queries or fragments, no cookie or token values."""
    value = _URL.sub(lambda m: m.group(0).split("?", 1)[0].split("#", 1)[0], str(text or ""))
    value = _SECRET.sub(lambda m: m.group(1) + "=[redacted]", value)
    value = " ".join(value.split())
    return value[: limit - 1] + "…" if len(value) > limit else value


def workflow_outcomes(items):
    """Per-platform workflow outcome counts and alerts for the heartbeat.

    A capture failure is a failed or blocked item that never captured media. A platform
    with ALERT_AFTER_FAILURES or more of them in a row (newest first) is listed in alerts.
    """
    platforms, terminal = {}, {}
    for item in items:
        name = item.get("platform") or "unknown"
        entry = platforms.setdefault(name, {"completed": 0, "partial": 0, "blocked": 0, "failed": 0,
                                            "in_progress": 0, "by_error_code": {}})
        state = item.get("state")
        entry[state if state in TERMINAL_STATES else "in_progress"] += 1
        if state in {"blocked", "failed"}:
            code = item.get("error_code") or "unknown"
            entry["by_error_code"][code] = entry["by_error_code"].get(code, 0) + 1
        if state in TERMINAL_STATES and item.get("error_code") not in NEUTRAL_CODES:
            terminal.setdefault(name, []).append(item)
    alerts = []
    for name, finished in terminal.items():
        finished.sort(key=lambda item: item.get("finished_at") or item.get("updated_at") or 0, reverse=True)
        streak = []
        for item in finished:
            if item.get("state") in {"blocked", "failed"} and not item.get("captured_at"):
                streak.append(item)
            else:
                break
        if len(streak) >= ALERT_AFTER_FAILURES:
            alerts.append({"platform": name, "consecutive_capture_failures": len(streak),
                           "last_error_code": streak[0].get("error_code") or "unknown",
                           "last_failure_at": streak[0].get("finished_at") or streak[0].get("updated_at")})
    return platforms, alerts


def _job_not_found_error():
    """The capture client's 404 type; an older client without it matches nothing."""
    try:
        from capture_remote import CaptureJobNotFound
    except ImportError:
        return ()
    return CaptureJobNotFound


class CaptureResumeBackend:
    """Reconnect interrupted capture jobs without retrying access blocks or cancellations.

    A saved capture_job_id always names a capture-service job. The status lookup only
    decides whether that job's state was lost; it never replaces the capture's own error.
    """
    def __init__(self, backend, client=None):
        self.backend, self.client = backend, client

    def capture_state(self, item):
        if not item.get("capture_job_id"):
            return None
        if self.client is None:
            from capture_remote import CaptureClient
            self.client = CaptureClient(os.environ["VIDEO_CAPTURE_URL"])
        try:
            return self.client.get(item["capture_job_id"])
        except _job_not_found_error():
            # No service record: the service lost its state, or the ID was never a service job.
            return {"status": "missing", "error_code": "not_found"}

    @staticmethod
    def needs_recapture(state):
        """True when the service lost this job's state. Decided by status and error_code."""
        if not state:
            return False
        if state.get("status") in {"expired", "missing"}:
            return True
        if state.get("status") != "failed":
            return False
        if state.get("error_code"):
            return state["error_code"] in RECAPTURE_CODES
        return state.get("error") == LEGACY_RESTART_ERROR  # uncoded record from an older service

    def capture(self, item, save):
        if self.needs_recapture(self.capture_state(item)):
            attempts = int(item.get("restart_recaptures", 0))
            if attempts >= 3:
                raise RuntimeError("Capture restart recovery limit reached; inspect the saved job before retrying")
            save(previous_capture_job_ids=item.get("previous_capture_job_ids", []) + [item["capture_job_id"]],
                 capture_job_id=None, restart_recaptures=attempts + 1)
        try:
            return self.backend.capture(item, save)
        except RuntimeError as error:
            try:
                lost = self.needs_recapture(self.capture_state(item))
            except Exception:
                lost = False
            if lost:
                raise TimeoutError("Capture service lost the job; reconnect using the existing work item") from error
            raise error

    def process(self, item):
        return self.backend.process(item)


def capture_ready():
    base = os.environ.get("VIDEO_CAPTURE_URL", "").rstrip("/")
    if not base:
        return False
    try:
        with urllib.request.urlopen(base + "/health", timeout=5) as response:
            return json.load(response).get("status") == "ready"
    except (OSError, ValueError):
        return False


class BatchRunner:
    """Runs workflow batches on one background thread so the loop keeps intake and heartbeat going.

    A batch can hold a one-hour capture plus analysis. At most one batch runs at a time; a
    failure is recorded in worker-error.json like a loop failure.
    """

    def __init__(self, store):
        self.store = store
        self.thread = None

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def _run(self, workflow, backend):
        try:
            workflow.run_pending(backend, limit=2)
        except Exception as exc:
            detail = sanitize_error(str(exc))
            atomic_json(self.store.root / "worker-error.json", {"at": time.time(), "error_type": type(exc).__name__,
                                                                 "error": detail, "where": "batch"})
            print(f"durable-video batch failed: {type(exc).__name__}" + (f": {detail}" if detail else ""), flush=True)

    def start(self, workflow, backend, *, wait=False) -> bool:
        """Start a batch unless one is running. ``wait`` runs it to the end (one-shot mode)."""
        if self.running:
            return False
        self.thread = threading.Thread(target=self._run, args=(workflow, backend), daemon=True, name="workflow-batch")
        self.thread.start()
        if wait:
            self.thread.join()
        return True

    def stop(self, timeout=50):
        """Give a running batch time to reach a durable state before the process exits."""
        if self.running:
            self.thread.join(timeout)


def run(home: Path, vault: Path, *, once=False, dry_run=False):
    store = Inbox(home)
    module, workflow = load_workflow(home)
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    with (store.root / "runner.lock").open("a") as instance:
        try:
            fcntl.flock(instance, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("durable video worker is already running") from None
        daemon = None
        batches = BatchRunner(store)
        next_prune = 0.0
        while not stop.is_set():
            try:
                atomic_json(store.root / "heartbeat.json", {"at": time.time(), "pid": os.getpid(),
                            "owns_workflow_worker": daemon is not None})
                if not dry_run:
                    store.submit_pending(workflow)
                if daemon is None:
                    daemon = (workflow.root / "daemon.lock").open("a")
                    try:
                        fcntl.flock(daemon, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        daemon.close()
                        daemon = None
                if daemon is not None and not dry_run and not batches.running and capture_ready():
                    batches.start(workflow, CaptureResumeBackend(module.Runtime()), wait=once)
                if not dry_run:
                    store.inventory(workflow)
                request = store.root / "maintenance-request.json"
                if dry_run or time.monotonic() >= next_prune or request.exists():
                    report = prune_owned(home, vault, store.jobs(), retention_seconds=7 * 86400, dry_run=dry_run)
                    atomic_json(store.root / "last-prune.json", {"at": time.time(), **report})
                    request.unlink(missing_ok=True)
                    next_prune = time.monotonic() + 3600
                beat = {"at": time.time(), "pid": os.getpid(),
                        "owns_workflow_worker": daemon is not None, "batch_running": batches.running,
                        "requests": len(store.requests()),
                        "jobs": len(store.jobs())}
                try:
                    beat["outcomes"], beat["alerts"] = workflow_outcomes(workflow.items())
                except Exception as exc:
                    beat.update(outcomes={}, alerts=[], outcomes_error=sanitize_error(f"{type(exc).__name__}: {exc}"))
                atomic_json(store.root / "heartbeat.json", beat)
            except Exception as exc:
                detail = sanitize_error(str(exc))
                atomic_json(store.root / "worker-error.json", {"at": time.time(), "error_type": type(exc).__name__,
                                                               "error": detail})
                print(f"durable-video worker cycle failed: {type(exc).__name__}" + (f": {detail}" if detail else ""),
                      flush=True)
            if once:
                break
            stop.wait(5)
        batches.stop()
        if daemon is not None:
            daemon.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path)
    parser.add_argument("--vault", type=Path, default=Path("/vault"))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run(args.home or home_path(), args.vault, once=args.once, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
