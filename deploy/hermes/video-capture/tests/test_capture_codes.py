"""Typed capture errors: classification, safe messages, service job codes, and the client."""
import errno
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import capture_classify as classify
import capture_remote
import capture_service as service
from capture_errors import CODES, CaptureError

URL = "https://www.douyin.com/video/7700306112087723314"
TIKTOK = "https://www.tiktok.com/@a/video/456"


class SanitizeTests(unittest.TestCase):
    def test_url_queries_fragments_and_credentials_are_removed(self):
        text = "GET https://user:pw@cdn.example.com/v/a.mp4?sig=SECRET&exp=1#frag failed"
        safe = classify.sanitize_message(text)
        self.assertEqual(safe, "GET https://cdn.example.com/v/a.mp4 failed")

    def test_cookie_and_token_values_are_redacted(self):
        safe = classify.sanitize_message("Cookie: sessionid=abc123; msToken=zzz Authorization: Bearer eyJ.abc.def")
        for secret in ("abc123", "zzz", "eyJ.abc.def"):
            self.assertNotIn(secret, safe)

    def test_plain_text_is_unchanged_and_long_text_is_bounded(self):
        self.assertEqual(classify.sanitize_message("capture process exited with status 1"),
                         "capture process exited with status 1")
        self.assertLessEqual(len(classify.sanitize_message("x" * 5000)), classify.MESSAGE_LIMIT)


class MappingTests(unittest.TestCase):
    def code(self, exc):
        return classify.classify_exception(exc)[0]

    def test_exception_mapping_table(self):
        table = [
            (ValueError("capture did not verify matched post metadata"), "verification_failed"),
            (socket.gaierror(-2, "Name or service not known"), "transient_network"),
            (ConnectionResetError("reset"), "transient_network"),
            (urllib.error.URLError("unreachable"), "transient_network"),
            (TimeoutError("socket timed out"), "transient_network"),
            (subprocess.TimeoutExpired("capture", 3600), "timeout"),
            (CaptureError("timeout", "deadline"), "timeout"),
            (CaptureError("size_limit", "too big"), "size_limit"),
            (OSError(errno.ENOSPC, "No space left on device"), "insufficient_space"),
            (json.JSONDecodeError("bad", "{", 0), "collector_failed"),
            (RuntimeError("capture process exited with status 1"), "collector_failed"),
            (KeyError("file"), "collector_failed"),
            (FileNotFoundError("missing"), "collector_failed"),
        ]
        for exc, expected in table:
            with self.subTest(exc=repr(exc)):
                self.assertEqual(self.code(exc), expected)
                self.assertIn(expected, CODES)

    def test_a_validation_error_is_not_a_network_error_and_the_reverse(self):
        # Must fail: ValueError never becomes transient_network, gaierror never verification_failed.
        self.assertNotEqual(self.code(ValueError("dns")), "transient_network")
        self.assertNotEqual(self.code(socket.gaierror("x")), "verification_failed")

    def test_exception_message_is_safe(self):
        _, message = classify.classify_exception(RuntimeError("fetch https://cdn/x.mp4?sig=SECRET failed"))
        self.assertNotIn("SECRET", message)
        self.assertIn("RuntimeError", message)

    def test_collector_code_table(self):
        table = {"request_blocked": "blocked_access", "access_required": "blocked_access",
                 "rate_limited": "blocked_access", "network_policy_blocked": "blocked_access",
                 "size_limit_exceeded": "size_limit", "temporary_space_limit_exceeded": "size_limit",
                 "douyin_hydration_timeout": "timeout", "network_error": "transient_network",
                 "unsupported_format": "unsupported", "video_id_mismatch": "verification_failed",
                 "decode_failed": "verification_failed", "capture_failed": "collector_failed",
                 "cancelled": "cancelled", "insufficient_space": "insufficient_space"}
        for collector, expected in table.items():
            with self.subTest(collector=collector):
                self.assertEqual(classify.normalize_collector_code(collector), expected)
        # Must fail closed: unknown or missing codes are never retryable or blocked.
        self.assertEqual(classify.normalize_collector_code("something_new"), "collector_failed")
        self.assertEqual(classify.normalize_collector_code(None), "collector_failed")

    def test_every_mapped_code_is_a_shared_code(self):
        self.assertTrue(set(classify.COLLECTOR_CODES.values()) <= set(CODES))

    def test_stored_failure_code_covers_records_saved_before_codes(self):
        self.assertEqual(classify.stored_failure_code({"status": "failed", "error": "capture interrupted by service restart"}),
                         "service_restart")
        self.assertEqual(classify.stored_failure_code({"status": "expired"}), "expired")
        self.assertEqual(classify.stored_failure_code({"status": "failed", "result": {"error_code": "request_blocked"}}),
                         "blocked_access")
        self.assertIsNone(classify.stored_failure_code({"status": "complete"}))


class ServiceJobCodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def jobs(self, runner):
        return service.CaptureJobs(self.root / "state", self.root / "media", runner=runner)

    def finish(self, jobs, url=URL):
        job = jobs.submit(url)
        for _ in range(1000):
            state = jobs.get(job["id"])
            if state["status"] not in {"queued", "running"}:
                return state
            time.sleep(0.01)
        self.fail("job did not finish")

    def test_collector_result_code_is_normalized_and_the_raw_code_stays_in_result(self):
        done = self.finish(self.jobs(lambda *a: {"ok": False, "status": "failed", "error_code": "request_blocked",
                                                 "error": "blocked https://x.com/a?token=SECRET"}))
        self.assertEqual(done["error_code"], "blocked_access")
        self.assertEqual(done["result"]["error_code"], "request_blocked")
        self.assertNotIn("SECRET", done["error"])

    def test_result_without_a_code_is_collector_failed(self):
        done = self.finish(self.jobs(lambda *a: {"ok": False, "status": "failed", "error": "no metadata"}))
        self.assertEqual(done["error_code"], "collector_failed")
        self.assertEqual(done["result"]["error"], "no metadata")

    def test_size_limit_result(self):
        done = self.finish(self.jobs(lambda *a: {"ok": False, "status": "failed", "error_code": "size_limit_exceeded"}))
        self.assertEqual(done["error_code"], "size_limit")

    def test_runner_exceptions_get_codes_and_safe_messages(self):
        cases = [(ValueError("bad id https://v.com/x?sig=SECRET"), "verification_failed"),
                 (socket.gaierror(-2, "Name or service not known"), "transient_network"),
                 (CaptureError("timeout", "capture process exceeded its one-hour worker deadline"), "timeout"),
                 (RuntimeError("boom"), "collector_failed")]
        for exc, expected in cases:
            with self.subTest(exc=repr(exc)):
                def runner(*args, exc=exc):
                    raise exc
                with tempfile.TemporaryDirectory() as temp:
                    jobs = service.CaptureJobs(Path(temp) / "s", Path(temp) / "m", runner=runner)
                    done = self.finish(jobs)
                self.assertEqual((done["status"], done["error_code"]), ("failed", expected))
                self.assertNotIn("SECRET", done["error"])
                self.assertTrue(done["error"])

    def test_restart_marks_running_job_service_restart(self):
        job_dir = self.root / "state" / "jobs" / ("a" * 32)
        job_dir.mkdir(parents=True)
        (job_dir / "job.json").write_text(json.dumps({"id": "a" * 32, "status": "running", "url": URL,
                                                       "created_at": time.time()}))
        job = self.jobs(lambda *a: {}).get("a" * 32)
        self.assertEqual((job["status"], job["error_code"]), ("failed", "service_restart"))
        self.assertEqual(job["error"], "capture interrupted by service restart")

    def test_prune_marks_expired(self):
        jobs = self.jobs(lambda *a: {})
        jobs.save({"id": "b" * 32, "url": URL, "status": "failed", "finished_at": time.time() - 7 * 3600})
        jobs.prune()
        self.assertEqual(jobs.get("b" * 32)["error_code"], "expired")

    def test_a_job_that_is_not_old_enough_is_not_expired(self):
        jobs = self.jobs(lambda *a: {})
        jobs.save({"id": "c" * 32, "url": URL, "status": "failed", "error_code": "collector_failed",
                   "finished_at": time.time() - 60})
        jobs.prune()
        self.assertEqual(jobs.get("c" * 32)["status"], "failed")

    def test_cancel_codes(self):
        started, release = threading.Event(), threading.Event()

        def runner(url, outdir, progress, cancel_event=None):
            started.set()
            cancel_event.wait(5)
            return {"ok": False, "status": "cancelled", "error_code": "cancelled", "error": "cancelled"}

        jobs = self.jobs(runner)
        active = jobs.submit(URL)
        self.assertTrue(started.wait(1))
        queued = jobs.submit("https://www.douyin.com/video/222")
        self.assertEqual(jobs.cancel(queued["id"])["error_code"], "cancelled")
        self.assertEqual(jobs.cancel(active["id"])["error_code"], "cancelled")

    def test_insufficient_space_code(self):
        # Space disappears between submit and start of the second job.
        held = threading.Event()
        jobs = self.jobs(lambda *a: held.wait(2) and {"ok": False, "status": "failed"})
        jobs.submit(URL)
        second = jobs.submit("https://www.douyin.com/video/222")
        with patch.object(service.shutil, "disk_usage", return_value=type("U", (), {"free": 0})()):
            held.set()
            state = self.wait_for(jobs, second["id"])
        self.assertEqual(state["error_code"], "insufficient_space")

    def wait_for(self, jobs, job_id):
        for _ in range(1000):
            state = jobs.get(job_id)
            if state["status"] not in {"queued", "running"}:
                return state
            time.sleep(0.01)
        self.fail("job did not finish")

    def test_successful_job_has_no_error_code(self):
        # Must pass through: no code on a job that did not fail.
        saved = {"id": "d" * 32, "url": URL, "status": "complete"}
        jobs = self.jobs(lambda *a: {})
        jobs.save(saved)
        self.assertNotIn("error_code", jobs.get("d" * 32))

    def test_health_counts_outcomes_per_platform(self):
        results = iter([{"ok": False, "status": "failed", "error_code": "request_blocked"},
                        {"ok": False, "status": "failed", "error_code": "network_error"}])
        jobs = self.jobs(lambda *a: next(results))
        self.finish(jobs)
        self.finish(jobs, "https://www.douyin.com/video/222")
        health = jobs.health()
        entry = health["platforms"]["douyin"]
        self.assertEqual(entry["completed"], 0)
        self.assertEqual(entry["failed"], {"blocked_access": 1, "transient_network": 1})
        self.assertEqual(entry["consecutive_failures"], 2)
        self.assertEqual(entry["last_failure"]["code"], "transient_network")
        self.assertEqual(health["status"], "ready")
        self.assertFalse(health["worker_running"])

    def test_cancellation_does_not_count_as_failure_or_reset_nothing(self):
        jobs = self.jobs(lambda *a: {"ok": False, "status": "cancelled"})
        self.finish(jobs)
        self.assertEqual(jobs.health()["platforms"]["douyin"]["consecutive_failures"], 0)


