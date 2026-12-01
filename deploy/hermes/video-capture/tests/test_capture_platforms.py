"""The platform registry is the only place platform rules and result verification live."""
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import capture_platforms as platforms  # noqa: E402
from capture_errors import CaptureError  # noqa: E402

TIKTOK_URL = "https://vt.tiktok.com/ZSsmxvE6n/"
POST = "7714074422688238887"
DOUYIN_URL = "https://www.douyin.com/video/7700306112087723314"
VIDEO_ID = "0M7EXtYko04"
YOUTUBE_URL = f"https://youtu.be/{VIDEO_ID}"


class RegistryTests(unittest.TestCase):
    def test_detect_names_the_platform_for_every_supported_host(self):
        cases = {
            YOUTUBE_URL: "youtube", f"https://www.youtube.com/watch?v={VIDEO_ID}": "youtube",
            TIKTOK_URL: "tiktok", "https://www.tiktok.com/@a/video/1": "tiktok",
            DOUYIN_URL: "douyin", "https://v.douyin.com/abc/": "douyin",
        }
        for url, name in cases.items():
            with self.subTest(url):
                self.assertEqual(platforms.detect(url), name)

    def test_detect_rejects_lookalike_hosts_and_default_is_opt_in(self):
        for url in ("https://tiktok.com.evil.example/video/1", "https://example.com/", "not a url", ""):
            with self.subTest(url):
                with self.assertRaises(ValueError):
                    platforms.detect(url)
                self.assertEqual(platforms.detect(url, default="douyin"), "douyin")

    def test_validate_url_rules_are_shared_by_every_caller(self):
        tiktok = platforms.get("tiktok")
        tiktok.validate_url("https://www.tiktok.com/@a/video/1")
        for bad in ("http://www.tiktok.com/video/1", "https://u:p@www.tiktok.com/video/1",
                    "https://www.tiktok.com:8443/video/1", "https://www.douyin.com/video/1"):
            with self.subTest(bad), self.assertRaises(ValueError):
                tiktok.validate_url(bad)
        with self.assertRaises(ValueError):
            platforms.get("youtube").validate_url("https://www.youtube.com/playlist?list=PL1")
        with self.assertRaises(ValueError):
            platforms.get("unknown")

    def test_network_guard_delegates_to_the_registry(self):
        import browser_network_guard as guard
        guard.validate_capture_entry_url("https://v.douyin.com/abc/", "douyin")
        with self.assertRaises(ValueError):
            guard.validate_capture_entry_url("https://www.tiktok.com/video/1", "douyin")

    def test_post_id_and_identity(self):
        tiktok, douyin, youtube = (platforms.get(n) for n in ("tiktok", "douyin", "youtube"))
        self.assertEqual(tiktok.post_id("https://www.tiktok.com/@a/photo/123"), "123")
        self.assertEqual(douyin.post_id("https://www.douyin.com/note/456/"), "456")
        self.assertEqual(youtube.post_id(YOUTUBE_URL), VIDEO_ID)
        self.assertIsNone(tiktok.post_id(TIKTOK_URL))
        self.assertEqual(tiktok.identity(TIKTOK_URL), "alias:vt.tiktok.com/ZSsmxvE6n/")
        self.assertEqual(tiktok.identity(TIKTOK_URL + "?a=1"), "alias:vt.tiktok.com/ZSsmxvE6n/?a=1")
        self.assertEqual(douyin.identity(DOUYIN_URL), "7700306112087723314")

    def test_workers_and_media_hosts(self):
        self.assertEqual({n: p.worker for n, p in platforms.PLATFORMS.items()},
                         {"youtube": "capture_youtube.py", "douyin": "capture-douyin.py",
                          "tiktok": "capture-post.py", "instagram": "capture-instagram.py"})
        for platform in platforms.PLATFORMS.values():
            self.assertTrue((SCRIPTS / platform.worker).is_file(), platform.worker)
        tiktok = platforms.get("tiktok")
        self.assertTrue(tiktok.is_media_host("v16-webapp-prime.tiktokcdn.com"))
        self.assertFalse(tiktok.is_media_host("tiktokcdn.com.evil.example"))
        self.assertTrue(tiktok.is_image_host("p16-sign.tiktokcdn-us.com"))
        self.assertFalse(tiktok.is_media_host("p16-sign.tiktokcdn-us.com"))

    def test_service_names_delegate_to_the_registry(self):
        import capture_service as service
        self.assertEqual(service.validate_capture_url(TIKTOK_URL), "tiktok")
        self.assertEqual(service.WORKERS["douyin"], "capture-douyin.py")
        self.assertEqual(service._canonical_identity(DOUYIN_URL, "douyin"), "7700306112087723314")
        with self.assertRaises(ValueError):
            service.validate_capture_url("https://example.com/video/1")


class VerifyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def assertRejected(self, result, requested=None, pattern=None):
        with self.assertRaises(CaptureError) as caught:
            platforms.verify_result(result, self.dir, requested)
        self.assertEqual(caught.exception.code, "verification_failed")
        self.assertIsInstance(caught.exception, ValueError)  # service callers still catch ValueError
        if pattern:
            self.assertRegex(str(caught.exception), pattern)

    def test_unfinished_results_are_not_verified(self):
        platforms.verify_result({"ok": False, "status": "failed"}, self.dir, None)
        platforms.verify_result({"ok": True, "status": "partial"}, self.dir, None)

    # YouTube
    def youtube(self, **changes):
        media = self.dir / f"{VIDEO_ID}.mp4"
        media.write_bytes(b"video")
        result = {
            "ok": True, "status": "complete", "platform": "youtube", "kind": "video",
            "submitted_url": YOUTUBE_URL, "canonical_url": f"https://www.youtube.com/watch?v={VIDEO_ID}",
            "video_id": VIDEO_ID, "availability": "public", "media_source_verified": True,
            "post_metadata_verified": True,
            "source_verification": "matched-youtube-video-id-duration-full-audio-video-decode",
            "duration_s": 10.0, "media_duration_s": 10.0, "height": 720, "file": str(media), "bytes": 5,
            "integrity": {"requested_video_id": VIDEO_ID, "extracted_video_id": VIDEO_ID,
                          "video_id_matches": True, "full_audio_video_decode": True, "has_audio": True,
                          "has_video": True, "duration_matches_metadata": True},
        }
        result.update(changes)
        return result

    def test_youtube(self):
        platforms.verify_result(self.youtube(), self.dir, YOUTUBE_URL)
        self.assertRejected(self.youtube(video_id="abcdefghijk"), YOUTUBE_URL, "IDs")
        self.assertRejected(self.youtube(height=2160), YOUTUBE_URL, "limit")
        self.assertRejected(self.youtube(media_duration_s=30.0), YOUTUBE_URL, "duration")
        self.assertRejected(self.youtube(bytes=6), YOUTUBE_URL, "missing or does not match")
        result = self.youtube()
        result["integrity"]["has_audio"] = False
        self.assertRejected(result, YOUTUBE_URL, "full decode")

    # Douyin
    def douyin(self, **changes):
        media = self.dir / "7700306112087723314.mp4"
        media.write_bytes(b"video")
        result = {
            "ok": True, "status": "complete", "platform": "douyin", "kind": "video",
            "media_source_verified": True, "post_metadata_verified": True,
            "post_id": "7700306112087723314", "final_url": DOUYIN_URL,
            "post_metadata_source": {"scheme": "https", "host": "www.douyin.com", "port": 443,
                                     "path": "/aweme/v1/web/aweme/detail"},
            "file": str(media), "bytes": 5, "source_verification": "matched-aweme-detail-media-full-decode",
            "media_source_field": "play_addr_h264", "media_source_scheme": "https",
            "media_download_scheme": "https", "media_source_host": "cdn.example",
            "media_download_host": "cdn.example", "duration_ms": 10_000, "media_duration_s": 10.0,
            "integrity": {"full_decode": True, "duration_matches_post_metadata": True},
        }
        result.update(changes)
        return result

    def test_douyin_video_is_the_default_platform(self):
        platforms.verify_result(self.douyin(), self.dir)
        legacy = self.douyin()
        del legacy["platform"]
        platforms.verify_result(legacy, self.dir)
        self.assertRejected(self.douyin(post_id="222"), None, "IDs")
        self.assertRejected(self.douyin(media_duration_s=20.0), None, "duration")
        self.assertRejected(self.douyin(post_metadata_source={
            "scheme": "https", "host": "douyin.com.example.org", "port": 443,
            "path": "/aweme/v1/web/aweme/detail"}), None, "endpoint")
        missing = self.douyin()
        del missing["duration_ms"]
        self.assertRejected(missing, None, "duration_ms")

    # TikTok video
    def tiktok(self, **changes):
        media = self.dir / f"{POST}.mp4"
        media.write_bytes(b"\0\0\0\x18ftypmp42" + b"x" * 200_000)
        result = {
            "ok": True, "status": "complete", "platform": "tiktok", "kind": "video",
            "url": TIKTOK_URL, "submitted_url": TIKTOK_URL, "post_id": POST,
            "final_url": f"https://www.tiktok.com/@creator/video/{POST}",
            "media_source_verified": True, "post_metadata_verified": True,
            "post_metadata_source": {"scheme": "https", "host": "www.tiktok.com", "port": None,
                                     "path": f"/@creator/video/{POST}"},
            "source_verification": platforms.TIKTOK_VIDEO_SOURCE, "media_source_field": "playAddr",
            "media_source_scheme": "https", "media_source_host": "v16-webapp.tiktok.com",
            "media_download_scheme": "https", "media_download_host": "v16-webapp-prime.tiktokcdn.com",
            "file": str(media), "bytes": media.stat().st_size,
        }
        result.update(changes)
        return result

    def test_tiktok_video(self):
        platforms.verify_result(self.tiktok(), self.dir, TIKTOK_URL)
        platforms.verify_result(self.tiktok(), self.dir)  # requested defaults to the submitted URL
        cases = {
            "different post": {"final_url": "https://www.tiktok.com/@creator/video/1"},
            "third-party media": {"media_download_host": "cdn.example"},
            "plain HTTP media": {"media_source_scheme": "http"},
            "unverified metadata": {"post_metadata_verified": False},
            "size mismatch": {"bytes": 5},
            "bad field": {"media_source_field": "other"},
            "unknown kind": {"kind": "carousel"},
            "carousel proof on a video": {"source_verification": platforms.TIKTOK_CAROUSEL_SOURCE},
            "metadata off platform": {"post_metadata_source": {
                "scheme": "https", "host": "evil.example", "path": f"/video/{POST}"}},
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.assertRejected(self.tiktok(**change), TIKTOK_URL)
        self.assertRejected(self.tiktok(), "https://www.tiktok.com/@creator/video/1")

    def test_media_outside_the_job_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as other:
            result = self.tiktok()
            moved = Path(other) / Path(result["file"]).name
            moved.write_bytes(Path(result["file"]).read_bytes())
            result["file"] = str(moved)
            self.assertRejected(result, TIKTOK_URL)

    # TikTok carousel
    def carousel(self, count=3, **changes):
        files, slides = [], []
        for number in range(1, count + 1):
            path = self.dir / f"{POST}_{number - 1}.webp"
            path.write_bytes(b"i" * 12_000)
            files.append(str(path))
            slides.append({"slide": number, "file": str(path), "downloaded": True,
                           "source_scheme": "https", "source_host": "p16-sign.tiktokcdn.com",
                           "download_scheme": "https", "download_host": "p19-sign.tiktokcdn-us.com"})
        result = {
            "ok": True, "status": "complete", "platform": "tiktok", "kind": "note",
            "url": TIKTOK_URL, "submitted_url": TIKTOK_URL, "post_id": POST,
            "final_url": f"https://www.tiktok.com/@creator/photo/{POST}",
            "media_source_verified": True, "post_metadata_verified": True,
            "post_metadata_source": {"scheme": "https", "host": "www.tiktok.com", "port": None,
                                     "path": f"/@creator/photo/{POST}"},
            "source_verification": platforms.TIKTOK_CAROUSEL_SOURCE,
            "expected_count": count, "downloaded_count": count, "missing_slides": [],
            "files": files, "slides": slides,
        }
        result.update(changes)
        return result

    def test_tiktok_carousel_with_every_slide_is_accepted(self):
        platforms.verify_result(self.carousel(), self.dir, TIKTOK_URL)

    def test_tiktok_carousel_gaps_and_foreign_media_are_rejected(self):
        full = self.carousel()
        bad_host = self.carousel()
        bad_host["slides"][1]["download_host"] = "cdn.example"
        http_slide = self.carousel()
        http_slide["slides"][0]["source_scheme"] = "http"
        reordered = self.carousel()
        reordered["files"].reverse()
        wrong_name = self.carousel()
        (self.dir / f"{POST}_1.webp").rename(self.dir / "other.webp")
        wrong_name["files"][1] = wrong_name["slides"][1]["file"] = str(self.dir / "other.webp")
        cases = {
            "missing slide reported": self.carousel(missing_slides=[2]),
            "count mismatch": self.carousel(expected_count=4),
            "fewer files": {**full, "files": full["files"][:2]},
            "fewer slide records": {**full, "slides": full["slides"][:2]},
            "third-party image host": bad_host,
            "plain HTTP image": http_slide,
            "slides out of order": reordered,
            "file not named for post and slide": wrong_name,
            "different post": self.carousel(final_url="https://www.tiktok.com/@creator/photo/1"),
            "no post proof": self.carousel(source_verification=platforms.TIKTOK_VIDEO_SOURCE),
            "unverified metadata": self.carousel(post_metadata_verified=False),
            "zero slides": self.carousel(expected_count=0, files=[], slides=[], downloaded_count=0),
        }
        for name, result in cases.items():
            with self.subTest(name):
                self.assertRejected(result, TIKTOK_URL)

    def test_tiny_carousel_image_is_rejected(self):
        result = self.carousel()
        Path(result["files"][2]).write_bytes(b"i" * 10)
        self.assertRejected(result, TIKTOK_URL)

    def test_carousel_slide_outside_the_job_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as other:
            result = self.carousel(count=1)
            stray = Path(other) / Path(result["files"][0]).name
            stray.write_bytes(b"i" * 12_000)
            result["files"][0] = result["slides"][0]["file"] = str(stray)
            self.assertRejected(result, TIKTOK_URL)

    def test_carousel_passes_the_service_gate_and_fails_it_when_incomplete(self):
        import capture_service as service
        service.validate_result(self.carousel(), self.dir, TIKTOK_URL)
        with self.assertRaises(ValueError):
            service.validate_result(self.carousel(missing_slides=[1]), self.dir, TIKTOK_URL)


if __name__ == "__main__":
    unittest.main()
