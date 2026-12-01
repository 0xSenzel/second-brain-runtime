"""TikTok captures use the capture service job, never a local browser or a local job ID."""
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import capture_remote  # noqa: E402
import extract_video_info as extractor  # noqa: E402

URL = "https://vt.tiktok.com/ZSsmxvE6n/"
POST = "7714074422688238887"
JOB = "b" * 32


class TikTokServiceCaptureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.outdir = Path(temp.name) / "cache" / "videos"
        self.media = self.outdir / JOB / f"{POST}.mp4"
        self.media.parent.mkdir(parents=True)
        self.media.write_bytes(b"\0\0\0\x18ftypmp42" + b"x" * 200_000)
        self.digest = hashlib.sha256(self.media.read_bytes()).hexdigest()
        self.result = {
            "ok": True, "status": "complete", "platform": "tiktok", "kind": "video",
            "url": URL, "submitted_url": URL, "post_id": POST,
            "final_url": f"https://www.tiktok.com/@creator/video/{POST}",
            "media_source_verified": True, "post_metadata_verified": True,
            "post_metadata_source": {"scheme": "https", "host": "www.tiktok.com", "port": None,
                                     "path": f"/@creator/video/{POST}"},
            "source_verification": "matched-tiktok-post-id-post-metadata-media-field",
            "media_source_field": "playAddr", "media_source_scheme": "https",
            "media_source_host": "v16-webapp.tiktok.com", "media_download_scheme": "https",
            "media_download_host": "v16-webapp-prime.tiktokcdn.com",
            "file": str(self.media), "bytes": self.media.stat().st_size,
            "sha256": self.digest, "capture_job": JOB,
        }
        self.job = {"id": JOB, "url": URL, "platform": "tiktok", "canonical_id": POST,
                    "submitted_aliases": ["alias:vt.tiktok.com/ZSsmxvE6n/"]}
        patcher = patch.object(extractor, "BASE", self.outdir.parent.parent / "scripts")
        patcher.start()
        self.addCleanup(patcher.stop)
        cache = patch.object(extractor, "MEDIA_CACHE", self.outdir)
        cache.start()
        self.addCleanup(cache.stop)
        (self.outdir.parent.parent / "scripts").mkdir()
        os.environ.setdefault("VIDEO_CAPTURE_URL", "http://capture.invalid:8080")

    def capture(self, result=None, job=None, job_id=JOB):
        calls = []

        def submit(client, url, platform=None):
            calls.append(("submit", url, platform))
            return {"id": JOB, "status": "queued"}

        def wait(client, waited_id, request_url=None):
            calls.append(("wait", waited_id, request_url))
            return dict(result or self.result)

        with patch.object(capture_remote.CaptureClient, "submit", submit), \
                patch.object(capture_remote.CaptureClient, "wait", wait), \
                patch.object(capture_remote.CaptureClient, "get", lambda client, waited_id: {
                    "status": "complete", "result": dict(result or self.result), **(job or self.job)}):
            return extractor._capture_social_url(URL, capture_job_id=job_id), calls

    def test_tiktok_waits_on_the_saved_service_job_in_process(self):
        capture, calls = self.capture()
        self.assertEqual(calls, [("wait", JOB, URL)])
        # TikTok is not decoded at capture; Hermes decodes the full file before analysis.
        self.assertEqual(capture["integrity"], {"full_decode": False, "bytes": self.media.stat().st_size,
                                                "sha256": self.digest})
        self.assertEqual(capture["media_source"]["download_host"], "v16-webapp-prime.tiktokcdn.com")
        self.assertEqual(capture["capture_job"], JOB)

    def test_tiktok_without_a_job_submits_then_waits(self):
        _, calls = self.capture(job_id=None)
        self.assertEqual(calls, [("submit", URL, "tiktok"), ("wait", JOB, URL)])

    def test_job_for_another_platform_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "does not belong"):
            self.capture(job={**self.job, "platform": "douyin"})

    def test_job_for_another_post_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "does not belong"):
            self.capture(job={**self.job, "url": "https://www.tiktok.com/@x/video/1", "canonical_id": "1",
                              "submitted_aliases": []})

    def test_media_outside_the_job_directory_is_rejected(self):
        stray = self.outdir / f"{POST}.mp4"
        stray.write_bytes(self.media.read_bytes())
        with self.assertRaisesRegex(RuntimeError, "job directory"):
            self.capture(result={**self.result, "file": str(stray)})

    def test_media_changed_after_service_hash_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "changed"):
            self.capture(result={**self.result, "sha256": "0" * 64})

    def test_missing_service_hash_is_rejected(self):
        without = {key: value for key, value in self.result.items() if key != "sha256"}
        with self.assertRaisesRegex(RuntimeError, "changed"):
            self.capture(result=without)

    def test_service_failure_is_reported_with_its_code(self):
        failed = {"ok": False, "status": "failed", "error": "blocked", "error_code": "blocked_access"}
        with self.assertRaisesRegex(RuntimeError, "blocked_access: blocked"):
            self.capture(result=failed)

    def test_tracking_interruption_stays_interruption(self):
        def wait(client, waited_id, request_url=None):
            raise capture_remote.CaptureTrackingInterrupted("lost")

        with patch.object(capture_remote.CaptureClient, "wait", wait), \
                self.assertRaises(capture_remote.CaptureTrackingInterrupted):
            extractor._capture_social_url(URL, capture_job_id=JOB)

    def test_carousel_result_is_not_a_video(self):
        carousel = {key: value for key, value in self.result.items() if key != "file"}
        with self.assertRaisesRegex(RuntimeError, "only videos"):
            self.capture(result={**carousel, "kind": "note", "files": ["a"]})

    def test_the_source_comes_from_the_capture_record(self):
        source, _ = self.capture()
        self.assertEqual((source["platform"], source["kind"], source["source_type"]), ("tiktok", "video", "social_url"))
        self.assertEqual((source["post_id"], source["sha256"]), (POST, self.digest))
        self.assertEqual(source["media_source"]["download_host"], "v16-webapp-prime.tiktokcdn.com")

    def test_a_carousel_is_unsupported_not_a_collector_failure(self):
        from capture_errors import CaptureError
        carousel = {key: value for key, value in self.result.items() if key != "file"}
        with self.assertRaises(CaptureError) as caught:
            self.capture(result={**carousel, "kind": "note", "files": ["a"]})
        self.assertEqual(caught.exception.code, "unsupported")

    def test_no_local_browser_runner_remains(self):
        source = (SCRIPTS / "extract_video_info.py").read_text()
        self.assertNotIn("TIKTOK_CAPTURE_PYTHON", source)
        self.assertNotIn("_capture_tiktok_url", source)
        self.assertNotIn("subprocess.run([str(script)", source)
        self.assertNotIn("_verify_tiktok_capture(", source)


if __name__ == "__main__":
    unittest.main()