class ClientCodeTests(unittest.TestCase):
    def test_exceptions_carry_codes_and_keep_their_base_classes(self):
        interrupted = capture_remote.CaptureTrackingInterrupted("lost")
        self.assertIsInstance(interrupted, TimeoutError)
        self.assertIsInstance(interrupted, CaptureError)
        self.assertEqual(interrupted.code, "tracking_interrupted")
        missing = capture_remote.CaptureJobNotFound("gone")
        self.assertIsInstance(missing, RuntimeError)
        self.assertEqual(missing.code, "not_found")
        # Must fail: a missing job is not a TimeoutError, so TimeoutError handlers skip it.
        self.assertNotIsInstance(missing, TimeoutError)

    def refused(self, status, path, method="POST"):
        """Make one client request fail with the service's HTTP error status."""
        import io
        client = capture_remote.CaptureClient("http://127.0.0.1:9")
        body = io.BytesIO(json.dumps({"error": "refused by the service"}).encode())

        def open_(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, status, "refused", {}, body)

        client.opener = type("Opener", (), {"open": staticmethod(open_)})()
        return lambda: client.request(method, path, {"url": URL} if method == "POST" else None)

    def test_a_busy_service_raises_a_retryable_code_on_submit(self):
        with self.assertRaises(CaptureError) as caught:
            self.refused(409, "/jobs")()
        self.assertEqual(caught.exception.code, "service_busy")
        self.assertTrue(caught.exception.retryable)
        self.assertIsInstance(caught.exception, RuntimeError)  # existing handlers still catch it

    def test_a_rejected_submit_is_unsupported(self):
        with self.assertRaises(CaptureError) as caught:
            self.refused(400, "/jobs")()
        self.assertEqual(caught.exception.code, "unsupported")

    def test_a_cancel_conflict_is_not_a_busy_queue(self):
        # Must fail: 409 from /cancel means the worker did not stop, not that the queue is full.
        with self.assertRaises(RuntimeError) as caught:
            self.refused(409, "/jobs/" + "a" * 32 + "/cancel")()
        self.assertNotEqual(getattr(caught.exception, "code", None), "service_busy")

    def fake(self, jobs):
        client = capture_remote.CaptureClient("http://127.0.0.1:9")
        queue = iter(jobs)
        client.get = lambda job_id, wait=None: next(queue)
        return client

    def test_failed_job_surfaces_its_code_in_the_result(self):
        client = self.fake([{"status": "failed", "error_code": "blocked_access", "error": "blocked", "url": URL,
                             "result": {"ok": False, "status": "failed", "error_code": "request_blocked"}}])
        result = client.wait("a" * 32)
        self.assertEqual(result["error_code"], "blocked_access")
        self.assertEqual(result["collector_error_code"], "request_blocked")

    def test_expired_job_raises_a_coded_error(self):
        client = self.fake([{"status": "expired", "error_code": "expired", "error": "scratch media expired"}])
        with self.assertRaises(CaptureError) as caught:
            client.wait("a" * 32)
        self.assertEqual(caught.exception.code, "expired")

    def test_complete_job_result_is_not_given_an_error_code(self):
        client = self.fake([{"status": "complete", "url": URL, "result": {"ok": True, "status": "complete"}}])
        self.assertNotIn("error_code", client.wait("a" * 32))

    def test_cli_output_includes_error_code(self):
        import io
        from contextlib import redirect_stdout
        client = self.fake([{"status": "failed", "error_code": "transient_network", "error": "dns", "url": URL,
                             "result": None}])
        out = io.StringIO()
        with patch.dict("os.environ", {"VIDEO_CAPTURE_URL": "http://127.0.0.1:9"}), \
             patch.object(capture_remote, "CaptureClient", lambda base: client), \
             patch.object(client, "submit", lambda url, platform=None: {"id": "a" * 32, "status": "queued"}), \
             redirect_stdout(out):
            code = capture_remote.main([URL, "/tmp"], expected_platform="douyin")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["error_code"], "transient_network")

    def test_cli_reports_a_lost_connection_as_tracking_interrupted(self):
        import io
        from contextlib import redirect_stdout
        client = self.fake([])
        client.get = lambda job_id, wait=None: (_ for _ in ()).throw(capture_remote.CaptureTrackingInterrupted("lost"))
        out = io.StringIO()
        with patch.dict("os.environ", {"VIDEO_CAPTURE_URL": "http://127.0.0.1:9"}), \
             patch.object(capture_remote, "CaptureClient", lambda base: client), \
             redirect_stdout(out):
            capture_remote.main(["--wait", "a" * 32])
        printed = json.loads(out.getvalue())
        self.assertEqual((printed["status"], printed["error_code"]), ("queued", "tracking_interrupted"))


if __name__ == "__main__":
    unittest.main()
