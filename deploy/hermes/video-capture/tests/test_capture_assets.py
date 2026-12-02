"""Every asset is hashed, pinned, and reused; every platform has a byte limit."""
import dataclasses
import importlib.util
import json
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import capture_platforms  # noqa: E402
import capture_service as service  # noqa: E402

TIKTOK_URL = "https://vt.tiktok.com/ZSsmxvE6n/"
POST = "7714074422688238887"


def carousel_runner(count=3):
    """A collector that writes a verified TikTok carousel into the job directory."""
    def run(url, outdir, progress):
        files, slides = [], []
        for number in range(1, count + 1):
            path = outdir / f"{POST}_{number - 1}.webp"
            path.write_bytes(bytes([number]) * 12_000)
            files.append(str(path))
            slides.append({"slide": number, "file": str(path), "downloaded": True,
                           "source_scheme": "https", "source_host": "p16-sign.tiktokcdn.com",
                           "download_scheme": "https", "download_host": "p19-sign.tiktokcdn-us.com"})
        return {
            "ok": True, "status": "complete", "platform": "tiktok", "kind": "note",
            "url": url, "submitted_url": url, "post_id": POST,
            "final_url": f"https://www.tiktok.com/@creator/photo/{POST}",
            "media_source_verified": True, "post_metadata_verified": True,
            "post_metadata_source": {"scheme": "https", "host": "www.tiktok.com", "port": None,
                                     "path": f"/@creator/photo/{POST}"},
            "source_verification": capture_platforms.TIKTOK_CAROUSEL_SOURCE,
            "expected_count": count, "downloaded_count": count, "missing_slides": [],
            "files": files, "slides": slides,
        }
    return run


class CarouselAssetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.jobs = service.CaptureJobs(self.root / "state", self.root / "media", runner=carousel_runner())

    def finish(self, job_id):
        for _ in range(1000):
            job = self.jobs.get(job_id)
            if job["status"] not in {"queued", "running"}:
                return job
            time.sleep(0.01)
        self.fail("capture did not finish")

    def test_every_slide_is_hashed_and_the_carousel_can_be_pinned_and_reused(self):
        job = self.finish(self.jobs.submit(TIKTOK_URL)["id"])
        self.assertEqual(job["status"], "complete", job.get("error"))
        assets = job["record"]["assets"]
        self.assertEqual(len(assets), 3)
        self.assertEqual(len({asset["sha256"] for asset in assets}), 3)
        self.assertTrue(self.jobs.pin(job["id"], owner="workflow:test")["pinned"])
        again = self.jobs.submit(TIKTOK_URL)
        self.assertEqual((again["id"], again.get("reused")), (job["id"], True))

    def test_hashing_for_pin_and_reuse_leaves_the_service_lock_free(self):
        import threading
        job = self.finish(self.jobs.submit(TIKTOK_URL)["id"])
        real_sha256, free = service._sha256, []

        def watching_sha256(path):
            probe = threading.Thread(target=lambda: free.append(self.jobs.lock.acquire(timeout=1)
                                                                and (self.jobs.lock.release() or True)))
            probe.start()
            probe.join()
            return real_sha256(path)

        with patch.object(service, "_sha256", watching_sha256):
            self.jobs.pin(job["id"], owner="workflow:test")
            self.assertTrue(self.jobs.submit(TIKTOK_URL)["reused"])
        self.assertEqual(len(free), 6)  # three slides hashed for pin, three for reuse
        self.assertTrue(all(free))

    def test_a_changed_slide_blocks_pin_and_reuse(self):
        # Must fail: one altered slide fails the job; it is neither pinned nor reused.
        job = self.finish(self.jobs.submit(TIKTOK_URL)["id"])
        Path(job["record"]["assets"][1]["path"]).write_bytes(b"x" * 12_000)
        with self.assertRaises(ValueError):
            self.jobs.pin(job["id"], owner="workflow:test")
        self.assertEqual(self.jobs.get(job["id"])["error_code"], "verification_failed")
        fresh = self.jobs.submit(TIKTOK_URL)
        self.assertNotEqual(fresh["id"], job["id"])
        self.finish(fresh["id"])  # let the new capture end before the temporary folder goes


class PersistentHealthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def service(self, runner):
        return service.CaptureJobs(self.root / "state", self.root / "media", runner=runner)

    def finish(self, jobs, url):
        job_id = jobs.submit(url)["id"]
        for _ in range(1000):
            if jobs.get(job_id)["status"] not in {"queued", "running"}:
                return job_id
            time.sleep(0.01)
        self.fail("capture did not finish")

    def test_counters_survive_a_restart_and_an_expiry(self):
        outcomes = iter([{"ok": False, "status": "failed", "error_code": "network_error"},
                         {"ok": False, "status": "failed", "error_code": "request_blocked"}])
        jobs = self.service(lambda *a: next(outcomes))
        first = self.finish(jobs, "https://www.douyin.com/video/111")
        self.finish(jobs, "https://www.douyin.com/video/222")
        before = jobs.health()["platforms"]["douyin"]
        # Expiry rewrites status and error_code; the saved outcome keeps the original failure.
        stored = json.loads((self.root / "state" / "jobs" / first / "job.json").read_text())
        stored.update(status="expired", error_code="expired")
        jobs.save(stored)
        after = self.service(lambda *a: {}).health()
        self.assertEqual(after["platforms"]["douyin"], before)
        self.assertEqual(after["platforms"]["douyin"]["failed"], {"transient_network": 1, "blocked_access": 1})
        self.assertEqual(after["platforms"]["douyin"]["consecutive_failures"], 2)
        self.assertIsNotNone(after["counters_since"])

    def test_an_expired_job_saved_before_outcomes_is_not_counted(self):
        # Must fail to count: without a saved outcome, an expired job's original result is unknown.
        jobs = self.service(lambda *a: {})
        jobs.save({"id": "c" * 32, "url": "https://www.douyin.com/video/333", "platform": "douyin",
                   "status": "expired", "error_code": "expired", "finished_at": time.time() - 3600})
        self.assertEqual(self.service(lambda *a: {}).health()["platforms"], {})


class ByteLimitTests(unittest.TestCase):
    def run_with_file(self, size, limit):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        outdir = Path(tmp.name) / "media" / ("f" * 32)
        progress = Path(tmp.name) / "state" / "progress.jsonl"
        outdir.mkdir(parents=True)
        progress.parent.mkdir(parents=True)

        class Child:
            pid, returncode = 126, None

            def __init__(self, output):
                self.output, self.polls = output, 0
                (outdir / "7700306112087723314.mp4").write_bytes(b"\0" * size)
                output.write(json.dumps({"ok": False, "status": "failed", "error": "fixture"}))
                output.flush()

            def poll(self):
                self.polls += 1
                return None if self.polls < 3 else 0

            def wait(self, timeout=None):
                return 0

        real_get = capture_platforms.get
        limited = lambda name: dataclasses.replace(real_get(name), max_bytes=limit)  # noqa: E731
        with patch.object(service.subprocess, "Popen", side_effect=lambda *a, **k: Child(k["stdout"])), \
                patch.object(service.os, "killpg"), patch.object(service.time, "sleep"), \
                patch.object(service.capture_platforms, "get", limited):
            return service.run_capture("https://www.douyin.com/video/7700306112087723314", outdir, progress)

    def test_media_over_the_platform_limit_stops_the_capture(self):
        result = self.run_with_file(size=200, limit=100)
        self.assertEqual((result["platform"], result["error_code"]), ("douyin", "size_limit_exceeded"))

    def test_media_under_the_limit_is_left_alone(self):
        self.assertEqual(self.run_with_file(size=50, limit=100)["error"], "fixture")


class TikTokDeclaredSizeTests(unittest.TestCase):
    def test_a_declared_size_over_the_limit_is_refused_before_reading(self):
        spec = importlib.util.spec_from_file_location("capture_post_sizes", ROOT / "scripts" / "capture-post.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        big = types.SimpleNamespace(headers={"content-length": str(3 * 1024 ** 3)})
        small = types.SimpleNamespace(headers={"content-length": "1000"})
        self.assertTrue(module.declared_too_large(big, 2 * 1024 ** 3))
        self.assertFalse(module.declared_too_large(small, 2 * 1024 ** 3))
        self.assertFalse(module.declared_too_large(types.SimpleNamespace(), 2 * 1024 ** 3))


if __name__ == "__main__":
    unittest.main()
