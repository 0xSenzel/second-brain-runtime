"""Real collector output must pass the service and the Hermes extractor unchanged.

fixtures/douyin-collector-video.json has the exact key set that capture-douyin.py emits
for a video (taken from a live job.json, with neutral values). It has no "platform" or
"submitted_url": the service stamps both from the job.
"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import capture_service as service  # noqa: E402
import extract_video_info as extractor  # noqa: E402

URL = "https://www.douyin.com/video/7700306112087723314"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "douyin-collector-video.json"


def collector(overrides=None):
    """A runner that writes media and returns the recorded Douyin collector shape."""
    def run(url, outdir, progress):
        media = outdir / "7700306112087723314.mp4"
        media.write_bytes(b"\0" * 200_000)
        result = json.loads(FIXTURE.read_text())
        result.update(file=str(media), bytes=media.stat().st_size, **(overrides or {}))
        return result
    return run


class DouyinContractTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.media = Path(tmp.name) / "media"
        self.state = Path(tmp.name) / "state"

    def finish(self, runner):
        jobs = service.CaptureJobs(self.state, self.media, runner=runner)
        job_id = jobs.submit(URL)["id"]
        for _ in range(1000):
            job = jobs.get(job_id)
            if job["status"] not in {"queued", "running"}:
                return job
            time.sleep(0.01)
        self.fail("capture did not finish")

    def test_fixture_has_the_real_collector_shape(self):
        result = json.loads(FIXTURE.read_text())
        self.assertNotIn("platform", result)
        self.assertNotIn("submitted_url", result)

    def test_service_stamps_platform_and_submitted_url_from_the_job(self):
        job = self.finish(collector())
        self.assertEqual(job["status"], "complete", job.get("error"))
        self.assertEqual(job["result"]["platform"], "douyin")
        self.assertEqual(job["result"]["submitted_url"], URL)

    def test_hermes_extractor_accepts_the_stamped_douyin_result(self):
        job = self.finish(collector())

        class Client:
            def __init__(self, base):
                pass

            def wait(self, job_id, request_url=None):
                return job["result"]

            def get(self, job_id):
                return job

        with patch.dict("os.environ", {"VIDEO_CAPTURE_URL": "http://capture.test"}), \
                patch("capture_remote.CaptureClient", Client), \
                patch.object(extractor, "MEDIA_CACHE", self.media):
            captured = extractor._capture_through_service(URL, "douyin", job["id"])
        self.assertEqual((captured["platform"], captured["post_id"]), ("douyin", "7700306112087723314"))

    def test_the_service_stores_a_capture_record(self):
        job = self.finish(collector())
        record = job["record"]
        self.assertEqual((record["schema"], record["platform"], record["kind"]), (1, "douyin", "video"))
        self.assertEqual((record["capture_job"], record["submitted_url"]), (job["id"], URL))
        self.assertEqual(record["canonical_id"], "7700306112087723314")
        self.assertEqual(len(record["assets"]), 1)
        asset = record["assets"][0]
        self.assertEqual((asset["media_type"], asset["bytes"]), ("video", 200_000))
        self.assertEqual(asset["sha256"], job["result"]["sha256"])
        self.assertEqual(record["metadata"]["duration_s"], 10.0)
        self.assertTrue(record["integrity"]["full_decode"])

    def test_a_job_saved_before_records_gets_one_on_read(self):
        job = self.finish(collector())
        jobs = service.CaptureJobs(self.state, self.media, runner=collector())
        stored = json.loads((self.state / "jobs" / job["id"] / "job.json").read_text())
        stored.pop("record")
        jobs.save(stored)
        self.assertEqual(jobs.get(job["id"])["record"]["assets"][0]["sha256"], job["result"]["sha256"])

    def test_a_different_post_than_requested_fails_verification(self):
        # Must fail: the platform verifier binds the result to the requested post ID.
        other = "https://www.douyin.com/video/1111111111111111111"
        job = self.finish(collector({"post_id": "1111111111111111111", "final_url": other}))
        self.assertEqual((job["status"], job["error_code"]), ("failed", "verification_failed"))

    def test_a_result_that_claims_another_platform_fails_verification(self):
        # Must fail: the job's platform decides the verifier, not the collector's claim.
        job = self.finish(collector({"platform": "tiktok"}))
        self.assertEqual((job["status"], job["error_code"]), ("failed", "verification_failed"))
        self.assertIn("different platform than its job", job["error"])


if __name__ == "__main__":
    unittest.main()
