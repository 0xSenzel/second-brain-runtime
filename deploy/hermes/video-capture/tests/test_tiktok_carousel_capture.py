"""capture-post.py reports a TikTok photo carousel in the shape the service verifies."""
import asyncio
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import capture_platforms  # noqa: E402

URL = "https://www.tiktok.com/@author/photo/222"
SLIDE = "https://p16-sign.tiktokcdn-us.com/slide{}.webp"


def load_collector():
    spec = importlib.util.spec_from_file_location("capture_post_under_test", SCRIPTS / "capture-post.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CarouselCollectorTests(unittest.TestCase):
    def run_capture(self, urls, responses):
        collector = load_collector()
        states = [{"id": "222", "imagePost": {"images": [{"imageURL": {"urlList": [u]}} for u in urls]}}]
        page = types.SimpleNamespace(url=URL, goto=AsyncMock(), wait_for_timeout=AsyncMock(),
                                     evaluate=AsyncMock(return_value=states))
        request = types.SimpleNamespace(get=AsyncMock(side_effect=responses))
        context = types.SimpleNamespace(new_page=AsyncMock(return_value=page), request=request)
        browser = types.SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock())
        playwright = types.SimpleNamespace(chromium=types.SimpleNamespace(launch=AsyncMock(return_value=browser)))

        class Manager:
            async def __aenter__(self):
                return playwright

            async def __aexit__(self, *args):
                pass

        async def get(_context, *args, **kwargs):
            return await request.get(*args, **kwargs)

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with patch.object(collector, "install_public_network_guard", AsyncMock()), \
                patch.object(collector, "guarded_get", get), \
                patch.object(collector, "resolve_tiktok_url", AsyncMock(return_value=URL)), \
                patch.dict(sys.modules, {"playwright.async_api": types.SimpleNamespace(async_playwright=Manager)}):
            result = asyncio.run(collector.capture(URL, directory.name))
        return result, Path(directory.name)

    @staticmethod
    def image(url=None):
        return types.SimpleNamespace(ok=True, body=AsyncMock(return_value=b"x" * 10_001),
                                     **({"url": url} if url else {}))

    def test_complete_carousel_is_accepted_by_the_service_verifier(self):
        result, directory = self.run_capture([SLIDE.format(1), SLIDE.format(2)], [self.image(), self.image()])
        self.assertEqual((result["ok"], result["status"], result["kind"]), (True, "complete", "note"))
        self.assertEqual(result["source_verification"], capture_platforms.TIKTOK_CAROUSEL_SOURCE)
        self.assertEqual([s["download_host"] for s in result["slides"]], ["p16-sign.tiktokcdn-us.com"] * 2)
        capture_platforms.verify_result(result, directory, URL)

    def test_carousel_record_lists_every_slide_with_its_hash(self):
        import hashlib
        result, directory = self.run_capture([SLIDE.format(1), SLIDE.format(2)], [self.image(), self.image()])
        hashes = {path: hashlib.sha256(Path(path).read_bytes()).hexdigest() for path in result["files"]}
        job = {"id": "a" * 32, "url": URL, "platform": "tiktok"}
        record = capture_platforms.get("tiktok").record(job, {**result, "platform": "tiktok"}, hashes)
        self.assertEqual((record["kind"], record["canonical_id"]), ("carousel", "222"))
        self.assertEqual([a["index"] for a in record["assets"]], [0, 1])
        self.assertTrue(all(a["media_type"] == "image" and a["sha256"] for a in record["assets"]))
        self.assertEqual(record["provenance"]["media"][1]["download_host"], "p16-sign.tiktokcdn-us.com")

    def test_partial_carousel_is_not_verified_as_complete(self):
        result, directory = self.run_capture([SLIDE.format(1), SLIDE.format(2)],
                                             [self.image(), types.SimpleNamespace(ok=False)])
        self.assertFalse(result["ok"])
        self.assertEqual((result["status"], result["missing_slides"]), ("partial", [2]))
        self.assertFalse(result["media_source_verified"])
        capture_platforms.verify_result(result, directory, URL)  # not a success claim, so nothing to verify

    def test_third_party_image_hosts_are_never_downloaded(self):
        result, _ = self.run_capture(["https://cdn.example/1.webp"], [self.image()])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["missing_slides"], [1])

    def test_redirect_to_a_third_party_host_is_discarded(self):
        result, _ = self.run_capture([SLIDE.format(1)], [self.image("https://evil.example/1.webp")])
        self.assertEqual(result["missing_slides"], [1])


if __name__ == "__main__":
    unittest.main()
