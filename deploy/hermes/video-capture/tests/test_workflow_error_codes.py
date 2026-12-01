"""The workflow decides blocked, requeue, or failed from the capture error code."""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import social_video_workflow as swf
from capture_errors import CODES, CaptureError, is_retryable
from social_video_workflow import Workflow

URL = "https://www.tiktok.com/@a/video/456"


class Failing:
    """Backend whose capture raises the given exception; counts calls."""
    def __init__(self, exc):
        self.exc, self.calls = exc, 0

    def capture(self, item, save):
        self.calls += 1
        save(capture_job_id="job-" + str(self.calls))
        raise self.exc

    def process(self, item):
        raise AssertionError("never reached")


class WorkflowCodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workflow = Workflow(Path(self.tmp.name))
        self.item = self.workflow.submit([URL])[0]

    def run_once(self, exc):
        backend = Failing(exc)
        self.workflow.run_pending(backend)
        return self.workflow.status(self.item["id"]), backend

    def test_blocked_access_code_blocks_without_any_keyword(self):
        saved, _ = self.run_once(CaptureError("blocked_access", "The site refused the request"))
        self.assertEqual((saved["state"], saved["error_code"]), ("blocked", "blocked_access"))

    def test_keywords_in_a_coded_failure_do_not_block(self):
        # Must fail the old way: the word "login" in a coded message is only text.
        saved, _ = self.run_once(CaptureError("collector_failed", "worker login to the proxy failed"))
        self.assertEqual((saved["state"], saved["error_code"]), ("failed", "collector_failed"))

    def test_non_retryable_codes_fail_once(self):
        for code in ("timeout", "verification_failed", "unsupported", "size_limit", "insufficient_space",
                     "cancelled", "collector_failed"):
            with self.subTest(code=code):
                workflow = Workflow(tempfile.mkdtemp(dir=self.tmp.name))
                item = workflow.submit([URL])[0]
                backend = Failing(CaptureError(code, "x"))
                workflow.run_pending(backend)
                saved = workflow.status(item["id"])
                workflow.run_pending(backend)
                self.assertEqual((saved["state"], saved["error_code"], backend.calls), ("failed", code, 1))
                self.assertFalse(is_retryable(code))

    def test_retryable_code_requeues_with_backoff_and_waits_for_retry_at(self):
        now = [1000.0]
        with patch.object(swf.time, "time", lambda: now[0]):
            saved, backend = self.run_once(CaptureError("transient_network", "dns"))
            self.assertEqual((saved["state"], saved["error_code"], saved["retry_count"]), ("queued", "transient_network", 1))
            self.assertEqual(saved["retry_at"], 1030.0)
            self.workflow.run_pending(backend)           # still backing off: not called again
            self.assertEqual(backend.calls, 1)
            now[0] = 1031.0
            self.workflow.run_pending(backend)
            saved = self.workflow.status(self.item["id"])
            self.assertEqual((backend.calls, saved["retry_count"], saved["retry_at"]), (2, 2, 1031.0 + 60))

    def test_backoff_doubles_and_is_capped(self):
        self.assertEqual([swf.backoff_seconds(n) for n in (1, 2, 3, 4, 5, 6, 7, 8, 9)],
                         [30, 60, 120, 240, 480, 960, 1800, 1800, 1800])

    def test_item_fails_after_the_attempt_limit(self):
        now = [0.0]
        backend = Failing(CaptureError("service_restart", "restarted"))
        with patch.object(swf.time, "time", lambda: now[0]):
            for _ in range(swf.MAX_RETRYABLE_ATTEMPTS):
                now[0] += 10_000
                self.workflow.run_pending(backend)
            saved = self.workflow.status(self.item["id"])
            self.workflow.run_pending(backend)
        self.assertEqual(backend.calls, swf.MAX_RETRYABLE_ATTEMPTS)
        self.assertEqual((saved["state"], saved["error_code"]), ("failed", "service_restart"))
        self.assertIn("Gave up", saved["error"])
        self.assertIsNotNone(saved["finished_at"])

    def test_every_retryable_code_requeues(self):
        retryable = [code for code, flag in CODES.items() if flag]
        self.assertTrue(retryable)
        for code in retryable:
            with self.subTest(code=code):
                workflow = Workflow(tempfile.mkdtemp(dir=self.tmp.name))
                item = workflow.submit([URL])[0]
                workflow.run_pending(Failing(CaptureError(code, "x")))
                self.assertEqual(workflow.status(item["id"])["state"], "queued")

    def test_timeouts_without_a_code_are_tracking_interruptions(self):
        saved, _ = self.run_once(TimeoutError("status request timed out"))
        self.assertEqual((saved["state"], saved["error_code"]), ("queued", "tracking_interrupted"))
        self.assertIn("Tracking interrupted", saved["error"])

    def test_legacy_uncoded_errors_use_the_string_fallback(self):
        saved, _ = self.run_once(RuntimeError("captcha requires user action"))
        self.assertEqual((saved["state"], saved["error_code"]), ("blocked", "blocked_access"))
        workflow = Workflow(tempfile.mkdtemp(dir=self.tmp.name))
        item = workflow.submit([URL])[0]
        workflow.run_pending(Failing(RuntimeError("Executable doesn't exist")))
        self.assertEqual(workflow.status(item["id"])["state"], "failed")
        self.assertEqual(workflow.status(item["id"])["error_code"], "collector_failed")

    def test_manual_retry_clears_the_backoff(self):
        self.run_once(CaptureError("transient_network", "dns"))
        self.workflow.retry(self.item["id"])
        saved = self.workflow.status(self.item["id"])
        self.assertEqual((saved["retry_count"], saved["retry_at"], saved["error_code"]), (0, None, None))

    def test_unsupported_url_is_blocked_with_a_code(self):
        item = self.workflow.submit(["https://example.org/video/123"])[0]
        self.assertEqual((item["state"], item["error_code"]), ("blocked", "unsupported"))

    def test_old_items_without_new_fields_still_process(self):
        saved = self.workflow.status(self.item["id"])
        for field in ("error_code", "retry_count", "retry_at"):
            saved.pop(field, None)
        swf.write_json(self.workflow.directory(saved["id"]) / "item.json", saved)
        result, _ = self.run_once(CaptureError("transient_network", "dns"))
        self.assertEqual(result["retry_count"], 1)


