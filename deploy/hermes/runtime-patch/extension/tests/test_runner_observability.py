"""Heartbeat outcomes and alerts, sanitized worker errors, and code-based capture recovery."""
import json
import time
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runner
from runner import CaptureResumeBackend, sanitize_error, workflow_outcomes


def item(platform, state, *, code=None, at=0, captured=False):
    return {"platform": platform, "state": state, "error_code": code, "finished_at": at,
            "captured_at": 1 if captured else None}


class OutcomeTests(unittest.TestCase):
    def test_three_consecutive_capture_failures_raise_an_alert(self):
        items = [item("tiktok", "failed", code="transient_network", at=n) for n in (1, 2, 3)]
        platforms, alerts = workflow_outcomes(items)
        self.assertEqual(platforms["tiktok"]["failed"], 3)
        self.assertEqual(platforms["tiktok"]["by_error_code"], {"transient_network": 3})
        self.assertEqual([(a["platform"], a["consecutive_capture_failures"], a["last_error_code"]) for a in alerts],
                         [("tiktok", 3, "transient_network")])

    def test_two_failures_do_not_alert(self):
        items = [item("tiktok", "failed", code="timeout", at=n) for n in (1, 2)]
        self.assertEqual(workflow_outcomes(items)[1], [])

    def test_a_success_between_failures_breaks_the_streak(self):
        items = [item("douyin", "failed", at=1), item("douyin", "failed", at=2),
                 item("douyin", "completed", at=3, captured=True),
                 item("douyin", "failed", at=4), item("douyin", "blocked", code="blocked_access", at=5)]
        self.assertEqual(workflow_outcomes(items)[1], [])

    def test_failures_after_a_successful_capture_are_not_capture_failures(self):
        items = [item("youtube", "failed", at=n, captured=True) for n in (1, 2, 3)]
        self.assertEqual(workflow_outcomes(items)[1], [])

    def test_unsupported_urls_and_cancellations_are_neutral(self):
        items = [item("tiktok", "failed", code="timeout", at=1), item("tiktok", "failed", code="timeout", at=2),
                 item("tiktok", "blocked", code="unsupported", at=3), item("tiktok", "failed", code="timeout", at=4)]
        self.assertEqual(workflow_outcomes(items)[1][0]["consecutive_capture_failures"], 3)

    def test_platforms_are_counted_separately_and_in_progress_items_are_listed(self):
        items = [item("tiktok", "failed", code="timeout", at=n) for n in (1, 2, 3)]
        items += [item("douyin", "completed", at=4, captured=True), item("douyin", "queued"),
                  item("douyin", "processing")]
        platforms, alerts = workflow_outcomes(items)
        self.assertEqual([a["platform"] for a in alerts], ["tiktok"])
        self.assertEqual((platforms["douyin"]["completed"], platforms["douyin"]["in_progress"]), (1, 2))


class SanitizeTests(unittest.TestCase):
    def test_query_cookie_and_token_are_removed(self):
        safe = sanitize_error("GET https://cdn.example.com/a.mp4?sig=SECRET#x failed; Cookie: sid=abc123")
        self.assertNotIn("SECRET", safe)
        self.assertNotIn("abc123", safe)
        self.assertIn("https://cdn.example.com/a.mp4", safe)

    def test_plain_message_is_kept_and_long_message_is_bounded(self):
        self.assertEqual(sanitize_error("video workflow changed"), "video workflow changed")
        self.assertLessEqual(len(sanitize_error("y" * 2000)), 300)


class RunLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.work = self.home / "work"
        self.work.mkdir()

    def workflow(self, items):
        return SimpleNamespace(root=self.work, items=lambda: items)

    def run_once(self, workflow, prune=lambda *a, **k: {}):
        with patch.object(runner, "load_workflow", lambda home: (SimpleNamespace(), workflow)), \
             patch.object(runner, "capture_ready", lambda: False), \
             patch.object(runner, "prune_owned", prune):
            runner.run(self.home, self.home / "vault", once=True, dry_run=True)
        return self.home / "durable-video"

    def test_heartbeat_includes_outcomes_and_alerts(self):
        items = [item("tiktok", "failed", code="transient_network", at=n) for n in (1, 2, 3)]
        state = self.run_once(self.workflow(items))
        beat = json.loads((state / "heartbeat.json").read_text())
        self.assertEqual(beat["outcomes"]["tiktok"]["failed"], 3)
        self.assertEqual(beat["alerts"][0]["platform"], "tiktok")
        self.assertFalse((state / "worker-error.json").exists())

    def test_worker_error_records_a_sanitized_message(self):
        def boom(*args, **kwargs):
            raise RuntimeError("fetch https://cdn.example.com/x?sig=SECRET failed")
        state = self.run_once(self.workflow([]), prune=boom)
        error = json.loads((state / "worker-error.json").read_text())
        self.assertEqual(error["error_type"], "RuntimeError")
        self.assertIn("fetch https://cdn.example.com/x failed", error["error"])
        self.assertNotIn("SECRET", error["error"])

    def test_a_broken_item_file_does_not_stop_the_heartbeat(self):
        def items():
            raise ValueError("bad item.json")
        state = self.run_once(SimpleNamespace(root=self.work, items=items))
        beat = json.loads((state / "heartbeat.json").read_text())
        self.assertEqual((beat["outcomes"], beat["alerts"]), ({}, []))
        self.assertIn("bad item.json", beat["outcomes_error"])


