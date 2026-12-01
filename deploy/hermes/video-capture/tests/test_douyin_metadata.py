import asyncio
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]


class DouyinMetadataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "capture_douyin", ROOT / "scripts/capture-douyin.py"
        )
        cls.capture = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            spec.loader.exec_module(cls.capture)

    def test_detail_endpoint_accepts_both_exact_path_forms(self):
        for suffix in ("", "/"):
            with self.subTest(suffix=suffix):
                source = self.capture._douyin_detail_source(
                    f"https://www.douyin.com/aweme/v1/web/aweme/detail{suffix}"
                    "?aweme_id=7700306112087723314"
                )
                self.assertEqual(source, {
                    "scheme": "https", "host": "www.douyin.com", "port": 443,
                    "path": "/aweme/v1/web/aweme/detail",
                })

    def test_detail_endpoint_rejects_other_origins_and_paths(self):
        for url in (
            "http://www.douyin.com/aweme/v1/web/aweme/detail/",
            "https://douyin.com.example.org/aweme/v1/web/aweme/detail/",
            "https://www.douyin.com:8443/aweme/v1/web/aweme/detail/",
            "https://www.douyin.com/aweme/v1/web/aweme/detail/extra",
            "https://www.douyin.com/aweme/v1/web/aweme/detail//",
            "https://www.douyin.com/aweme/v1/web/aweme/feed/",
        ):
            with self.subTest(url=url):
                self.assertIsNone(self.capture._douyin_detail_source(url))

    def test_display_wrapper_preserves_capture_arguments_and_failure_status(self):
        args = ["https://v.douyin.com/xPT6-IlysBI/", "/tmp/video output"]
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(self.capture.shutil, "which", return_value="/usr/bin/xvfb-run"), \
                patch.object(self.capture.subprocess, "run", return_value=SimpleNamespace(returncode=7)) as run:
            self.assertEqual(self.capture.run_with_display(args), 7)
            command = run.call_args.args[0]
            self.assertEqual(command[0], "/usr/bin/xvfb-run")
            self.assertIn("-a", command)
            self.assertEqual(command[-2:], args)
            self.assertNotIn("DISPLAY", os.environ)

    def test_missing_display_wrapper_reports_failure_without_starting_capture(self):
        output = io.StringIO()
        with patch.object(self.capture.shutil, "which", return_value=None), \
                patch.object(self.capture.subprocess, "run") as run, \
                patch("sys.stdout", output):
            self.assertEqual(self.capture.run_with_display([]), 1)
        run.assert_not_called()
        self.assertFalse(json.loads(output.getvalue())["ok"])


