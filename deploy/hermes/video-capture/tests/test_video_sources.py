import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[1]


def make_jpeg(path, *, size="100x200", color="red"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
        f"color=c={color}:s={size}:d=1", "-frames:v", "1", str(path),
    ], check=True, capture_output=True)


def pixel_at(path, x, y):
    result = subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path),
        "-vf", f"crop=2:2:{x}:{y},format=rgb24", "-frames:v", "1",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    ], check=True, capture_output=True)
    return tuple(result.stdout[:3])


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"playwright.async_api": types.SimpleNamespace(async_playwright=None)}):
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            spec.loader.exec_module(module)
    return module


class Transcript:
    def __init__(self, language, generated=False):
        self.language_code = language
        self.language = language
        self.is_generated = generated

    def fetch(self):
        return [types.SimpleNamespace(text="原文", start=1.25, duration=2)]


class YouTubeTests(unittest.TestCase):
    def setUp(self):
        self.module = load(ROOT / "skills/media/youtube-content/scripts/fetch_transcript.py")

    def fetch(self, tracks, languages=None):
        provider = types.SimpleNamespace(list=lambda _: tracks)
        with patch.dict(sys.modules, {
            "youtube_transcript_api": types.SimpleNamespace(YouTubeTranscriptApi=lambda: provider)
        }):
            return self.module.fetch_transcript("abcdefghijk", languages)

    def test_non_english_default_selects_available_manual_track(self):
        result = self.fetch([Transcript("en", True), Transcript("zh-Hans")])
        self.assertEqual(result["language_code"], "zh-Hans")
        self.assertFalse(result["is_generated"])
        self.assertEqual(result["segments"][0]["start"], 1.25)

    def test_language_priority_beats_manual_track_in_another_language(self):
        result = self.fetch([Transcript("en"), Transcript("zh", True)], ["zh", "en"])
        self.assertEqual(result["language_code"], "zh")

    def test_missing_language_reports_available_languages(self):
        with self.assertRaisesRegex(ValueError, "zh"):
            self.fetch([Transcript("zh")], ["de"])

    def test_invalid_host_cannot_masquerade_as_youtube(self):
        with self.assertRaises(ValueError):
            self.module.extract_video_id("https://example.com/watch?v=abcdefghijk")
        self.assertEqual(self.module.extract_video_id("https://youtube.com/live/abcdefghijk"), "abcdefghijk")


class IntegratedExtractorTests(unittest.TestCase):
    def test_youtube_capture_provenance_flows_into_transcription_and_visual_analysis(self):
        module = load(ROOT / "scripts/extract_video_info.py")
        with tempfile.TemporaryDirectory() as directory:
            media = Path(directory) / "0M7EXtYko04.mp4"
            media.write_bytes(b"fixture")
            source = {
                "platform": "youtube", "kind": "video", "file": str(media),
                "url": "https://www.youtube.com/watch?v=0M7EXtYko04",
                "final_url": "https://www.youtube.com/watch?v=0M7EXtYko04",
                "submitted_url": "https://youtu.be/0M7EXtYko04",
                "video_id": "0M7EXtYko04", "title": "Verified title",
                "creator": "Verified channel", "duration_ms": 1000,
                "media_source_verified": True, "post_metadata_verified": True,
                "source_verification": "matched-youtube-video-id-duration-full-audio-video-decode",
                "integrity": {"full_audio_video_decode": True}, "capture_job": "a" * 32,
                "sha256": __import__("hashlib").sha256(b"fixture").hexdigest(),
            }
            media_info = {
                "duration_seconds": 1.0, "size_bytes": 7, "has_video": True,
                "has_audio": True, "video_streams": 1, "audio_streams": 1,
                "video_codec": "h264", "width": 160, "height": 120,
                "audio_codecs": ["aac"], "container": "mov,mp4,m4a,3gp,3g2,mj2",
            }
            load_tools = lambda: (lambda *_args: {}, lambda *_args: {},
                                  lambda: {"stt": {"provider": "local"}})
            with (
                patch.object(module, "capture_url", return_value=source) as capture,
                patch.object(module, "probe_media", return_value={}),
                patch.object(module, "validate_media_info", return_value=media_info),
                patch.object(module, "verify_full_decode"),
                patch.object(module, "_load_hermes_tools", side_effect=load_tools),
                patch.object(module, "_transcribe", return_value={"status": "complete", "text": "spoken words"}),
                patch.object(module, "_analyze_visual", return_value={
                    "status": "complete", "text": "visible content",
                    "sampled_frames": [{"status": "complete"}], "coverage": {"status": "complete"}}),
                patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]),
            ):
                result = module.extract_video_info("https://youtu.be/0M7EXtYko04")

        capture.assert_called_once_with("https://youtu.be/0M7EXtYko04")
        self.assertEqual(result["source"]["type"], "youtube_video")
        self.assertEqual(result["source"]["platform"], "youtube")
        self.assertEqual(result["source"]["video_id"], "0M7EXtYko04")
        self.assertEqual(result["source"]["title"], "Verified title")
        self.assertEqual(result["source"]["creator"], "Verified channel")
        self.assertEqual(result["source"]["capture_job"], "a" * 32)
        self.assertTrue(result["source"]["capture_integrity"]["full_audio_video_decode"])
        self.assertTrue(result["privacy"]["remote_processing_allowed"])
        self.assertEqual(result["transcription"]["status"], "complete")
        self.assertEqual(result["visual_analysis"]["status"], "complete")
        self.assertEqual(result["status"], "complete")

    def test_captured_media_that_changed_after_capture_is_refused(self):
        # Must fail for every platform: analysis binds to the SHA-256 in the capture record.
        module = load(ROOT / "scripts/extract_video_info.py")
        with tempfile.TemporaryDirectory() as directory:
            media = Path(directory) / "7700306112087723314.mp4"
            media.write_bytes(b"changed bytes")
            source = {"platform": "douyin", "kind": "video", "file": str(media), "sha256": "0" * 64}
            media_info = {"duration_seconds": 1.0, "size_bytes": 13, "has_video": True, "has_audio": True}
            with (
                patch.object(module, "capture_url", return_value=source),
                patch.object(module, "probe_media", return_value={}),
                patch.object(module, "validate_media_info", return_value=media_info),
                patch.object(module, "verify_full_decode"),
                patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]),
                self.assertRaisesRegex(RuntimeError, "changed after capture"),
            ):
                module.extract_video_info("https://www.douyin.com/video/7700306112087723314")