class BatchRunnerTests(unittest.TestCase):
    def setUp(self):
        import tempfile, threading, types
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = types.SimpleNamespace(root=Path(tmp.name))
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def slow_workflow(self):
        release = self.release

        class Workflow:
            calls = 0

            def run_pending(self, backend, limit=2):
                Workflow.calls += 1
                release.wait(5)
        return Workflow()

    def test_a_long_batch_does_not_block_the_loop_and_never_overlaps(self):
        batches = runner.BatchRunner(self.store)
        workflow = self.slow_workflow()
        started = time.monotonic()
        self.assertTrue(batches.start(workflow, object()))
        self.assertLess(time.monotonic() - started, 1)  # the loop goes on to heartbeat and intake
        self.assertTrue(batches.running)
        # Must fail: a second batch never starts while one runs.
        self.assertFalse(batches.start(workflow, object()))
        self.release.set()
        batches.stop(timeout=5)
        self.assertFalse(batches.running)
        self.assertEqual(type(workflow).calls, 1)

    def test_a_failed_batch_is_recorded_like_a_loop_failure(self):
        class Broken:
            def run_pending(self, backend, limit=2):
                raise RuntimeError("fetch https://cdn.example.com/x?token=secret failed")
        batches = runner.BatchRunner(self.store)
        with patch("builtins.print"):
            batches.start(Broken(), object(), wait=True)
        error = json.loads((self.store.root / "worker-error.json").read_text())
        self.assertEqual((error["where"], error["error_type"]), ("batch", "RuntimeError"))
        self.assertNotIn("secret", error["error"])


class RecaptureCodeTests(unittest.TestCase):
    def test_codes_decide_recapture(self):
        needs = CaptureResumeBackend.needs_recapture
        for state in ({"status": "failed", "error_code": "service_restart"},
                      {"status": "failed", "error_code": "not_found"},
                      {"status": "failed", "error_code": "expired"},
                      {"status": "expired", "error_code": "expired"},
                      {"status": "missing", "error_code": "not_found"}):
            with self.subTest(state=state):
                self.assertTrue(needs(state))

    def test_other_failures_never_recapture_even_if_the_text_says_restart(self):
        needs = CaptureResumeBackend.needs_recapture
        for state in ({"status": "failed", "error_code": "blocked_access", "error": "capture interrupted by service restart"},
                      {"status": "failed", "error_code": "timeout"},
                      {"status": "failed", "error_code": "collector_failed"},
                      {"status": "cancelled", "error_code": "cancelled"},
                      {"status": "complete"}, {"status": "running"}, None):
            with self.subTest(state=state):
                self.assertFalse(needs(state))

    def test_uncoded_restart_record_from_an_older_service_still_recaptures(self):
        self.assertTrue(CaptureResumeBackend.needs_recapture(
            {"status": "failed", "error": "capture interrupted by service restart"}))
        self.assertFalse(CaptureResumeBackend.needs_recapture({"status": "failed", "error": "captcha"}))

    def test_job_not_found_maps_to_not_found_code(self):
        class NotFound(RuntimeError):
            pass

        def missing(identifier):
            raise NotFound("capture job not found")
        wrapper = CaptureResumeBackend(SimpleNamespace(), SimpleNamespace(get=missing))
        with patch.dict(sys.modules, {"capture_remote": SimpleNamespace(CaptureJobNotFound=NotFound)}):
            state = wrapper.capture_state({"capture_job_id": "x"})
        self.assertEqual((state["status"], state["error_code"]), ("missing", "not_found"))


if __name__ == "__main__":
    unittest.main()
