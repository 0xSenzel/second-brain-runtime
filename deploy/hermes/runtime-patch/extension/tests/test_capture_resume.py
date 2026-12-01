"""Capture service replacement preserves the durable work item and safe retry boundaries."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runner import CaptureResumeBackend


class CaptureResumeTests(unittest.TestCase):
    def invoke(self, state, *, attempts=0):
        item = {"id": "stable-work-item", "capture_job_id": "old-capture", "restart_recaptures": attempts}
        received = []
        backend = SimpleNamespace(capture=lambda current, save: received.append(dict(current)) or {"ok": True})
        wrapper = CaptureResumeBackend(backend, SimpleNamespace(get=lambda identifier: state))
        result = wrapper.capture(item, lambda **fields: item.update(fields))
        return item, received, result

    def test_restart_reuses_work_item_with_new_capture_identity(self):
        item, received, result = self.invoke({"status": "failed", "error_code": "service_restart",
                                              "error": "capture interrupted by service restart"})
        self.assertEqual(item["id"], "stable-work-item")
        self.assertIsNone(item["capture_job_id"])
        self.assertEqual(item["previous_capture_job_ids"], ["old-capture"])
        self.assertEqual(item["restart_recaptures"], 1)
        self.assertTrue(result["ok"])

    def test_restart_record_without_a_code_from_an_older_service_is_still_recaptured(self):
        item, _, _ = self.invoke({"status": "failed", "error": "capture interrupted by service restart"})
        self.assertIsNone(item["capture_job_id"])

    def test_expired_unretained_capture_can_be_reacquired(self):
        item, _, _ = self.invoke({"status": "expired"})
        self.assertIsNone(item["capture_job_id"])

    def test_access_failures_and_cancellations_are_not_reset(self):
        for state in ({"status": "failed", "error_code": "blocked_access", "error": "captcha"},
                      {"status": "failed", "error": "captcha"},
                      {"status": "cancelled", "error_code": "cancelled"}, {"status": "complete"}):
            with self.subTest(state=state):
                item, _, _ = self.invoke(state)
                self.assertEqual(item["capture_job_id"], "old-capture")
                self.assertEqual(item["restart_recaptures"], 0)

    def test_repeated_restart_limit_stops_without_another_capture(self):
        with self.assertRaisesRegex(RuntimeError, "limit"):
            self.invoke({"status": "failed", "error_code": "service_restart"}, attempts=3)

    def test_restart_during_capture_queues_reconnect(self):
        states = iter([{"status": "running"}, {"status": "failed", "error_code": "service_restart"}])
        def fail(*args):
            raise RuntimeError("capture failed")
        wrapper = CaptureResumeBackend(SimpleNamespace(capture=fail), SimpleNamespace(get=lambda identifier: next(states)))
        with self.assertRaises(TimeoutError):
            wrapper.capture({"capture_job_id": "old-capture"}, lambda **fields: None)

    def test_capture_error_survives_a_failed_status_lookup(self):
        # Regression: a TikTok item saved a local ID, the lookup returned "capture job not
        # found", and that message replaced the real capture failure.
        def fail(*args):
            raise RuntimeError("Executable doesn't exist at chrome-headless-shell")
        def lookup(identifier):
            raise RuntimeError("capture service unreachable")
        calls = []
        def get(identifier):
            calls.append(identifier)
            return {"status": "running"} if len(calls) == 1 else lookup(identifier)
        wrapper = CaptureResumeBackend(SimpleNamespace(capture=fail), SimpleNamespace(get=get))
        with self.assertRaisesRegex(RuntimeError, "chrome-headless-shell"):
            wrapper.capture({"capture_job_id": "old-capture"}, lambda **fields: None)

    def test_missing_service_job_is_recaptured_with_a_new_identity(self):
        class CaptureJobNotFound(RuntimeError):  # stands in for the client's not_found error
            pass
        stub = SimpleNamespace(CaptureJobNotFound=CaptureJobNotFound)
        def missing(identifier):
            raise CaptureJobNotFound("capture job not found")
        received = []
        item = {"id": "stable-work-item", "capture_job_id": "local-only-id"}
        wrapper = CaptureResumeBackend(SimpleNamespace(capture=lambda current, save: received.append(dict(current)) or {"ok": True}),
                                       SimpleNamespace(get=missing))
        with patch.dict(sys.modules, {"capture_remote": stub}):
            result = wrapper.capture(item, lambda **fields: item.update(fields))
        self.assertTrue(result["ok"])
        self.assertIsNone(received[0]["capture_job_id"])
        self.assertEqual(item["previous_capture_job_ids"], ["local-only-id"])
        self.assertEqual(item["restart_recaptures"], 1)

    def test_other_lookup_errors_do_not_reset_the_saved_job(self):
        def broken(identifier):
            raise RuntimeError("capture request failed")
        with patch.dict(sys.modules, {"capture_remote": SimpleNamespace(CaptureJobNotFound=LookupError)}):
            wrapper = CaptureResumeBackend(SimpleNamespace(capture=lambda current, save: {"ok": True}),
                                           SimpleNamespace(get=broken))
            with self.assertRaisesRegex(RuntimeError, "capture request failed"):
                wrapper.capture({"capture_job_id": "old-capture"}, lambda **fields: None)


if __name__ == "__main__":
    unittest.main()