class ShortVisualSheetTests(unittest.TestCase):
    def test_contact_sheet_preserves_portrait_aspect_ratio_and_checks_space(self):
        module = load(ROOT / "scripts/extract_video_info.py")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def make_frames(command, timeout=None):
                target = Path(command[-1])
                if target.name == "frame_%04d.jpg":
                    for index in range(1, 3):
                        make_jpeg(target.with_name(f"frame_{index:04d}.jpg"))
                elif target.name == "frame_end.jpg":
                    make_jpeg(target)
                return types.SimpleNamespace(returncode=0)

            with patch.object(module, "_run", side_effect=make_frames):
                sheets, count = module._make_frame_sheets(root / "source.mp4", 20, root / "work", 10)
            self.assertEqual(count, 3)
            outside = pixel_at(sheets[0]["path"], 100, 200)
            center = pixel_at(sheets[0]["path"], 320, 200)
            self.assertGreater(outside[0], 220)
            self.assertGreater(center[0], 180)
            self.assertLess(center[1], 100)

            frame = root / "work" / "frames" / "frame_0001.jpg"
            output = root / "work" / "protocol-checked.jpg"
            with patch.object(module.subprocess, "run", wraps=subprocess.run) as run:
                module.make_contact_sheet([frame], output)
            command = run.call_args.args[0]
            input_index = command.index("-i")
            self.assertEqual(command[input_index - 2:input_index], ["-protocol_whitelist", "file,pipe"])
            self.assertEqual(command[input_index + 1], str(frame.resolve()))

            with patch.object(module.shutil, "disk_usage", return_value=types.SimpleNamespace(
                free=256 * 1024 * 1024,
            )), self.assertRaisesRegex(OSError, "Insufficient free space"):
                module._ensure_analysis_space(root, 1, "testing low space")