class DouyinHydrationTests(unittest.IsolatedAsyncioTestCase):
    async def run_capture(self, *, response_second=None, bounce=False, requested_id="123",
                          denied_id=None, leave_after_denial=False):
        DouyinMetadataTests.setUpClass()
        worker = DouyinMetadataTests.capture
        post = "https://www.douyin.com/video/123"
        url = f"https://www.douyin.com/video/{requested_id}" if requested_id else "https://v.douyin.com/example/"
        page = SimpleNamespace(url="about:blank", evaluate=AsyncMock(return_value={}))
        navigations = []
        waited = 0
        listeners = {}
        page.on = listeners.__setitem__

        async def goto(url, **kwargs):
            navigations.append(url)
            page.url = "https://www.douyin.com/" if bounce and len(navigations) == 1 else post

        async def wait(milliseconds):
            nonlocal waited
            waited += milliseconds / 1000
            if waited == 2 and denied_id:
                response = SimpleNamespace(
                    url=f"https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id={denied_id}",
                    ok=False, status=403,
                )
                listeners["response"](response)
                await asyncio.sleep(0)
                if leave_after_denial:
                    page.url = "https://www.douyin.com/"
            if waited in (1, response_second):
                response = SimpleNamespace(
                    url="https://www.douyin.com/aweme/v1/web/aweme/detail/",
                    ok=True, status=200,
                    json=AsyncMock(return_value={"aweme_detail": {
                        "aweme_id": "123" if waited == response_second else "999",
                        "video": {"duration": 10000, "play_addr": {"url_list": ["https://cdn.example/video"]}},
                    }}),
                )
                listeners["response"](response)
                await asyncio.sleep(0)

        page.goto = goto
        page.wait_for_timeout = wait
        context = SimpleNamespace(pages=[page], close=AsyncMock())
        @asynccontextmanager
        async def playwright():
            yield SimpleNamespace(chromium=SimpleNamespace(
                launch_persistent_context=AsyncMock(return_value=context),
            ))

        package = SimpleNamespace(async_playwright=playwright)
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(sys.modules, {"playwright.async_api": package}), \
                patch.object(worker, "PROFILE", directory), \
                patch.object(worker, "ensure_display", return_value=True), \
                patch.object(worker, "install_public_network_guard", AsyncMock()), \
                patch.object(worker, "_download_verified_video", AsyncMock(return_value={"file": "video.mp4"})), \
                patch.object(worker, "progress"):
            result = await worker.capture(url, directory)
        return result, navigations, waited

    async def test_waits_for_matching_detail_without_reloading_the_post(self):
        result, navigations, waited = await self.run_capture(response_second=74)
        self.assertTrue(result.get("media_source_verified"), result)
        self.assertEqual(len(navigations), 1)
        self.assertEqual(waited, 74)

    async def test_retries_navigation_once_after_a_feed_bounce(self):
        result, navigations, _ = await self.run_capture(response_second=74, bounce=True)
        self.assertTrue(result.get("media_source_verified"), result)
        self.assertEqual(len(navigations), 2)

    async def test_short_link_resolves_to_a_post(self):
        result, navigations, _ = await self.run_capture(response_second=74, requested_id=None)
        self.assertTrue(result.get("media_source_verified"), result)
        self.assertEqual(len(navigations), 1)

    async def test_reports_timeout_when_only_unmatched_metadata_arrives(self):
        result, navigations, waited = await self.run_capture()
        self.assertFalse(result.get("media_source_verified"), result)
        self.assertEqual(result.get("error_code"), "douyin_hydration_timeout")
        self.assertEqual(len(navigations), 1)
        self.assertEqual(waited, 120)

    async def test_rejects_a_different_post(self):
        result, navigations, _ = await self.run_capture(response_second=19, requested_id="456")
        self.assertFalse(result.get("media_source_verified"), result)
        self.assertEqual(result["error"], "requested post identity could not be verified")
        self.assertEqual(len(navigations), 2)

    async def test_reports_access_denied_when_a_matched_403_precedes_a_redirect(self):
        result, navigations, _ = await self.run_capture(denied_id="123", leave_after_denial=True)
        self.assertEqual(result.get("error_code"), "request_blocked")
        self.assertIn("access denied", result["error"].lower())
        self.assertEqual(result["post_id"], "123")
        self.assertEqual(result["detail_http_status"], 403)
        self.assertFalse(result["media_source_verified"])
        self.assertEqual(len(navigations), 1)

    async def test_reports_access_denied_when_a_matched_403_stays_unresolved(self):
        result, navigations, waited = await self.run_capture(denied_id="123")
        self.assertEqual(result.get("error_code"), "request_blocked")
        self.assertEqual(len(navigations), 1)
        self.assertEqual(waited, 120)

    async def test_ignores_a_403_for_a_different_post(self):
        result, _, _ = await self.run_capture(denied_id="999")
        self.assertEqual(result.get("error_code"), "douyin_hydration_timeout")

    async def test_accepts_later_matching_metadata_after_a_403(self):
        result, _, _ = await self.run_capture(denied_id="123", response_second=74)
        self.assertTrue(result["media_source_verified"], result)
        self.assertNotIn("error_code", result)


class StreamingDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import importlib
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            self.guard = importlib.import_module("browser_network_guard")

    async def download(self, responses, public=True):
        import tempfile
        from unittest.mock import AsyncMock
        calls = []

        class Response:
            def __init__(self, status, headers, chunks):
                self.status_code, self.headers, self.chunks = status, headers, chunks

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def aiter_bytes(self, chunk_size):
                for chunk in self.chunks:
                    yield chunk

        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def stream(self, method, url, **kwargs):
                calls.append(url)
                return Response(*responses.pop(0))

        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "video.part"
            with patch.dict(sys.modules, {"httpx": SimpleNamespace(AsyncClient=lambda **kw: Client())}), \
                    patch.object(self.guard, "is_public_web_url", AsyncMock(side_effect=public) if isinstance(public, list)
                                 else AsyncMock(return_value=public)):
                result = await self.guard.guarded_download(
                    "https://cdn.example/video?secret=hidden", dest, headers={"Referer": "https://www.douyin.com/"},
                )
                return result, dest.read_bytes(), calls

    async def test_streams_chunks_to_disk_without_response_body(self):
        result, body, calls = await self.download([(200, {}, [b"video", b"data"])])
        self.assertEqual(body, b"videodata")
        self.assertEqual(result["bytes"], 9)

    async def test_checks_each_redirect_before_connecting(self):
        with self.assertRaisesRegex(ValueError, "non-public"):
            await self.download([(302, {"location": "https://127.0.0.1/video"}, [])], public=[True, False])

    async def test_rejects_redirect_to_http(self):
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            await self.download([(302, {"location": "http://cdn.example/video"}, [])])

    async def test_follows_valid_https_redirect(self):
        result, body, calls = await self.download([
            (302, {"location": "/final"}, []), (200, {}, [b"video"]),
        ])
        self.assertEqual(calls[-1], "https://cdn.example/final")
        self.assertEqual(result["url"], calls[-1])

    async def test_http_error_does_not_expose_signed_query(self):
        with self.assertRaisesRegex(ValueError, "HTTP 403") as caught:
            await self.download([(403, {}, [])])
        self.assertNotIn("secret", str(caught.exception))


class VerifiedVideoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        DouyinMetadataTests.setUpClass()

    async def run_video(self, *, duration=10.0, decode_error=None):
        import tempfile
        from unittest.mock import AsyncMock, Mock
        capture = DouyinMetadataTests.capture
        decode = Mock(side_effect=decode_error)
        media = {"duration_seconds": duration, "size_bytes": 100_001}

        async def stream(url, dest, **kwargs):
            Path(dest).write_bytes(b"x" * 100_001)
            return {"url": url, "bytes": 100_001}

        extractor = SimpleNamespace(
            probe_media=Mock(return_value={}), validate_media_info=Mock(return_value=media),
            verify_full_decode=decode,
        )
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "7700306112087723314.mp4"
            with patch.dict(sys.modules, {"extract_video_info": extractor}), \
                    patch.object(capture, "guarded_download", side_effect=stream), \
                    patch.object(capture, "guarded_get", AsyncMock(side_effect=AssertionError("buffered download"))), \
                    patch.object(capture, "progress"):
                result = await capture._download_verified_video(
                    None, [("play_addr_h264", "https://cdn.example/video")],
                    "https://www.douyin.com/video/7700306112087723314", str(dest), 10_000,
                )
            return result, dest.exists(), list(Path(directory).glob("*.part")), decode

    async def test_streamed_video_is_published_only_after_full_decode(self):
        result, published, partials, decode = await self.run_video()
        self.assertTrue(published)
        self.assertTrue(result["integrity"]["full_decode"])
        self.assertTrue(result["integrity"]["duration_matches_post_metadata"])
        decode.assert_called_once()
        self.assertEqual(partials, [])

    async def test_decode_failure_does_not_publish_video(self):
        result, published, partials, decode = await self.run_video(decode_error=RuntimeError("invalid stream"))
        self.assertFalse(published)
        self.assertIn("no candidate passed", result["error"])
        self.assertEqual(partials, [])

    async def test_duration_mismatch_does_not_publish_video(self):
        result, published, partials, decode = await self.run_video(duration=20.0)
        self.assertFalse(published)
        self.assertIn("differs from post metadata", result["error"])
        self.assertEqual(partials, [])


if __name__ == "__main__":
    unittest.main()
