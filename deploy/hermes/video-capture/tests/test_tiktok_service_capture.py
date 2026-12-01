"""TikTok captures use the capture service job, never a local browser or a local job ID."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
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
        (self.outdir.parent.parent / "scripts" / "capture-douyin.py").write_text("# client stub\n")
        os.environ.setdefault("VIDEO_CAPTURE_URL", "http://capture.invalid:8080")

    def capture(self, result=None, job=None):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, json.dumps(result or self.result), "")

        with patch.object(extractor.subprocess, "run", run), \
                patch.object(capture_remote.CaptureClient, "get", lambda client, job_id: job or self.job):
            return extractor._capture_social_url(URL, capture_job_id=JOB), calls

    def test_tiktok_waits_on_the_saved_service_job(self):
        capture, calls = self.capture()
        self.assertEqual(Path(calls[0][0]).name, "capture-douyin.py")
        self.assertEqual(calls[0][-2:], ["--wait", JOB])
        self.assertEqual(capture["integrity"], {"status": "captured", "bytes": self.media.stat().st_size,
                                                "sha256": self.digest})
        self.assertEqual(capture["media_source"]["download_host"], "v16-webapp-prime.tiktokcdn.com")

    def test_job_for_another_platform_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "does not belong"):
            self.capture(job={**self.job, "platform": "douyin"})

    def test_unverified_media_host_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "first-party"):
            self.capture(result={**self.result, "media_download_host": "cdn.example"})

    def test_media_changed_after_service_hash_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "changed"):
            self.capture(result={**self.result, "sha256": "0" * 64})

    def test_no_local_browser_runner_remains(self):
        source = (SCRIPTS / "extract_video_info.py").read_text()
        self.assertNotIn("TIKTOK_CAPTURE_PYTHON", source)
        self.assertNotIn("_capture_tiktok_url", source)


if __name__ == "__main__":
    unittest.main()
