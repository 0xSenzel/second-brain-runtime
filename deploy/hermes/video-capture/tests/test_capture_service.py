"""Contracts for isolated capture jobs and the Hermes client."""
import importlib.util
import json
import subprocess
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
URL = "https://www.douyin.com/video/7700306112087723314"
VIDEO_ID = "0M7EXtYko04"


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
        spec.loader.exec_module(module)
    return module


class CaptureServiceTests(unittest.TestCase):
    def setUp(self):
        self.service = load("capture_service")
        self.client = load("capture_remote")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def jobs(self, runner):
        return self.service.CaptureJobs(self.root / "state", self.root / "media", runner=runner)

    def wait(self, jobs, job_id):
        for _ in range(1000):
            job = jobs.get(job_id)
            if job["status"] not in {"running", "queued"}:
                return job
            time.sleep(0.01)
        self.fail("capture worker did not finish")

    def test_one_capture_at_a_time_and_repeated_submit_reuses_active_job(self):
        started, release = threading.Event(), threading.Event()

        def runner(*args):
            started.set()
            release.wait(2)
            return {"ok": False, "status": "failed", "error": "test failure"}

        jobs = self.jobs(runner)
        job = jobs.submit(URL)
        self.assertTrue(started.wait(1))
        self.assertEqual(jobs.submit(URL)["id"], job["id"])
        queued = jobs.submit("https://www.douyin.com/video/222")
        self.assertEqual(queued["status"], "queued")
        release.set()
        self.assertEqual(self.wait(jobs, job["id"])["status"], "failed")
        self.assertEqual(self.wait(jobs, queued["id"])["status"], "failed")

    def test_concurrent_burst_keeps_one_capture_runner_active(self):
        active = peak = calls = 0
        guard = threading.Lock()
        release = threading.Event()

        def runner(*args):
            nonlocal active, peak, calls
            with guard:
                active += 1
                calls += 1
                peak = max(peak, active)
            release.wait(2)
            with guard:
                active -= 1
            return {"ok": False, "status": "failed", "error": "fixture"}

        jobs = self.jobs(runner)
        submitted = []
        barrier = threading.Barrier(5)

        def submit(index):
            barrier.wait()
            submitted.append(jobs.submit(f"https://www.douyin.com/video/{300 + index}"))

        threads = [threading.Thread(target=submit, args=(index,)) for index in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(2)
        for _ in range(1000):
            if active:
                break
            time.sleep(0.01)
        release.set()
        for job in submitted:
            self.wait(jobs, job["id"])
        self.assertEqual(peak, 1)
        self.assertEqual(calls, 5)

    def test_queued_and_active_cancellation_are_scoped_to_the_requested_job(self):
        started, release = threading.Event(), threading.Event()
        active_events = []

        def runner(url, outdir, progress, cancel_event=None):
            started.set()
            active_events.append(cancel_event)
            while not cancel_event.is_set() and not release.is_set():
                time.sleep(0.01)
            return {"ok": False, "status": "cancelled", "error_code": "cancelled", "error": "cancelled"}

        jobs = self.jobs(runner)
        active = jobs.submit(URL)
        self.assertTrue(started.wait(1))
        queued = jobs.submit("https://www.douyin.com/video/222")
        self.assertEqual(jobs.cancel(queued["id"])["status"], "cancelled")
        cancelled = jobs.cancel(active["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertTrue(active_events[0].is_set())
        self.assertEqual(jobs.pending, [])

    def test_active_worker_cancellation_stops_only_its_owned_process_group(self):
        real_popen = subprocess.Popen
        child_started = threading.Event()
        owned_children = []
        unrelated = real_popen([sys.executable, "-c", "import time; time.sleep(30)"],
                               start_new_session=True)
        def stop_unrelated():
            if unrelated.poll() is None:
                unrelated.terminate()
            unrelated.wait(timeout=3)
        self.addCleanup(stop_unrelated)

        def start_owned(_command, **kwargs):
            child = real_popen([sys.executable, "-c", "import time; time.sleep(30)"],
                               stdout=kwargs["stdout"], stderr=kwargs["stderr"],
                               start_new_session=kwargs["start_new_session"])
            owned_children.append(child)
            child_started.set()
            return child

        jobs = self.service.CaptureJobs(
            self.root / "state", self.root / "media", runner=self.service.run_capture,
        )
        with patch.object(self.service.subprocess, "Popen", side_effect=start_owned):
            job = jobs.submit("https://youtu.be/" + VIDEO_ID)
            self.assertTrue(child_started.wait(2))
            result = jobs.cancel(job["id"])
        self.assertEqual(result["status"], "cancelled")
        self.assertIsNotNone(owned_children[0].poll())
        self.assertIsNone(unrelated.poll())

    def test_short_link_alias_resolves_then_reuses_by_canonical_post_id(self):
        short = "https://v.douyin.com/xPT6-IlysBI/"
        post_id = "7700306112087723314"
        direct = f"https://www.douyin.com/video/{post_id}"
        def runner(url, outdir, progress):
            self.assertEqual(list(outdir.iterdir()), [])
            video = outdir / f"{post_id}.mp4"
            video.write_bytes(b"video")
            return {
                "ok": True, "status": "complete", "platform": "douyin", "kind": "video",
                "submitted_url": url, "post_id": post_id, "final_url": direct,
                "media_source_verified": True, "post_metadata_verified": True,
                "post_metadata_source": {"scheme": "https", "host": "www.douyin.com", "port": 443,
                                         "path": "/aweme/v1/web/aweme/detail"},
                "file": str(video), "bytes": 5, "duration_ms": 10000, "media_duration_s": 10.0,
                "source_verification": "matched-aweme-detail-media-full-decode",
                "media_source_field": "play_addr_h264", "media_source_scheme": "https",
                "media_download_scheme": "https", "media_source_host": "cdn.example",
                "media_download_host": "cdn.example",
                "integrity": {"full_decode": True, "duration_matches_post_metadata": True},
            }

        jobs = self.jobs(runner)
        original = jobs.submit(short)
        self.assertEqual(self.wait(jobs, original["id"])["status"], "complete")
        same_alias = jobs.submit(short)
        same_post = jobs.submit(direct)
        self.assertEqual(same_alias["id"], original["id"])
        self.assertEqual(same_post["id"], original["id"])
        self.assertTrue(same_post["reused"])
        self.assertEqual(jobs.get(original["id"])["canonical_id"], post_id)

    def test_unresolved_short_link_queries_do_not_collapse_into_one_capture(self):
        started, release = threading.Event(), threading.Event()

        def runner(*args):
            started.set()
            release.wait(2)
            return {"ok": False, "status": "failed", "error": "fixture"}

        jobs = self.jobs(runner)
        one = jobs.submit("https://v.douyin.com/xPT6-IlysBI/?modal_id=1")
        self.assertTrue(started.wait(1))
        two = jobs.submit("https://v.douyin.com/xPT6-IlysBI/?modal_id=2")
        self.assertNotEqual(one["id"], two["id"])
        release.set()
        self.assertEqual(self.wait(jobs, one["id"])["status"], "failed")
        self.assertEqual(self.wait(jobs, two["id"])["status"], "failed")

    def test_service_collector_contract_receives_an_empty_owned_output_directory(self):
        capture = load("capture_youtube")
        video_id = VIDEO_ID
        real_which = shutil.which
        ffmpeg = real_which("ffmpeg")
        fake_ytdlp = type("FakeYDL", (), {})

        class FakeYDL:
            def __init__(self, params):
                self.params = params
                self.home = Path(params["paths"]["home"])
                self.assert_empty()

            def assert_empty(self):
                if list(self.home.iterdir()):
                    raise AssertionError("service controls leaked into the collector output directory")

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, _url, download=False):
                return {"id": video_id, "duration": 1.0, "availability": "public",
                        "live_status": "not_live", "formats": [{}]}

            def process_ie_result(self, info, download=False):
                target = self.home / f"{video_id}.mp4"
                subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                                "-f", "lavfi", "-i", "color=c=black:s=160x120:r=10:d=1",
                                "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-shortest",
                                "-c:v", "libx264", "-c:a", "aac", str(target)], check=True,
                               capture_output=True)
                return {**info, "filepath": str(target), "channel": "Fixture"}

        class Proxy:
            url = "http://127.0.0.1:9"
            last_block = None
            def __enter__(self): return self
            def __exit__(self, *_args): return False

        jobs = self.service.CaptureJobs(self.root / "state", self.root / "media", runner=capture.capture)
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]), \
             patch.object(capture, "runtime_versions", return_value={"yt_dlp": "2026.8.19", "yt_dlp_ejs": "0.8.0", "deno": "2.9.8"}), \
             patch.object(capture, "YouTubeEgressProxy", Proxy), \
             patch.object(capture.shutil, "which", side_effect=lambda name: "/bin/true" if name == "deno" else real_which(name)), \
             patch.dict(sys.modules, {"yt_dlp": type("FakeModule", (), {"YoutubeDL": FakeYDL})()}):
            job = jobs.submit(f"https://youtu.be/{video_id}")
            result = self.wait(jobs, job["id"])
        self.assertEqual(result["status"], "complete")
        self.assertTrue(result["result"]["integrity"]["full_audio_video_decode"])
        self.assertEqual(len(result["result"]["sha256"]), 64)

    def test_invalid_urls_never_start_a_capture(self):
        jobs = self.jobs(lambda *args: self.fail("untrusted URL reached worker"))
        for url in ("http://douyin.com/video/222", "https://127.0.0.1/", "https://example.com/", "http://tiktok.com/video/222",
                    "https://tiktok.com.example.com/video/222"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                jobs.submit(url)

    def test_restart_marks_interrupted_job_failed_and_retains_progress(self):
        state = self.root / "state"
        job_dir = state / "jobs" / ("a" * 32)
        job_dir.mkdir(parents=True)
        (job_dir / "job.json").write_text(json.dumps({
            "id": "a" * 32, "status": "running", "url": URL, "created_at": time.time(),
        }))
        (job_dir / "progress.jsonl").write_text('{"stage":"full_decode"}\n')
        jobs = self.jobs(lambda *args: {})
        job = jobs.get("a" * 32)
        self.assertEqual(job["status"], "failed")
        self.assertIn("restart", job["error"])
        self.assertEqual(job["progress"]["stage"], "full_decode")

    def test_failed_capture_stays_failed_after_client_reconnect(self):
        jobs = self.jobs(lambda *args: {"ok": False, "status": "failed", "error": "no metadata"})
        job = jobs.submit(URL)
        self.wait(jobs, job["id"])
        reopened = self.jobs(lambda *args: {})
        self.assertEqual(reopened.get(job["id"])["result"]["error"], "no metadata")

    def test_job_id_cannot_escape_state_directory(self):
        jobs = self.jobs(lambda *args: {})
        for job_id in ("../secret", "", "a" * 31, "x" * 32):
            with self.assertRaises(ValueError):
                jobs.get(job_id)

    def test_http_client_can_reconnect_to_saved_job(self):
        jobs = self.jobs(lambda *args: {"ok": False, "status": "failed", "error": "test failure"})
        try:
            server = self.service.make_server(jobs, host="127.0.0.1", port=0)
        except PermissionError:
            self.skipTest("the local sandbox blocks loopback listeners")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = self.client.CaptureClient(f"http://127.0.0.1:{server.server_port}")
        job = client.submit(URL)
        self.wait(jobs, job["id"])
        # The job is saved before the worker loop re-checks its queue and clears
        # worker_running, so join the worker instead of racing that final step.
        for worker in [t for t in threading.enumerate() if t.name == "capture-queue"]:
            worker.join(timeout=10)
            self.assertFalse(worker.is_alive(), "capture worker did not exit")
        self.assertEqual(client.get(job["id"])["result"]["error"], "test failure")
        health = client.request("GET", "/health")
        self.assertEqual(health["status"], "ready")
        self.assertEqual(health["queued_jobs"], 0)
        self.assertFalse(health["worker_running"])

    def test_client_rejects_media_outside_shared_output_directory(self):
        with self.assertRaisesRegex(ValueError, "shared"):
            self.client.check_output({"file": "/etc/passwd"}, self.root / "media")

    def test_expiration_removes_only_completed_job_media(self):
        jobs = self.jobs(lambda *args: {})
        job_id = "b" * 32
        folder = jobs.media_root / job_id
        folder.mkdir()
        (folder / "video.mp4").write_bytes(b"video")
        unrelated = jobs.media_root / "retained.mp4"
        unrelated.write_bytes(b"retained")
        jobs.save({"id": job_id, "url": URL, "status": "complete", "owns_media": True,
                   "finished_at": time.time() - 7 * 3600})
        jobs.prune()
        self.assertFalse(folder.exists())
        self.assertTrue(unrelated.exists())
        self.assertEqual(jobs.get(job_id)["status"], "expired")

    def test_expiration_preserves_unknown_legacy_media_and_pinned_review_media(self):
        jobs = self.jobs(lambda *args: {})
        old_id = "e" * 32
        old = jobs.media_root / old_id
        old.mkdir()
        (old / "user-file.bin").write_bytes(b"keep")
        jobs.save({"id": old_id, "url": URL, "status": "complete",
                   "finished_at": time.time() - 7 * 3600})
        pinned_id = "f" * 32
        pinned = jobs.media_root / pinned_id
        pinned.mkdir()
        (pinned / "source.mp4").write_bytes(b"keep")
        jobs.save({"id": pinned_id, "url": URL, "status": "complete", "owns_media": True,
                   "pinned": True, "finished_at": time.time() - 7 * 3600})
        jobs.prune()
        self.assertTrue((old / "user-file.bin").is_file())
        self.assertTrue((pinned / "source.mp4").is_file())

    def test_capture_pins_are_owner_scoped_and_release_after_review_closes(self):
        jobs = self.jobs(lambda *args: {})
        job_id = "a" * 32
        folder = jobs.media_root / job_id
        folder.mkdir()
        media = folder / "7700306112087723314.mp4"
        media.write_bytes(b"verified capture")
        digest = self.service._sha256(media)
        result = {
            "ok": True, "status": "complete", "platform": "douyin", "kind": "video",
            "post_id": "7700306112087723314", "final_url": URL, "file": str(media),
            "sha256": digest, "source_verification": "matched-aweme-detail-media-full-decode",
            "media_source_verified": True, "post_metadata_verified": True,
            "integrity": {"full_decode": True, "sha256": digest},
        }
        jobs.save({"id": job_id, "url": URL, "platform": "douyin",
                   "canonical_id": result["post_id"], "status": "complete", "owns_media": True,
                   "result": result, "finished_at": time.time() - 7 * 3600})
        jobs.pin(job_id, "review one", "analysis:one")
        jobs.pin(job_id, "review two", "analysis:two")
        first = jobs.unpin(job_id, "analysis:one")
        self.assertTrue(first["pinned"])
        self.assertEqual(first["pin_owners"], ["analysis:two"])
        jobs.prune()
        self.assertTrue(media.is_file())
        final = jobs.unpin(job_id, "analysis:two")
        self.assertFalse(final["pinned"])
        self.assertFalse((folder / ".pinned-for-review").exists())
        jobs.prune()
        self.assertFalse(folder.exists())

    def test_youtube_worker_is_terminated_if_scratch_scan_fails(self):
        outdir = self.root / "media" / ("c" * 32)
        progress = self.root / "state" / "jobs" / ("c" * 32) / "progress.jsonl"
        outdir.mkdir(parents=True)
        progress.parent.mkdir(parents=True)

        class Child:
            pid = 123
            returncode = None
            finished = False

            def poll(self):
                return 0 if self.finished else None

            def wait(self, timeout=None):
                self.finished = True
                self.returncode = 0
                return 0

        child = Child()
        original_rglob = self.service.Path.rglob

        def fail_scan(path, pattern):
            if path == outdir:
                raise RuntimeError("simulated scratch scan failure")
            return original_rglob(path, pattern)

        with patch.object(self.service.subprocess, "Popen", return_value=child), \
             patch.object(self.service.os, "killpg") as killpg, \
             patch.object(self.service.Path, "rglob", fail_scan):
            with self.assertRaisesRegex(RuntimeError, "scratch scan"):
                self.service.run_capture(f"https://youtu.be/{VIDEO_ID}", outdir, progress)
        self.assertTrue(child.finished)
        killpg.assert_called_once_with(child.pid, self.service.signal.SIGTERM)

    def test_file_disappearing_during_youtube_scratch_scan_is_tolerated(self):
        outdir = self.root / "media" / ("d" * 32)
        progress = self.root / "state" / "jobs" / ("d" * 32) / "progress.jsonl"
        outdir.mkdir(parents=True)
        progress.parent.mkdir(parents=True)

        class Child:
            pid = 124
            returncode = None

            def __init__(self, output):
                self.output = output
                self.polls = 0

            def poll(self):
                self.polls += 1
                return None if self.polls == 1 else 0

        child = None

        def start_child(*_args, **kwargs):
            nonlocal child
            child = Child(kwargs["stdout"])
            child.output.write("{}")
            child.output.flush()
            return child

        original_rglob = self.service.Path.rglob

        def missing_scan(path, pattern):
            if path == outdir:
                raise FileNotFoundError("directory changed during scan")
            return original_rglob(path, pattern)

        with patch.object(self.service.subprocess, "Popen", side_effect=start_child), \
             patch.object(self.service.time, "sleep"), \
             patch.object(self.service.Path, "rglob", missing_scan):
            result = self.service.run_capture(f"https://youtu.be/{VIDEO_ID}", outdir, progress)
        self.assertEqual(result, {})
        self.assertEqual(child.returncode, None)

    def test_douyin_child_is_terminated_if_wait_loop_raises(self):
        outdir = self.root / "media" / ("e" * 32)
        progress = self.root / "state" / "jobs" / ("e" * 32) / "progress.jsonl"
        outdir.mkdir(parents=True)
        progress.parent.mkdir(parents=True)

        class Child:
            pid = 125
            returncode = None
            finished = False

            def poll(self):
                return 0 if self.finished else None

            def wait(self, timeout=None):
                self.finished = True
                self.returncode = 0
                return 0

        child = Child()
        with patch.object(self.service.subprocess, "Popen", return_value=child), \
             patch.object(self.service.os, "killpg") as killpg, \
             patch.object(self.service.time, "sleep", side_effect=RuntimeError("simulated wait failure")):
            with self.assertRaisesRegex(RuntimeError, "wait failure"):
                self.service.run_capture(URL, outdir, progress)
        self.assertTrue(child.finished)
        killpg.assert_called_once_with(child.pid, self.service.signal.SIGTERM)


class CaptureResultTests(unittest.TestCase):
    def setUp(self):
        self.service = load("capture_service")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.video = self.root / "7700306112087723314.mp4"
        self.video.write_bytes(b"video")
        self.result = {
            "ok": True, "status": "complete", "media_source_verified": True,
            "post_metadata_verified": True, "post_id": "7700306112087723314", "final_url": URL,
            "post_metadata_source": {"scheme": "https", "host": "www.douyin.com", "port": 443,
                                     "path": "/aweme/v1/web/aweme/detail"},
            "kind": "video", "file": str(self.video), "bytes": 5,
            "source_verification": "matched-aweme-detail-media-full-decode",
            "media_source_field": "play_addr_h264", "media_source_scheme": "https",
            "media_download_scheme": "https", "media_source_host": "cdn.example", "media_download_host": "cdn.example",
            "duration_ms": 10_000, "media_duration_s": 10.0,
            "integrity": {"full_decode": True, "duration_matches_post_metadata": True},
        }

    def test_accepts_only_existing_verified_media_for_the_matched_post(self):
        self.service.validate_result(self.result, self.root)
        self.result["post_id"] = "222"
        with self.assertRaisesRegex(ValueError, "IDs"):
            self.service.validate_result(self.result, self.root)

    def test_rejects_decode_or_duration_claim_without_matching_evidence(self):
        self.result["integrity"]["full_decode"] = False
        with self.assertRaises(ValueError):
            self.service.validate_result(self.result, self.root)
        self.result["integrity"]["full_decode"] = True
        self.result["media_duration_s"] = 20.0
        with self.assertRaisesRegex(ValueError, "duration"):
            self.service.validate_result(self.result, self.root)

    def test_rejects_untrusted_metadata_source_and_missing_media(self):
        self.result["post_metadata_source"]["host"] = "douyin.com.example.org"
        with self.assertRaisesRegex(ValueError, "endpoint"):
            self.service.validate_result(self.result, self.root)
        self.result["post_metadata_source"]["host"] = "www.douyin.com"
        self.video.unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            self.service.validate_result(self.result, self.root)



TIKTOK_URL = "https://vt.tiktok.com/ZSsmxvE6n/"
TIKTOK_POST = "7714074422688238887"


class TikTokCaptureServiceTests(unittest.TestCase):
    """TikTok uses the same isolated service, job IDs, and verification as Douyin."""
    setUp, jobs, wait = CaptureServiceTests.setUp, CaptureServiceTests.jobs, CaptureServiceTests.wait

    def tiktok_result(self, outdir, url=TIKTOK_URL, post_id=TIKTOK_POST, **changes):
        media = Path(outdir) / f"{post_id}.mp4"
        media.write_bytes(b"\0\0\0\x18ftypmp42" + b"x" * 200_000)
        result = {
            "ok": True, "status": "complete", "platform": "tiktok", "kind": "video",
            "url": url, "submitted_url": url, "post_id": post_id,
            "final_url": f"https://www.tiktok.com/@creator/video/{post_id}",
            "media_source_verified": True, "post_metadata_verified": True,
            "post_metadata_source": {"scheme": "https", "host": "www.tiktok.com", "port": None,
                                     "path": f"/@creator/video/{post_id}"},
            "source_verification": "matched-tiktok-post-id-post-metadata-media-field",
            "media_source_field": "playAddr", "media_source_scheme": "https",
            "media_source_host": "v16-webapp.tiktok.com", "media_download_scheme": "https",
            "media_download_host": "v16-webapp-prime.tiktokcdn.com",
            "file": str(media), "bytes": media.stat().st_size,
        }
        result.update(changes)
        return result

    def test_tiktok_short_link_gets_a_real_service_job_with_checksum(self):
        calls = []

        def runner(url, outdir, progress):
            calls.append(url)
            return self.tiktok_result(outdir)

        jobs = self.jobs(runner)
        job = jobs.submit(TIKTOK_URL)
        self.assertEqual(job["platform"], "tiktok")
        done = self.wait(jobs, job["id"])
        self.assertEqual(done["status"], "complete", done.get("error"))
        self.assertEqual(done["canonical_id"], TIKTOK_POST)
        self.assertEqual(len(done["result"]["sha256"]), 64)
        self.assertEqual(done["result"]["capture_job"], job["id"])
        # The saved ID resolves through the same service the resume wrapper queries.
        self.assertEqual(jobs.get(job["id"])["status"], "complete")
        self.assertEqual(jobs.submit(TIKTOK_URL)["id"], job["id"])
        self.assertEqual(calls, [TIKTOK_URL])

    def test_tiktok_capture_selects_the_tiktok_collector(self):
        seen = {}

        class Finished:
            returncode = 0
            pid = 1

            def poll(self):
                return 0

        def popen(command, stdout, stderr, start_new_session):
            seen["command"] = command
            stdout.write("{}")
            return Finished()

        with patch.object(self.service.subprocess, "Popen", popen):
            self.service.run_capture(TIKTOK_URL, self.root, self.root / "progress.jsonl")
        self.assertEqual(Path(seen["command"][1]).name, "capture-post.py")

    def test_tiktok_result_must_prove_post_metadata_and_first_party_media(self):
        cases = {
            "different post": {"final_url": "https://www.tiktok.com/@creator/video/1"},
            "off-platform metadata": {"post_metadata_source": {"scheme": "https", "host": "evil.example",
                                                               "path": f"/video/{TIKTOK_POST}"}},
            "third-party media": {"media_download_host": "cdn.example"},
            "plain HTTP media": {"media_source_scheme": "http"},
            "unverified metadata": {"post_metadata_verified": False},
            "size mismatch": {"bytes": 5},
            "carousel": {"kind": "carousel"},
        }
        for name, change in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as outdir:
                with self.assertRaises(ValueError):
                    self.service.validate_result(self.tiktok_result(outdir, **change), Path(outdir), TIKTOK_URL)

    def test_unverified_tiktok_result_fails_the_job(self):
        jobs = self.jobs(lambda url, outdir, progress: self.tiktok_result(
            outdir, media_download_host="cdn.example"))
        done = self.wait(jobs, jobs.submit(TIKTOK_URL)["id"])
        self.assertEqual(done["status"], "failed")


if __name__ == "__main__":
    unittest.main()
