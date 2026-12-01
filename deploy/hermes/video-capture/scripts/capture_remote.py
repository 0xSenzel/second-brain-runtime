#!/opt/hermes/.venv/bin/python
"""Hermes adapter for the separate capture service; uses only the standard library."""
from __future__ import annotations

import argparse
from http.client import HTTPException
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from capture_errors import CODES, CaptureError
from runtime_paths import MEDIA_CACHE


LONG_POLL_SECONDS = 25  # the service caps a long poll at 30 seconds


class CaptureTrackingInterrupted(CaptureError, TimeoutError):
    """The service job may still be running; reconnect with its saved ID.

    Code ``tracking_interrupted``. It stays a TimeoutError because callers catch that.
    """

    def __init__(self, message=""):
        super().__init__("tracking_interrupted", message)


class CaptureJobNotFound(CaptureError):
    """The service has no record of this job ID; it was never created or its state was lost.

    Code ``not_found``.
    """

    def __init__(self, message=""):
        super().__init__("not_found", message)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class CaptureClient:
    def __init__(self, base_url):
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("invalid capture service address")
        self.base_url = base_url.rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def request(self, method, path, body=None, timeout=15):
        request = urllib.request.Request(
            self.base_url + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json"},
        )
        try:
            with self.opener.open(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                message = json.load(exc).get("error", "capture request failed")
            except (ValueError, AttributeError):
                message = "capture request failed"
            if exc.code == 404 and path.startswith("/jobs/"):
                raise CaptureJobNotFound(message) from None
            if method == "POST" and path == "/jobs" and exc.code in (400, 409):
                # 409: queue full or low disk, so retry later. 400: the service rejects the URL.
                raise CaptureError("service_busy" if exc.code == 409 else "unsupported", message) from None
            raise RuntimeError(message) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, HTTPException) as exc:
            raise CaptureTrackingInterrupted("capture service tracking interrupted: " + str(exc)) from exc

    def submit(self, url, platform=None):
        body = {"url": url}
        if platform:
            body["platform"] = platform
        return self.request("POST", "/jobs", body)

    def get(self, job_id, wait=None):
        """Fetch a job. With wait=<seconds>, the service holds the request until the job finishes."""
        import re
        if not re.fullmatch(r"[0-9a-f]{32}", job_id):
            raise ValueError("invalid capture job ID")
        if wait:
            return self.request("GET", f"/jobs/{job_id}?wait={int(wait)}", timeout=int(wait) + 15)
        return self.request("GET", "/jobs/" + job_id)

    def cancel(self, job_id):
        import re
        if not re.fullmatch(r"[0-9a-f]{32}", job_id):
            raise ValueError("invalid capture job ID")
        return self.request("POST", "/jobs/" + job_id + "/cancel", {})

    def pin(self, job_id, reason="active analysis or pending review", owner="legacy"):
        import re
        if not re.fullmatch(r"[0-9a-f]{32}", job_id):
            raise ValueError("invalid capture job ID")
        return self.request("POST", "/jobs/" + job_id + "/pin", {"reason": reason, "owner": owner})

    def unpin(self, job_id, owner):
        import re
        if not re.fullmatch(r"[0-9a-f]{32}", job_id):
            raise ValueError("invalid capture job ID")
        return self.request("POST", "/jobs/" + job_id + "/unpin", {"owner": owner})

    def wait(self, job_id, request_url=None):
        deadline = time.monotonic() + 3660
        previous = None
        long_poll = getattr(self, "long_poll", True)
        while time.monotonic() < deadline:
            started = time.monotonic()
            if long_poll:
                try:
                    job = self.get(job_id, wait=LONG_POLL_SECONDS)
                except CaptureJobNotFound:
                    # An older service reads "<id>?wait=N" as a malformed ID. If the plain
                    # lookup works, the job exists and only long polling is missing.
                    job = self.get(job_id)
                    long_poll = self.long_poll = False
            else:
                job = self.get(job_id)
            stage = job.get("progress")
            if stage and stage != previous:
                print(json.dumps({"capture_job": job_id, **stage}), file=sys.stderr, flush=True)
                previous = stage
            if job["status"] not in {"running", "queued"}:
                code = job.get("error_code")
                if job["status"] == "expired":
                    raise CaptureError(code if code in CODES else "expired", job.get("error") or "capture expired")
                result = job.get("result") or {
                    "ok": False, "status": "failed", "media_source_verified": False,
                    "error": job.get("error", "capture failed"), "capture_job": job_id,
                }
                if job["status"] in {"failed", "cancelled"} and code in CODES:
                    # Keep the collector's own code for diagnosis; decisions use the shared one.
                    own = result.get("error_code")
                    result = {**result, "error_code": code,
                              **({"collector_error_code": own} if own and own != code else {})}
                if request_url and request_url != job.get("url"):
                    result = {**result, "requested_url": request_url, "capture_reused": True}
                return result
            if not long_poll or time.monotonic() - started < 0.5:
                time.sleep(1 if long_poll else 2)  # polling, or a service that ignored wait
        raise CaptureTrackingInterrupted(f"capture is still running; reconnect with --wait {job_id}")


def check_output(result, outdir):
    for filename in ([result["file"]] if result.get("file") else result.get("files", [])):
        path = Path(filename).resolve()
        if not path.is_relative_to(Path(outdir).resolve()) or not path.is_file():
            raise ValueError("capture output is missing or outside the shared video directory")
    return result


def main(argv=None, *, expected_platform=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", nargs="?")
    parser.add_argument("outdir", nargs="?", default=str(MEDIA_CACHE))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--status", metavar="JOB_ID")
    group.add_argument("--wait", metavar="JOB_ID")
    group.add_argument("--cancel", metavar="JOB_ID")
    args = parser.parse_args(argv)
    job_id = None
    try:
        base_url = os.environ.get("VIDEO_CAPTURE_URL")
        if not base_url:
            raise RuntimeError("VIDEO_CAPTURE_URL is not configured; start the separate capture service")
        client = CaptureClient(base_url)
        if args.status:
            result = client.get(args.status)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.cancel:
            result = client.cancel(args.cancel)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get("status") == "cancelled" else 1
        if args.wait:
            job_id = args.wait
        else:
            if not args.url:
                parser.error(f"provide a {expected_platform or 'Douyin'} URL or a capture job ID")
            if expected_platform == "youtube":
                from youtube_urls import parse_youtube_url
                parse_youtube_url(args.url)
            job = client.submit(args.url, platform=expected_platform)
            job_id = job["id"]
            print(json.dumps({"capture_job": job_id, "status": job["status"]}), file=sys.stderr, flush=True)
        result = check_output(client.wait(job_id, request_url=args.url), args.outdir)
        result["capture_job"] = job_id
    except (OSError, ValueError, RuntimeError) as exc:
        result = {"ok": False, "status": "failed", "media_source_verified": False,
                  "error": str(exc), "capture_job": job_id}
        if isinstance(exc, CaptureError):
            result["error_code"] = exc.code
        if job_id and isinstance(exc, CaptureTrackingInterrupted):
            result.update(status="queued")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
