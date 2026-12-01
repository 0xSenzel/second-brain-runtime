"""YouTube URL, downloader, network, size, and service contracts."""
import importlib.util
import contextlib
import io
import json
import os
import shutil
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
VIDEO_ID = "0M7EXtYko04"


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
        spec.loader.exec_module(module)
    return module


class YouTubeUrlTests(unittest.TestCase):
    def setUp(self):
        self.urls = load(ROOT / "scripts/youtube_urls.py")

    def test_supported_one_video_forms_keep_the_requested_id(self):
        for url in (
            f"https://www.youtube.com/watch?v={VIDEO_ID}",
            f"https://youtu.be/{VIDEO_ID}",
            f"https://www.youtube.com/shorts/{VIDEO_ID}",
            f"https://www.youtube.com/embed/{VIDEO_ID}",
            f"https://www.youtube.com/live/{VIDEO_ID}",
            f"https://www.youtube.com/watch?v={VIDEO_ID}&list=PL123",
        ):
            with self.subTest(url=url):
                result = self.urls.parse_youtube_url(url)
                self.assertEqual(result["video_id"], VIDEO_ID)
                self.assertEqual(result["canonical_url"], f"https://www.youtube.com/watch?v={VIDEO_ID}")

    def test_rejects_untrusted_hosts_credentials_ports_and_bad_ids(self):
        invalid = (
            "http://www.youtube.com/watch?v=" + VIDEO_ID,
            "https://youtube.com.evil.example/watch?v=" + VIDEO_ID,
            "https://user:pass@www.youtube.com/watch?v=" + VIDEO_ID,
            "https://www.youtube.com:8443/watch?v=" + VIDEO_ID,
            "https://www.youtube.com/watch?v=short",
            "https://www.youtube.com/watch?v=" + VIDEO_ID + "&v=" + VIDEO_ID,
        )
        for url in invalid:
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.urls.parse_youtube_url(url)

    def test_rejects_playlist_only_but_uses_the_video_in_watch_playlist_links(self):
        with self.assertRaisesRegex(self.urls.YouTubeUrlError, "playlists"):
            self.urls.parse_youtube_url("https://www.youtube.com/playlist?list=PL123")
        self.assertEqual(
            self.urls.parse_youtube_url(f"https://www.youtube.com/watch?v={VIDEO_ID}&list=PL123")["video_id"],
            VIDEO_ID,
        )