class RuntimeCodeTests(unittest.TestCase):
    def failing(self, job):
        def get(job_id):
            if isinstance(job, Exception):
                raise job
            return job
        return SimpleNamespace(get=get)

    def test_failed_job_code_replaces_a_plain_error(self):
        original = RuntimeError("capture failed")
        coded = swf.Runtime.coded_failure(
            self.failing({"status": "failed", "error_code": "transient_network", "error": "dns"}), "id", original)
        self.assertIsInstance(coded, CaptureError)
        self.assertEqual(coded.code, "transient_network")
        self.assertIs(coded.__cause__, original)

    def test_a_full_capture_queue_requeues_the_item_with_backoff(self):
        import capture_remote

        class Busy:
            def __init__(self, base):
                pass

            def submit(self, url, platform=None):
                raise CaptureError("service_busy", "capture queue is full; retry after a job completes")

        workflow = Workflow(Path(tempfile.mkdtemp()))
        item = workflow.submit([URL])[0]
        runtime = swf.Runtime.__new__(swf.Runtime)
        with patch.dict("os.environ", {"VIDEO_CAPTURE_URL": "http://capture.test"}), \
                patch.object(capture_remote, "CaptureClient", Busy):
            saved = workflow.process_item(item["id"], runtime)
        self.assertEqual((saved["state"], saved["error_code"]), ("queued", "service_busy"))
        self.assertIsNotNone(saved["retry_at"])

    def test_the_original_error_survives_a_failed_lookup_or_a_job_without_a_code(self):
        original = RuntimeError("Executable doesn't exist")
        for job in (RuntimeError("service unreachable"),
                    {"status": "complete"},
                    {"status": "running"},
                    {"status": "failed", "error_code": "not-a-code"}):
            with self.subTest(job=job):
                self.assertIs(swf.Runtime.coded_failure(self.failing(job), "id", original), original)


if __name__ == "__main__":
    unittest.main()