class CaptureTests(unittest.TestCase):
    def run_tiktok(self, states, responses, final_url=None):
        collector = load(ROOT / "scripts/capture-post.py")
        page = types.SimpleNamespace(
            url=final_url or "https://www.tiktok.com/@author/video/222",
            goto=AsyncMock(), wait_for_timeout=AsyncMock(), evaluate=AsyncMock(return_value=states),
        )
        request = types.SimpleNamespace(get=AsyncMock(side_effect=responses))
        context = types.SimpleNamespace(new_page=AsyncMock(return_value=page), request=request)
        browser = types.SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock())
        playwright = types.SimpleNamespace(chromium=types.SimpleNamespace(launch=AsyncMock(return_value=browser)))

        class Manager:
            async def __aenter__(self):
                return playwright

            async def __aexit__(self, *args):
                pass

        async def get(_request_context, *args, **kwargs):
            return await request.get(*args, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(collector, "install_public_network_guard", AsyncMock()), patch.object(collector, "resolve_tiktok_url", AsyncMock(side_effect=lambda _ctx, value: value)), patch.object(collector, "guarded_get", get), patch.dict(sys.modules, {"playwright.async_api": types.SimpleNamespace(async_playwright=Manager)}):
                result = asyncio.run(collector.capture("https://www.tiktok.com/@author/video/222", directory))
        return result, request

    def test_full_collector_downloads_only_requested_post_media(self):
        response = types.SimpleNamespace(ok=True, body=AsyncMock(return_value=b"\x00" * 4 + b"ftyp" + b"x" * 100001))
        result, request = self.run_tiktok([{"items": [
            {"id": "111", "video": {"playAddr": "https://v16.tiktokcdn.com/wrong.mp4"}},
            {"id": "222", "video": {"playAddr": "https://v16.tiktokcdn.com/right.mp4"}},
        ]}], [response])
        self.assertTrue(result["ok"])
        self.assertTrue(result["media_source_verified"])
        self.assertEqual(request.get.await_args.args[0], "https://v16.tiktokcdn.com/right.mp4")

    def test_tiktok_off_platform_redirect_returns_a_structured_failure(self):
        result, request = self.run_tiktok([], [], final_url="https://example.com/feed")
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "failed")
        self.assertIn("redirect", result["error"])
        request.get.assert_not_awaited()

    def test_collectors_retain_live_download_protections(self):
        for name in ("capture-post.py", "capture-douyin.py"):
            collector = load(ROOT / "scripts" / name)
            self.assertTrue(callable(getattr(collector, "guarded_get", None)), name)
            self.assertTrue(callable(getattr(collector, "install_public_network_guard", None)), name)
            self.assertTrue(callable(getattr(collector, "validate_capture_entry_url", None)), name)

    def test_tiktok_rejects_a_large_error_page_as_video(self):
        response = types.SimpleNamespace(ok=True, body=AsyncMock(return_value=b"x" * 100001))
        result, _ = self.run_tiktok([
            {"id": "222", "video": {"playAddr": "https://v16.tiktokcdn.com/right.mp4"}}
        ], [response])
        self.assertFalse(result["ok"])

    def test_collector_rejects_unverified_media(self):
        result, request = self.run_tiktok([
            {"id": "111", "video": {"playAddr": "https://v16.tiktokcdn.com/wrong.mp4"}}
        ], [types.SimpleNamespace(ok=False), types.SimpleNamespace(ok=False)])
        self.assertFalse(result["ok"])
        self.assertFalse(result["media_source_verified"])
        self.assertTrue(all("/embed/" in call.args[0] for call in request.get.await_args_list))

    def test_tiktok_carousel_retains_the_missing_slide(self):
        good = types.SimpleNamespace(ok=True, body=AsyncMock(return_value=b"x" * 10001))
        bad = types.SimpleNamespace(ok=False)
        result, _ = self.run_tiktok([{"id": "222", "imagePost": {"images": [
            {"imageURL": {"urlList": ["https://p16-sign.tiktokcdn.com/1"]}},
            {"imageURL": {"urlList": ["https://p16-sign.tiktokcdn.com/2"]}},
        ]}}], [good, bad])
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["missing_slides"], [2])

    def test_tiktok_carousel_continues_after_a_slide_timeout(self):
        good = types.SimpleNamespace(ok=True, body=AsyncMock(return_value=b"x" * 10001))
        result, request = self.run_tiktok([{"id": "222", "imagePost": {"images": [
            {"imageURL": {"urlList": ["https://p16-sign.tiktokcdn.com/1"]}},
            {"imageURL": {"urlList": ["https://p16-sign.tiktokcdn.com/2"]}},
            {"imageURL": {"urlList": ["https://p16-sign.tiktokcdn.com/3"]}},
        ]}}], [good, TimeoutError("timed out"), good])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["downloaded_count"], 2)
        self.assertEqual(result["missing_slides"], [2])
        self.assertEqual(request.get.await_count, 3)

    def test_tiktok_embed_preserves_html_entities_in_raw_json(self):
        collector = load(ROOT / "scripts/capture-post.py")
        data = {"id": "222", "desc": "Use &quot;hello&quot; as the example.",
                "video": {"playAddr": "https://v16.tiktokcdn.com/222.mp4"}}
        parser = collector._StateParser()
        parser.feed("<script>" + json.dumps(data) + "</script>")
        self.assertEqual(parser.states, [data])

    def test_tiktok_prunes_stale_generated_carousel_images(self):
        collector = load(ROOT / "scripts/capture-post.py")
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "222_0.webp"
            image.write_bytes(b"image")
            os.utime(image, (0, 0))
            self.assertEqual(collector.prune(directory), (1, 5))
            self.assertFalse(image.exists())

    def test_tiktok_selects_requested_post_instead_of_first_recommendation(self):
        capture = load(ROOT / "scripts/capture-post.py")
        states = [{"items": [
            {"id": "111", "video": {"playAddr": "https://v16.tiktokcdn.com/wrong.mp4"}},
            {"id": "222", "desc": "Requested", "author": {"uniqueId": "author"},
             "video": {"playAddr": "https://v16.tiktokcdn.com/right.mp4"}},
        ]}]
        post = capture.post_from_states(states, "222")
        self.assertEqual(capture.video_urls(post), ["https://v16.tiktokcdn.com/right.mp4"])
        self.assertIsNone(capture.post_from_states(states, "333"))

    def test_tiktok_embed_item_metadata_proves_identity(self):
        capture = load(ROOT / "scripts/capture-post.py")
        post = capture.post_from_states([{"videoData": {"itemInfos": {
            "id": "222", "text": "caption", "video": {"urls": ["https://v16.tiktokcdn.com/222.mp4"]}
        }}}], "222")
        self.assertEqual(capture.video_urls(post), ["https://v16.tiktokcdn.com/222.mp4"])

    def test_tiktok_media_urls_must_be_https_on_tiktok_hosts(self):
        capture = load(ROOT / "scripts/capture-post.py")
        post = {"video": {"playAddr": [
            "https://cdn.example/a.mp4", "http://v16.tiktokcdn.com/b.mp4",
            "https://tiktokcdn.com.evil.example/c.mp4", "https://v19.tiktokv.com/d.mp4",
        ]}}
        self.assertEqual(capture.video_urls(post), ["https://v19.tiktokv.com/d.mp4"])

    def test_tiktok_short_link_resolution_walks_redirects_on_tiktok_hosts(self):
        capture = load(ROOT / "scripts/capture-post.py")
        final = "https://www.tiktok.com/@author/video/222"
        responses = [
            types.SimpleNamespace(status=301, headers={"location": "/t/ZTabc/"}),
            types.SimpleNamespace(status=302, headers={"location": final}),
            types.SimpleNamespace(status=200, headers={}),
        ]
        request = types.SimpleNamespace(get=AsyncMock(side_effect=responses))
        with patch.object(capture, "check_public_web_url", AsyncMock(return_value=True)):
            resolved = asyncio.run(capture.resolve_tiktok_url(request, "https://vm.tiktok.com/ZTabc/"))
        self.assertEqual(resolved, final)
        self.assertEqual([call.args[0] for call in request.get.await_args_list],
                         ["https://vm.tiktok.com/ZTabc/", "https://vm.tiktok.com/t/ZTabc/", final])

    def test_tiktok_short_link_off_platform_redirect_is_rejected_before_following(self):
        capture = load(ROOT / "scripts/capture-post.py")
        request = types.SimpleNamespace(get=AsyncMock(side_effect=[
            types.SimpleNamespace(status=302, headers={"location": "https://example.com/feed"}),
        ]))
        with patch.object(capture, "check_public_web_url", AsyncMock(return_value=True)):
            with self.assertRaises(ValueError):
                asyncio.run(capture.resolve_tiktok_url(request, "https://vm.tiktok.com/ZTabc/"))
        self.assertEqual(request.get.await_count, 1)

    def test_tiktok_short_link_to_non_public_destination_is_not_requested(self):
        capture = load(ROOT / "scripts/capture-post.py")
        request = types.SimpleNamespace(get=AsyncMock())
        with patch.object(capture, "check_public_web_url", AsyncMock(return_value=False)):
            with self.assertRaises(ValueError):
                asyncio.run(capture.resolve_tiktok_url(request, "https://vm.tiktok.com/ZTabc/"))
        request.get.assert_not_awaited()

    def test_douyin_partial_carousel_is_a_partial_result_with_missing_slide(self):
        capture = load(ROOT / "scripts/capture-douyin.py")
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(capture, "_download", AsyncMock(side_effect=[10001, 0, 10001])):
                result = asyncio.run(capture.download_slides(
                    None, [["https://cdn/1"], ["https://cdn/2"], ["https://cdn/3"]],
                    "https://www.douyin.com/note/222", directory, "222", expected_count_known=True,
                ))
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["expected_count"], 3)
        self.assertEqual(result["downloaded_count"], 2)
        self.assertEqual(result["missing_slides"], [2])
        self.assertEqual([slide["slide"] for slide in result["slides"]], [1, 2, 3])

    def test_unknown_carousel_total_cannot_claim_complete(self):
        capture = load(ROOT / "scripts/capture-douyin.py")
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(capture, "_download", AsyncMock(return_value=10001)):
                result = asyncio.run(capture.download_slides(
                    None, [["https://cdn/1"]], "https://www.douyin.com/note/222",
                    directory, "222", expected_count_known=False,
                ))
        self.assertFalse(result["ok"])
        self.assertIsNone(result["expected_count"])


if __name__ == "__main__":
    unittest.main()