class YouTubeEgressTests(unittest.TestCase):
    def setUp(self):
        self.egress = load(ROOT / "scripts/youtube_egress.py")

    def test_dns_policy_pins_only_public_youtube_addresses(self):
        public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        resolver = lambda *_args, **_kwargs: public
        self.assertEqual(
            self.egress.resolve_public_addresses("r1---sn.googlevideo.com", resolver=resolver),
            [(socket.AF_INET, "93.184.216.34")],
        )
        mixed = public + [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with self.assertRaisesRegex(self.egress.EgressPolicyError, "non-public"):
            self.egress.resolve_public_addresses("www.youtube.com", resolver=lambda *_a, **_k: mixed)
        with self.assertRaises(self.egress.EgressPolicyError):
            self.egress.resolve_public_addresses("metadata.google.internal", resolver=resolver)
        with self.assertRaises(self.egress.EgressPolicyError):
            self.egress.resolve_public_addresses("www.youtube.com", port=8443, resolver=resolver)

    def test_connect_authority_rejects_paths_userinfo_and_non_https_ports(self):
        self.assertEqual(self.egress.parse_connect_authority("www.youtube.com:443"), ("www.youtube.com", 443))
        for authority in ("user@www.youtube.com:443", "127.0.0.1:443", "youtube.com:80", "youtube.com:443/path"):
            with self.subTest(authority=authority), self.assertRaises(self.egress.EgressPolicyError):
                self.egress.parse_connect_authority(authority)

    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL is required to create the local TLS fixture")
    def test_proxy_relays_a_real_local_tls_session_without_terminating_tls(self):
        with tempfile.TemporaryDirectory() as folder:
            cert = Path(folder) / "cert.pem"
            key = Path(folder) / "key.pem"
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-keyout", str(key), "-out", str(cert), "-subj", "/CN=www.youtube.com",
            ], check=True, capture_output=True)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certfile=cert, keyfile=key)

            class TLSHandler(socketserver.BaseRequestHandler):
                def handle(self):
                    with context.wrap_socket(self.request, server_side=True) as stream:
                        request = stream.recv(4096)
                        if request.startswith(b"GET /capture-test "):
                            body = b"tunnel-ok"
                            stream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\nConnection: close\r\n\r\n" + body)

            try:
                upstream = socketserver.ThreadingTCPServer(("127.0.0.1", 0), TLSHandler)
            except PermissionError:
                self.skipTest("the local sandbox blocks loopback listeners")
            upstream.daemon_threads = True
            upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
            upstream_thread.start()
            self.addCleanup(upstream.server_close)
            self.addCleanup(upstream.shutdown)

            def local_connector(host, port):
                self.assertEqual(host, "www.youtube.com")
                self.assertEqual(port, 443)
                return socket.create_connection(("127.0.0.1", upstream.server_address[1]), timeout=5)

            with self.egress.YouTubeEgressProxy(connect_target=local_connector) as proxy:
                client = socket.create_connection(("127.0.0.1", int(proxy.url.rsplit(":", 1)[1])), timeout=5)
                client.sendall(b"CONNECT www.youtube.com:443 HTTP/1.1\r\nHost: www.youtube.com:443\r\n\r\n")
                response = b""
                while b"\r\n\r\n" not in response:
                    response += client.recv(4096)
                self.assertTrue(response.startswith(b"HTTP/1.1 200"))
                secure = ssl._create_unverified_context().wrap_socket(client, server_hostname="www.youtube.com")
                secure.sendall(b"GET /capture-test HTTP/1.1\r\nHost: www.youtube.com\r\nConnection: close\r\n\r\n")
                body = bytearray()
                while True:
                    chunk = secure.recv(4096)
                    if not chunk:
                        break
                    body.extend(chunk)
                secure.close()
                self.assertIn(b"HTTP/1.1 200 OK", body)
                self.assertTrue(body.endswith(b"tunnel-ok"))

    @unittest.skipUnless(importlib.util.find_spec("yt_dlp"), "the pinned yt-dlp package is required")
    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL is required to create the local TLS fixture")
    def test_real_yt_dlp_redirect_cannot_bypass_proxy_to_loopback(self):
        worker = load(ROOT / "scripts/capture_youtube.py")
        import yt_dlp

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cert, key = root / "cert.pem", root / "key.pem"
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-keyout", str(key), "-out", str(cert), "-subj", "/CN=www.youtube.com",
            ], check=True, capture_output=True)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certfile=cert, keyfile=key)
            requests = []

            class RedirectHandler(socketserver.BaseRequestHandler):
                def handle(self):
                    requests.append(self.client_address)
                    with context.wrap_socket(self.request, server_side=True) as stream:
                        stream.recv(4096)
                        location = f"https://127.0.0.1:{upstream.server_address[1]}/private"
                        stream.sendall((
                            "HTTP/1.1 302 Found\r\nLocation: " + location
                            + "\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                        ).encode("ascii"))

            try:
                upstream = socketserver.ThreadingTCPServer(("127.0.0.1", 0), RedirectHandler)
            except PermissionError:
                self.skipTest("the local sandbox blocks loopback listeners")
            upstream.daemon_threads = True
            thread = threading.Thread(target=upstream.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(upstream.server_close)
            self.addCleanup(upstream.shutdown)
            connections = []

            def local_connector(host, port):
                connections.append((host, port))
                self.assertEqual((host, port), ("www.youtube.com", 443))
                return socket.create_connection(upstream.server_address, timeout=5)

            with self.egress.YouTubeEgressProxy(connect_target=local_connector) as proxy, \
                 patch.dict(os.environ, {
                     "HTTPS_PROXY": "http://attacker.invalid:8080",
                     "https_proxy": "http://attacker.invalid:8080",
                     "NO_PROXY": "127.0.0.1,*", "no_proxy": "127.0.0.1,*",
                 }):
                worker.clear_proxy_environment()
                self.assertFalse(any(key.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
                                     for key in os.environ))
                ffmpeg = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
                deno = shutil.which("deno") or "/usr/local/bin/deno"
                options = worker.downloader_options(root, proxy.url, ffmpeg, deno)
                # The fixture uses a self-signed local certificate; keep production TLS policy intact.
                options["nocheckcertificate"] = True
                options["progress_hooks"] = [lambda _status: None]
                options["postprocessor_hooks"] = [lambda _event: None]
                with yt_dlp.YoutubeDL(options) as downloader:
                    with self.assertRaises(Exception):
                        downloader.urlopen(yt_dlp.networking.Request(
                            "https://www.youtube.com/capture-redirect-test",
                        ))

            self.assertEqual(len(connections), 1)
            self.assertEqual(connections, [("www.youtube.com", 443)])
            self.assertEqual(len(requests), 1, "the redirect reached the private TLS fixture directly")
            self.assertIsNotNone(proxy.last_block)


class YouTubeDownloaderPolicyTests(unittest.TestCase):
    def setUp(self):
        self.worker = load(ROOT / "scripts/capture_youtube.py")

    def test_metadata_rejects_wrong_identity_private_and_live_content(self):
        public = {"id": VIDEO_ID, "availability": "public", "duration": 12,
                  "live_status": "not_live", "formats": [{"format_id": "18"}]}
        self.assertEqual(self.worker.validate_metadata(public, VIDEO_ID), 12.0)
        with self.assertRaisesRegex(self.worker.CaptureRejected, "different video"):
            self.worker.validate_metadata({**public, "id": "abcdefghijk"}, VIDEO_ID)
        with self.assertRaisesRegex(self.worker.CaptureRejected, "publicly available"):
            self.worker.validate_metadata({**public, "availability": "private"}, VIDEO_ID)
        with self.assertRaisesRegex(self.worker.CaptureRejected, "Active"):
            self.worker.validate_metadata({**public, "live_status": "is_live", "is_live": True}, VIDEO_ID)
        with self.assertRaisesRegex(self.worker.CaptureRejected, "playlists"):
            self.worker.validate_metadata({**public, "_type": "playlist", "entries": []}, VIDEO_ID)

    def test_runtime_check_accepts_package_manager_version_normalization(self):
        versions = {"yt-dlp": "2026.8.19", "yt-dlp-ejs": "0.8.0"}
        with patch.object(self.worker.importlib.metadata, "version", side_effect=versions.__getitem__), \
             patch.object(self.worker.shutil, "which", return_value="/usr/local/bin/deno"), \
             patch.object(self.worker.subprocess, "run", return_value=types.SimpleNamespace(
                 stdout="deno 2.9.8 (stable, release, aarch64-unknown-linux-gnu)")):
            result = self.worker.runtime_versions()
        self.assertEqual(result["yt_dlp"], "2026.8.19")
        self.assertEqual(result["yt_dlp_ejs"], "0.8.0")
        self.assertEqual(result["deno"], "2.9.8")

    @classmethod
    def setUpClass(cls):
        cls.fixture_dir = tempfile.TemporaryDirectory()
        cls.fixture_root = Path(cls.fixture_dir.name)
        cls.av_fixture = cls.fixture_root / "audio-video.mp4"
        cls.video_fixture = cls.fixture_root / "video-only.mp4"
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise unittest.SkipTest("FFmpeg is required for capture integration fixtures")
        subprocess.run([
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=160x120:r=8:d=1",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-t", "1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
            str(cls.av_fixture),
        ], check=True, capture_output=True)
        subprocess.run([
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=160x120:r=8:d=1", "-t", "1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(cls.video_fixture),
        ], check=True, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        cls.fixture_dir.cleanup()

    def run_capture_fixture(self, *, metadata_id=VIDEO_ID, result_id=VIDEO_ID,
                            metadata_duration=1.0, fixture=None, decode_failure=False,
                            metadata_error=None):
        extract_video_info = load(ROOT / "scripts/extract_video_info.py")

        captured = {}
        fixture = fixture or self.av_fixture

        class FakeYoutubeDL:
            def __init__(self, params):
                self.params = params
                captured["params"] = params

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, url, *, download):
                captured["metadata_url"] = url
                captured["download_metadata"] = download
                if metadata_error:
                    raise RuntimeError(metadata_error)
                return {
                    "id": metadata_id, "availability": "public", "is_private": False,
                    "age_limit": 0, "duration": metadata_duration,
                    "live_status": "not_live", "title": "Fixture title",
                    "channel": "Fixture creator", "formats": [{"format_id": "video"}],
                }

            def process_ie_result(self, info, *, download):
                captured["download"] = download
                target = Path(self.params["paths"]["home"]) / f"{result_id}.mp4"
                shutil.copyfile(fixture, target)
                for hook in self.params["progress_hooks"]:
                    hook({"status": "downloading", "downloaded_bytes": target.stat().st_size,
                          "total_bytes": target.stat().st_size})
                    hook({"status": "finished", "downloaded_bytes": target.stat().st_size,
                          "total_bytes": target.stat().st_size})
                return {"id": result_id, "filepath": str(target), "title": "Fixture title",
                        "channel": "Fixture creator"}

        class LocalProxy:
            url = "http://127.0.0.1:3128"
            last_block = None

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        real_which = shutil.which
        def which(name):
            if name == "deno":
                return "/usr/local/bin/deno"
            return real_which(name)

        extractor_patches = [
            patch.dict(sys.modules, {"yt_dlp": types.SimpleNamespace(YoutubeDL=FakeYoutubeDL),
                                     "extract_video_info": extract_video_info}),
            patch.object(self.worker, "runtime_versions", return_value={
                "yt_dlp": "2026.08.19", "yt_dlp_ejs": "0.8.0", "deno": "2.9.8",
            }),
            patch.object(self.worker, "YouTubeEgressProxy", LocalProxy),
            patch.object(self.worker.shutil, "which", side_effect=which),
        ]
        if decode_failure:
            extractor_patches.append(patch.object(extract_video_info, "verify_full_decode",
                                                  side_effect=RuntimeError("truncated fixture")))
        with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
            for item in extractor_patches:
                stack.enter_context(item)
            diagnostics = io.StringIO()
            with contextlib.redirect_stderr(diagnostics):
                result = self.worker.capture(f"https://youtu.be/{VIDEO_ID}", Path(folder), Path(folder) / "progress")
            captured["diagnostics"] = diagnostics.getvalue()
            return result, captured

    def test_capture_runs_the_downloader_and_verifies_a_real_audio_video_file(self):
        result, captured = self.run_capture_fixture()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["video_id"], VIDEO_ID)
        self.assertEqual(result["creator"], "Fixture creator")
        self.assertTrue(result["integrity"]["has_audio"])
        self.assertTrue(result["integrity"]["has_video"])
        self.assertTrue(result["integrity"]["full_audio_video_decode"])
        self.assertTrue(captured["metadata_url"].endswith(VIDEO_ID))
        self.assertFalse(captured["download_metadata"])
        self.assertTrue(captured["download"])
        options = captured["params"]
        self.assertTrue(options["ignoreconfig"])
        self.assertEqual(options["allowed_extractors"], [r"(?i)^youtube$"])
        self.assertEqual(options["remote_components"], set())
        self.assertEqual(options["plugin_dirs"], [])
        self.assertEqual(options["js_runtimes"], {"deno": {"path": "/usr/local/bin/deno"}})
        self.assertEqual(options["proxy"], "http://127.0.0.1:3128")
        self.assertIn("height<=1080", options["format"])
        self.assertTrue(options["noplaylist"])
        self.assertIsNone(options["external_downloader"])
        self.assertEqual(options["buffersize"], 64 * 1024)
        self.assertTrue(options["noresizebuffer"])
        self.assertEqual(options["merge_output_format"], "mp4/mkv")
        self.assertIn("merger+ffmpeg_o", options["postprocessor_args"])
        self.assertEqual(options["retries"], 1)

    def test_capture_rejects_missing_audio_duration_mismatch_wrong_identity_and_decode_failure(self):
        missing_audio, _ = self.run_capture_fixture(fixture=self.video_fixture)
        self.assertFalse(missing_audio["ok"])
        self.assertEqual(missing_audio["error_code"], "missing_audio")

        duration, _ = self.run_capture_fixture(metadata_duration=3.0)
        self.assertFalse(duration["ok"])
        self.assertEqual(duration["error_code"], "duration_mismatch")

        identity, _ = self.run_capture_fixture(result_id="abcdefghijk")
        self.assertFalse(identity["ok"])
        self.assertEqual(identity["error_code"], "video_id_mismatch")

        decode, _ = self.run_capture_fixture(decode_failure=True)
        self.assertFalse(decode["ok"])
        self.assertEqual(decode["error_code"], "decode_failed")

    def test_worker_records_safe_private_failure_stage_without_signed_urls(self):
        result, captured = self.run_capture_fixture(
            metadata_error="request failed for https://media.example/video?sig=private-token",
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_stage"], "metadata")
        self.assertNotIn("private-token", json.dumps(result))
        self.assertIn('"capture_stage":"metadata"', captured["diagnostics"])
        self.assertIn('"error_type":"RuntimeError"', captured["diagnostics"])
        self.assertIn('"error_code":"capture_failed"', captured["diagnostics"])
        self.assertNotIn("private-token", captured["diagnostics"])
        self.assertNotIn("https://", captured["diagnostics"])

    def test_size_budget_detects_unknown_length_download_growth(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            budget = self.worker.SizeBudget(directory, block_size=64, temporary_max=1024)
            (directory / "video.part").write_bytes(b"x" * (1024 - 64 + 1))
            with self.assertRaises(self.worker.SizeLimitExceeded):
                budget.check_download_progress({"status": "downloading"})

    def test_merge_output_has_its_own_cap_and_restores_after_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            (directory / "video.part").write_bytes(b"v" * 30)
            (directory / "audio.part").write_bytes(b"a" * 20)
            budget = self.worker.SizeBudget(directory, maximum=1000)
            before = self.worker.resource.getrlimit(self.worker.resource.RLIMIT_FSIZE)
            fake = type("YDL", (), {"params": {"postprocessor_args": {}}})()
            budget.postprocess(fake, {"postprocessor": "Merger", "status": "started"})
            args = fake.params["postprocessor_args"]["merger+ffmpeg_o"]
            self.assertLessEqual(int(args[-1]), 1000)
            self.assertGreater(int(args[-1]), 0)
            self.assertEqual(self.worker.resource.getrlimit(self.worker.resource.RLIMIT_FSIZE)[0], int(args[-1]))
            try:
                raise RuntimeError("simulated merge failure")
            except RuntimeError:
                budget.restore_merge_limit()
            self.assertEqual(self.worker.resource.getrlimit(self.worker.resource.RLIMIT_FSIZE), before)

    def test_temporary_and_final_media_have_separate_budgets(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            budget = self.worker.SizeBudget(directory, maximum=100, temporary_max=100)
            (directory / "video.f137.mp4.part").write_bytes(b"v" * 101)
            with self.assertRaises(self.worker.SizeLimitExceeded):
                budget.check_download_progress({"status": "downloading"})
            (directory / "video.f137.mp4.part").unlink()
            (directory / "final.mp4").write_bytes(b"v" * 101)
            with self.assertRaises(self.worker.SizeLimitExceeded):
                budget.check_download_progress({"status": "downloading"})

    def test_error_codes_are_stable_and_do_not_echo_signed_urls(self):
        self.assertEqual(self.worker.classify_error(RuntimeError("HTTP Error 429: https://cdn/x?sig=secret"))[0], "rate_limited")
        self.assertEqual(self.worker.classify_error(RuntimeError("Sign in to confirm you're not a bot"))[0], "request_blocked")
        self.assertEqual(self.worker.classify_error(RuntimeError("Sign in required for this private video"))[0], "access_required")
        self.assertEqual(self.worker.classify_error(RuntimeError("HTTP Error 403: Sign in required"))[0], "access_required")
        self.assertEqual(self.worker.classify_error(RuntimeError("HTTP Error 403: Forbidden"))[0], "request_blocked")
        proxy = type("Proxy", (), {"last_block": "non-public address"})()
        code, message = self.worker.classify_error(RuntimeError("https://cdn/x?sig=secret"), proxy)
        self.assertEqual(code, "network_policy_blocked")
        self.assertNotIn("secret", message)


class YouTubeServiceTests(unittest.TestCase):
    def setUp(self):
        self.service = load(ROOT / "scripts/capture_service.py")
        self.client = load(ROOT / "scripts/capture_remote.py")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_youtube_route_starts_one_saved_job_and_client_keeps_platform(self):
        jobs = self.service.CaptureJobs(
            self.root / "state", self.root / "media",
            runner=lambda *_args: {"ok": False, "status": "failed", "platform": "youtube",
                                   "error_code": "rate_limited", "error": "YouTube limited this request."},
        )
        job = jobs.submit(f"https://youtu.be/{VIDEO_ID}")
        self.assertEqual(job["platform"], "youtube")
        for _ in range(1000):
            result = jobs.get(job["id"])
            # The worker thread may not have picked the job up yet ("queued").
            if result["status"] not in {"queued", "running"}:
                break
            time.sleep(0.01)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["result"]["error_code"], "rate_limited")

    def test_service_accepts_verified_youtube_result_and_rejects_identity_or_decode_gaps(self):
        media = self.root / f"{VIDEO_ID}.mp4"
        media.write_bytes(b"video")
        result = {
            "ok": True, "status": "complete", "platform": "youtube", "kind": "video",
            "submitted_url": f"https://youtu.be/{VIDEO_ID}",
            "canonical_url": f"https://www.youtube.com/watch?v={VIDEO_ID}",
            "video_id": VIDEO_ID, "availability": "public", "media_source_verified": True,
            "post_metadata_verified": True,
            "source_verification": "matched-youtube-video-id-duration-full-audio-video-decode",
            "duration_s": 10.0, "media_duration_s": 10.0, "height": 720,
            "file": str(media), "bytes": 5,
            "integrity": {"requested_video_id": VIDEO_ID, "extracted_video_id": VIDEO_ID,
                          "video_id_matches": True, "full_audio_video_decode": True,
                          "has_audio": True, "has_video": True,
                          "duration_matches_metadata": True},
        }
        self.service.validate_result(result, self.root, f"https://youtu.be/{VIDEO_ID}")
        result["integrity"]["full_audio_video_decode"] = False
        with self.assertRaisesRegex(ValueError, "full decode"):
            self.service.validate_result(result, self.root, f"https://youtu.be/{VIDEO_ID}")
        result["integrity"]["full_audio_video_decode"] = True
        result["video_id"] = "abcdefghijk"
        with self.assertRaisesRegex(ValueError, "IDs"):
            self.service.validate_result(result, self.root, f"https://youtu.be/{VIDEO_ID}")

    def test_api_rejects_a_client_platform_mismatch_before_starting_job(self):
        jobs = self.service.CaptureJobs(self.root / "state", self.root / "media",
                                        runner=lambda *_args: self.fail("mismatched job must not start"))
        try:
            server = self.service.make_server(jobs, host="127.0.0.1", port=0)
        except PermissionError:
            self.skipTest("the local sandbox blocks loopback listeners")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = self.client.CaptureClient(f"http://127.0.0.1:{server.server_port}")
        with self.assertRaisesRegex(RuntimeError, "platform"):
            client.submit(f"https://youtu.be/{VIDEO_ID}", platform="douyin")
        self.assertIsNone(jobs.active)


if __name__ == "__main__":
    unittest.main()
