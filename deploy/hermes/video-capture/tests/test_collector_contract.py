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

    def test_a_result_that_claims_another_platform_fails_verification(self):
        # Must fail: the job's platform decides the verifier, not the collector's claim.
        job = self.finish(collector({"platform": "tiktok"}))
        self.assertEqual((job["status"], job["error_code"]), ("failed", "verification_failed"))
        self.assertIn("different platform than its job", job["error"])


if __name__ == "__main__":
    unittest.main()
