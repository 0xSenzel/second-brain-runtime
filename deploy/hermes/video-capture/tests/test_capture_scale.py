"""Job index, persisted queue, bounded concurrency, and long polling."""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import capture_remote
import capture_service as service
from capture_index import JobIndex

DOUYIN = "https://www.douyin.com/video/%d"
TIKTOK = "https://www.tiktok.com/@a/video/%d"
FAIL = {"ok": False, "status": "failed", "error": "fixture"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def jobs(self, runner=lambda *a: dict(FAIL), **kwargs):
        jobs = service.CaptureJobs(self.root / "state", self.root / "media", runner=runner, **kwargs)

        def drain():  # let in-flight jobs finish before the temporary directory goes away
            for _ in range(500):
                if not jobs.running and not jobs.pending:
                    return
                time.sleep(0.01)
        self.addCleanup(drain)
        return jobs

    def done(self, jobs, job_id):
        for _ in range(1000):
            state = jobs.get(job_id)
            if state["status"] not in {"queued", "running"}:
                return state
            time.sleep(0.01)
        self.fail("job did not finish")


class IndexTests(Base):
    def test_submit_and_prune_do_not_glob_job_files(self):
        jobs = self.jobs()
        first = jobs.submit(DOUYIN % 1)
        self.done(jobs, first["id"])
        with patch.object(service.Path, "glob", side_effect=AssertionError("globbed")):
            jobs.prune()
            again = jobs.submit(DOUYIN % 1)  # failed job: a new job, found via the index
            other = jobs.submit(DOUYIN % 2)
        self.assertNotEqual(again["id"], first["id"])
        self.assertNotEqual(other["id"], again["id"])

    def test_active_duplicate_is_reused_through_the_index(self):
        release = threading.Event()
        jobs = self.jobs(lambda *a: release.wait(2) and dict(FAIL))
        first = jobs.submit(DOUYIN % 1)
        self.assertEqual(jobs.submit(DOUYIN % 1)["id"], first["id"])
        # Must not match: a different post ID, and the same ID on another platform.
        self.assertNotEqual(jobs.submit(DOUYIN % 2)["id"], first["id"])
        release.set()

    def test_short_link_alias_matches_only_its_own_alias(self):
        release = threading.Event()
        jobs = self.jobs(lambda *a: release.wait(2) and dict(FAIL))
        first = jobs.submit("https://vm.tiktok.com/ZMabc/")
        self.assertEqual(jobs.submit("https://vm.tiktok.com/ZMabc/")["id"], first["id"])
        self.assertNotEqual(jobs.submit("https://vm.tiktok.com/ZMxyz/")["id"], first["id"])
        release.set()

    def test_index_is_rebuilt_from_job_files_when_missing(self):
        jobs = self.jobs()
        first = jobs.submit(DOUYIN % 1)
        self.done(jobs, first["id"])
        jobs.index.close()
        (self.root / "state" / "jobs.sqlite3").unlink()
        reopened = self.jobs()
        self.assertEqual(reopened.index.count(), 1)
        self.assertEqual(reopened.get(first["id"])["status"], "failed")

    def test_corrupt_index_file_is_replaced(self):
        (self.root / "state").mkdir()
        (self.root / "state" / "jobs.sqlite3").write_bytes(b"this is not a database" * 100)
        jobs = self.jobs()
        job = jobs.submit(DOUYIN % 1)
        self.assertEqual(self.done(jobs, job["id"])["status"], "failed")

    def test_legacy_job_without_canonical_id_is_indexed_by_its_url(self):
        job_dir = self.root / "state" / "jobs" / ("a" * 32)
        job_dir.mkdir(parents=True)
        (job_dir / "job.json").write_text(json.dumps({
            "id": "a" * 32, "status": "queued", "url": DOUYIN % 7, "platform": "douyin", "created_at": 1.0}))
        jobs = self.jobs(lambda *a: time.sleep(0.3) or dict(FAIL))
        self.assertEqual(jobs.submit(DOUYIN % 7)["id"], "a" * 32)

    def test_index_unit(self):
        index = JobIndex(self.root / "i.sqlite3")
        index.upsert({"id": "1" * 32, "platform": "tiktok", "canonical_id": "9", "status": "queued", "created_at": 2.0})
        index.upsert({"id": "2" * 32, "platform": "tiktok", "canonical_id": "8", "status": "queued", "created_at": 1.0,
                      "submitted_aliases": ["alias:vm.tiktok.com/x"]})
        index.upsert({"id": "3" * 32, "platform": "tiktok", "canonical_id": "7", "status": "failed",
                      "finished_at": 5.0})
        index.upsert({"id": "4" * 32, "platform": "tiktok", "canonical_id": "6", "status": "complete",
                      "finished_at": 5.0, "pinned": True})
        self.assertEqual(index.queued(), [("2" * 32, "tiktok"), ("1" * 32, "tiktok")])
        self.assertEqual(index.candidates("tiktok", "9"), ["1" * 32])
        self.assertEqual(index.candidates("tiktok", "x", "alias:vm.tiktok.com/x"), ["2" * 32])
        self.assertEqual(index.candidates("douyin", "9"), [])
        self.assertEqual(index.expirable(10.0), ["3" * 32])   # the pinned job never expires
        self.assertEqual(index.expirable(1.0), [])


class QueueTests(Base):
    def test_queued_jobs_resume_in_submission_order_after_restart(self):
        block = threading.Event()
        jobs = self.jobs(lambda *a: block.wait(5) and dict(FAIL))
        ids = [jobs.submit(DOUYIN % n)["id"] for n in range(1, 5)]
        order = []
        block.set()
        for job_id in ids:
            self.done(jobs, job_id)
        # Simulate a restart with three jobs still queued.
        state = self.root / "state" / "jobs"
        for offset, job_id in enumerate(reversed(ids[1:])):
            path = state / job_id / "job.json"
            job = json.loads(path.read_text())
            job.update(status="queued", created_at=100.0 - offset, finished_at=None)
            job.pop("error", None)
            path.write_text(json.dumps(job))
            shutil.rmtree(self.root / "media" / job_id, ignore_errors=True)

        def runner(url, *args):
            order.append(url)
            return dict(FAIL)

        reopened = self.jobs(runner)
        for job_id in ids[1:]:
            self.done(reopened, job_id)
        self.assertEqual(order, [DOUYIN % n for n in (2, 3, 4)])

    def test_running_job_at_restart_fails_and_is_not_requeued(self):
        job_dir = self.root / "state" / "jobs" / ("b" * 32)
        job_dir.mkdir(parents=True)
        (job_dir / "job.json").write_text(json.dumps({"id": "b" * 32, "status": "running", "url": DOUYIN % 1,
                                                       "platform": "douyin", "created_at": 1.0}))
        jobs = self.jobs(lambda *a: self.fail("an interrupted job must not rerun"))
        self.assertEqual(jobs.pending, [])
        self.assertEqual(jobs.get("b" * 32)["error_code"], "service_restart")

    def test_queue_limit_still_applies(self):
        release = threading.Event()
        with patch.object(service, "MAX_PENDING_JOBS", 2):
            jobs = self.jobs(lambda *a: release.wait(5) and dict(FAIL))
            jobs.submit(DOUYIN % 1)           # running
            jobs.submit(DOUYIN % 2)           # queued 1
            jobs.submit(DOUYIN % 3)           # queued 2
            with self.assertRaises(service.CaptureBusy):
                jobs.submit(DOUYIN % 4)
        release.set()


class ConcurrencyTests(Base):
    def measure(self, urls, **kwargs):
        lock = threading.Lock()
        state = {"now": 0, "peak": 0}
        release = threading.Event()

        def runner(*args):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            release.wait(0.3)
            with lock:
                state["now"] -= 1
            return dict(FAIL)

        jobs = self.jobs(runner, **kwargs)
        ids = [jobs.submit(url)["id"] for url in urls]
        time.sleep(0.15)
        release.set()
        for job_id in ids:
            self.done(jobs, job_id)
        return state["peak"]

    def test_default_is_one_worker_even_across_platforms(self):
        self.assertEqual(self.measure([DOUYIN % 1, TIKTOK % 2]), 1)

    def test_two_workers_run_different_platforms_in_parallel(self):
        self.assertEqual(self.measure([DOUYIN % 1, TIKTOK % 2], workers=2), 2)

    def test_two_workers_never_run_one_platform_twice(self):
        self.assertEqual(self.measure([DOUYIN % 1, DOUYIN % 2, DOUYIN % 3], workers=2), 1)

    def test_worker_count_comes_from_the_environment_and_is_bounded(self):
        cases = {None: 1, "": 1, "abc": 1, "0": 1, "-3": 1, "2": 2, "99": 8}
        for value, expected in cases.items():
            with self.subTest(value=value):
                env = {k: v for k, v in os.environ.items() if k != "CAPTURE_WORKERS"}
                if value is not None:
                    env["CAPTURE_WORKERS"] = value
                with patch.dict(os.environ, env, clear=True):
                    self.assertEqual(service.CaptureJobs._worker_count(None), expected)

    def test_a_waiting_platform_does_not_block_another_platform_behind_it(self):
        release = threading.Event()
        started = []

        def runner(url, *args):
            started.append(url)
            release.wait(2)
            return dict(FAIL)

        jobs = self.jobs(runner, workers=2)
        jobs.submit(DOUYIN % 1)
        jobs.submit(DOUYIN % 2)      # queued: douyin is busy
        third = jobs.submit(TIKTOK % 3)
        time.sleep(0.2)
        self.assertIn(TIKTOK % 3, started)
        self.assertEqual(jobs.get(third["id"])["status"], "running")
        release.set()


class LongPollTests(Base):
    def test_wait_for_returns_when_the_job_finishes(self):
        release = threading.Event()
        jobs = self.jobs(lambda *a: release.wait(5) and dict(FAIL))
        job = jobs.submit(DOUYIN % 1)
        threading.Timer(0.2, release.set).start()
        started = time.monotonic()
        state = jobs.wait_for(job["id"], 10)
        self.assertEqual(state["status"], "failed")
        self.assertLess(time.monotonic() - started, 3)

    def test_wait_for_returns_the_running_job_at_the_timeout(self):
        release = threading.Event()
        jobs = self.jobs(lambda *a: release.wait(5) and dict(FAIL))
        job = jobs.submit(DOUYIN % 1)
        started = time.monotonic()
        state = jobs.wait_for(job["id"], 0.3)
        self.assertIn(state["status"], {"queued", "running"})
        self.assertGreaterEqual(time.monotonic() - started, 0.25)
        release.set()

    def test_wait_is_capped_by_the_service_limit(self):
        release = threading.Event()
        jobs = self.jobs(lambda *a: release.wait(5) and dict(FAIL))
        job = jobs.submit(DOUYIN % 1)
        self.assertEqual(service.MAX_LONG_POLL_SECONDS, 30)
        with patch.object(service, "MAX_LONG_POLL_SECONDS", 0.3):
            started = time.monotonic()
            self.assertEqual(jobs.wait_for(job["id"], 9999)["status"], "running")
            self.assertLess(time.monotonic() - started, 2)
        release.set()

    def serve(self, jobs):
        try:
            server = service.make_server(jobs, host="127.0.0.1", port=0)
        except PermissionError:
            self.skipTest("the local sandbox blocks loopback listeners")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return capture_remote.CaptureClient(f"http://127.0.0.1:{server.server_port}")

    def test_http_long_poll_and_malformed_wait(self):
        release = threading.Event()
        jobs = self.jobs(lambda *a: release.wait(5) and dict(FAIL))
        client = self.serve(jobs)
        job = client.submit(DOUYIN % 1)
        threading.Timer(0.2, release.set).start()
        started = time.monotonic()
        self.assertEqual(client.get(job["id"], wait=10)["status"], "failed")
        self.assertLess(time.monotonic() - started, 4)
        with self.assertRaisesRegex(RuntimeError, "wait"):
            client.request("GET", f"/jobs/{job['id']}?wait=soon")
        with self.assertRaises(capture_remote.CaptureJobNotFound):
            client.get("f" * 32, wait=1)

    def test_client_wait_uses_long_polling(self):
        release = threading.Event()
        jobs = self.jobs(lambda *a: release.wait(5) and dict(FAIL))
        client = self.serve(jobs)
        job = client.submit(DOUYIN % 1)
        calls = []
        original = client.get
        client.get = lambda job_id, wait=None: calls.append(wait) or original(job_id, wait=wait)
        threading.Timer(0.2, release.set).start()
        result = client.wait(job["id"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(calls[0], capture_remote.LONG_POLL_SECONDS)

    def test_client_falls_back_to_polling_on_an_older_service(self):
        client = capture_remote.CaptureClient("http://127.0.0.1:9")
        statuses = iter(["running", "complete"])
        calls = []

        def get(job_id, wait=None):
            calls.append(wait)
            if wait:  # an old service reads "<id>?wait=N" as a malformed ID
                raise capture_remote.CaptureJobNotFound("capture job not found")
            return {"status": next(statuses), "url": "u", "result": {"ok": True, "status": "complete"}}

        client.get = get
        with patch.object(capture_remote.time, "sleep"):
            result = client.wait("a" * 32)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(calls, [capture_remote.LONG_POLL_SECONDS, None, None])
        self.assertFalse(client.long_poll)

    def test_a_missing_job_is_still_an_error_when_polling_also_fails(self):
        client = capture_remote.CaptureClient("http://127.0.0.1:9")

        def get(job_id, wait=None):
            raise capture_remote.CaptureJobNotFound("capture job not found")

        client.get = get
        with self.assertRaises(capture_remote.CaptureJobNotFound):
            client.wait("a" * 32)


if __name__ == "__main__":
    unittest.main()
