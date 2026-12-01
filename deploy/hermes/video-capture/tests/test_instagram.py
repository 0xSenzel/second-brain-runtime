"""Instagram as a registry platform: URL rules, page-data matching, verification, and the record.

The page-data fixtures are synthetic. They follow the two shapes Instagram's public web
pages are known to carry (API items with ``video_versions``, and GraphQL ``shortcode_media``)
and were not copied from a live page. A live capture is the check that the shapes still hold.
"""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import capture_platforms  # noqa: E402

CODE = "C9xYz123AbC"
REEL = f"https://www.instagram.com/reel/{CODE}/?igsh=c2hhcmU="
CDN = "https://scontent-sin6-1.cdninstagram.com/v/t66/{}.mp4?oe=1&_nc_sig=x"
IMG = "https://scontent-sin6-1.cdninstagram.com/v/t51/{}.jpg?oe=1"


def collector():
    spec = importlib.util.spec_from_file_location("capture_instagram", ROOT / "scripts" / "capture-instagram.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class InstagramUrlTests(unittest.TestCase):
    def test_posts_and_reels_are_accepted_with_or_without_a_username(self):
        for url in (REEL, f"https://www.instagram.com/p/{CODE}/", f"https://instagram.com/reels/{CODE}",
                    f"https://www.instagram.com/someone/reel/{CODE}/", f"https://www.instagram.com/tv/{CODE}/"):
            with self.subTest(url=url):
                self.assertEqual(capture_platforms.detect(url), "instagram")
                self.assertTrue(capture_platforms.accepts(url))
                self.assertEqual(capture_platforms.identity_keys(url), {CODE})

    def test_profiles_plain_http_and_lookalike_hosts_are_not_captured(self):
        # Must fail: only one post or Reel on an HTTPS Instagram host.
        self.assertTrue(capture_platforms.recognizes("https://www.instagram.com/someone/"))
        for url in ("https://www.instagram.com/someone/", f"http://www.instagram.com/p/{CODE}/",
                    f"https://instagram.com.evil.example/p/{CODE}/", f"https://user:pw@www.instagram.com/p/{CODE}/"):
            with self.subTest(url=url):
                self.assertFalse(capture_platforms.accepts(url))


class PageDataTests(unittest.TestCase):
    def setUp(self):
        self.collector = collector()

    def test_an_api_item_for_a_reel_is_found_and_read(self):
        page = {"require": [["ScheduledServerJS", {"data": {"xdt_api__v1__media__shortcode__web_info": {"items": [
            {"code": "OTHERPOST123", "video_versions": [{"url": CDN.format("other")}]},
            {"code": CODE, "video_duration": 12.5, "user": {"username": "creator"},
             "caption": {"text": "a reel"},
             "video_versions": [{"url": CDN.format("hd")}, {"url": "https://evil.example/v.mp4"}]},
        ]}}}]]}
        item = self.collector.find_item(page, CODE)
        self.assertEqual(self.collector.media_slides(item), [("video", [CDN.format("hd")])])
        self.assertEqual(self.collector.post_details(item),
                         {"creator": "creator", "description": "a reel", "duration_ms": 12500})

    def test_a_mixed_carousel_keeps_order_and_media_types(self):
        item = {"code": CODE, "carousel_media": [
            {"image_versions2": {"candidates": [{"url": IMG.format("one")}]}},
            {"video_versions": [{"url": CDN.format("two")}]},
        ]}
        self.assertEqual(self.collector.media_slides(item),
                         [("image", [IMG.format("one")]), ("video", [CDN.format("two")])])

    def test_the_graphql_shape_is_read_too(self):
        page = {"data": {"shortcode_media": {
            "shortcode": CODE, "is_video": True, "video_url": CDN.format("gql"), "video_duration": 3,
            "owner": {"username": "creator"},
            "edge_media_to_caption": {"edges": [{"node": {"text": "caption"}}]}}}}
        item = self.collector.find_item(page, CODE)
        self.assertEqual(self.collector.media_slides(item), [("video", [CDN.format("gql")])])
        self.assertEqual(self.collector.post_details(item)["description"], "caption")

    def test_another_posts_data_is_never_matched(self):
        self.assertIsNone(self.collector.find_item({"code": "OTHERPOST123", "video_versions": []}, CODE))


class InstagramVerificationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def video(self, **changes):
        path = self.dir / f"{CODE}.mp4"
        path.write_bytes(b"v" * 60_000)
        result = {
            "ok": True, "status": "complete", "platform": "instagram", "kind": "video",
            "submitted_url": REEL, "post_id": CODE, "final_url": f"https://www.instagram.com/reel/{CODE}/",
            "post_metadata_verified": True, "media_source_verified": True,
            "post_metadata_source": {"scheme": "https", "host": "www.instagram.com", "port": None,
                                     "path": "/graphql/query"},
            "source_verification": "matched-instagram-shortcode-post-metadata-full-decode",
            "media_source_scheme": "https", "media_source_host": "scontent-sin6-1.cdninstagram.com",
            "media_download_scheme": "https", "media_download_host": "scontent.xx.fbcdn.net",
            "file": str(path), "bytes": 60_000, "duration_ms": 12_500, "media_duration_s": 12.52,
            "integrity": {"full_decode": True},
        }
        result.update(changes)
        return result

    def test_a_verified_reel_is_accepted_and_recorded(self):
        result = self.video()
        capture_platforms.verify_result(result, self.dir, REEL, "instagram")
        record = capture_platforms.get("instagram").record({"id": "a" * 32, "url": REEL}, result)
        self.assertEqual((record["kind"], record["canonical_id"]), ("video", CODE))
        self.assertEqual(record["metadata"]["duration_s"], 12.5)

    def test_bad_reels_are_rejected(self):
        cases = {
            "third-party media": {"media_download_host": "cdn.example"},
            "another post": {"final_url": "https://www.instagram.com/reel/OTHERPOST123/"},
            "no full decode": {"integrity": {"full_decode": False}},
            "duration mismatch": {"media_duration_s": 30.0},
            "metadata off platform": {"post_metadata_source": {"scheme": "https", "host": "evil.example",
                                                               "path": "/p"}},
            "size mismatch": {"bytes": 70_000},
        }
        for name, change in cases.items():
            with self.subTest(name), self.assertRaises(capture_platforms.VerificationFailed):
                capture_platforms.verify_result(self.video(**change), self.dir, REEL, "instagram")

    def carousel(self, drop=None):
        files, slides = [], []
        for number, media_type in enumerate(("image", "video"), 1):
            path = self.dir / f"{CODE}_{number - 1}.{'jpg' if media_type == 'image' else 'mp4'}"
            path.write_bytes(b"s" * 60_000)
            files.append(str(path))
            slides.append({"slide": number, "file": str(path), "downloaded": True, "media_type": media_type,
                           "source_scheme": "https", "source_host": "scontent.cdninstagram.com",
                           "download_scheme": "https", "download_host": "scontent.cdninstagram.com"})
        result = self.video(kind="note", source_verification="matched-instagram-shortcode-post-metadata-slide-media",
                            files=files, slides=slides, expected_count=2, downloaded_count=2, missing_slides=[])
        del result["file"]
        if drop:
            result["missing_slides"] = [drop]
        return result

    def test_a_mixed_carousel_is_accepted_with_a_type_per_asset(self):
        result = self.carousel()
        capture_platforms.verify_result(result, self.dir, REEL, "instagram")
        record = capture_platforms.get("instagram").record({"id": "a" * 32, "url": REEL}, result)
        self.assertEqual([asset["media_type"] for asset in record["assets"]], ["image", "video"])

    def test_a_carousel_with_a_missing_slide_is_rejected(self):
        with self.assertRaises(capture_platforms.VerificationFailed):
            capture_platforms.verify_result(self.carousel(drop=2), self.dir, REEL, "instagram")


if __name__ == "__main__":
    unittest.main()
