"""Behavior checks for resumable long-video processing."""

import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "process_video.py"


def make_jpeg(path, *, size="32x24", color="blue"):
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


def load_script():
    spec = importlib.util.spec_from_file_location("process_video", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProcessVideoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "7689849765156179251.mp4"
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
             "-i", "color=c=black:s=320x240:r=1:d=7", "-f", "lavfi",
             "-i", "sine=frequency=440:duration=7", "-shortest", "-c:v",
             "libx264", "-c:a", "aac", str(self.source)],
            check=True, capture_output=True,
        )

    def test_prepare_preserves_source_and_resume_skips_completed_segments(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", chunk_seconds=3,
                                   frame_interval=3)
        self.assertEqual(len(job["chunks"]), 3)
        self.assertTrue(Path(job["source_file"]).is_file())
        self.assertNotEqual(self.source.stat().st_ino, Path(job["source_file"]).stat().st_ino)
        self.source.unlink()  # scratch copy may expire after preparation

        job_dir = Path(job["job_dir"])
        calls = []

        def transcribe(path):
            calls.append(Path(path).name)
            return {"success": True, "transcript": f"spoken {len(calls)}"}

        pipeline.process_next_chunk(job_dir, transcribe)
        self.assertEqual(pipeline.job_status(job_dir)["completed_chunks"], 1)
        pipeline.process_next_chunk(job_dir, transcribe)
        pipeline.process_next_chunk(job_dir, transcribe)
        self.assertEqual(len(calls), 3)
        self.assertEqual(pipeline.job_status(job_dir)["completed_chunks"], 3)
        self.assertIn("spoken 3", (job_dir / "transcript.md").read_text())
        self.assertIsNone(pipeline.process_next_chunk(job_dir, transcribe))
        self.assertEqual(len(calls), 3)

    def test_failed_segment_can_retry_without_losing_prior_results(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", chunk_seconds=3,
                                   frame_interval=3)
        job_dir = Path(job["job_dir"])

        pipeline.process_next_chunk(job_dir, lambda _: {"success": True, "transcript": "first"})
        with self.assertRaises(RuntimeError):
            pipeline.process_next_chunk(
                job_dir, lambda _: {"success": False, "error": "provider timed out"}
            )
        self.assertEqual(pipeline.job_status(job_dir)["completed_chunks"], 1)
        self.assertEqual(pipeline.job_status(job_dir)["error"], "provider timed out")

        pipeline.process_next_chunk(job_dir, lambda _: {"success": True, "transcript": "second"})
        self.assertEqual(pipeline.job_status(job_dir)["completed_chunks"], 2)
        self.assertEqual((job_dir / "chunks" / "000.txt").read_text(), "first")

    def test_prepare_can_resume_from_retained_copy_after_interruption(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", chunk_seconds=3,
                                   frame_interval=3)
        job_dir = Path(job["job_dir"])
        self.source.unlink()
        job = pipeline.prepare_job(job_dir)
        self.assertTrue(job["prepared"])
        self.assertEqual(len(job["chunks"]), 3)

    def test_legacy_manifest_migrates_after_full_decode_and_keeps_completed_chunks_local(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", chunk_seconds=3,
                                   frame_interval=3)
        job_dir = Path(job["job_dir"])
        pipeline.process_next_chunk(job_dir, lambda _: {
            "success": True, "transcript": "completed before migration",
        })
        manifest_path = job_dir / "manifest.json"
        legacy = json.loads(manifest_path.read_text())
        for key in ("schema_version", "source_sha256", "visual_mode", "requested_frame_interval_s",
                    "processing_policy", "visual_analysis_status", "visual_batches", "visual_sampling",
                    "integrity_checked"):
            legacy.pop(key, None)
        legacy["processing_policy"] = {"source_class": "validated_public_capture",
                                       "remote_processing_allowed": True}
        legacy["provenance"] = {"capture_job": "unverified-legacy-job"}
        manifest_path.write_text(json.dumps(legacy))

        extractor = pipeline._load_extractor()
        with patch.object(extractor, "verify_full_decode", wraps=extractor.verify_full_decode) as decode:
            with patch.object(pipeline, "_load_extractor", return_value=extractor):
                migrated = pipeline._load_job(job_dir)
        decode.assert_called_once()
        self.assertEqual(migrated["schema_version"], pipeline.MANIFEST_VERSION)
        self.assertEqual(migrated["source_sha256"], pipeline._sha256(Path(migrated["source_file"])))
        self.assertTrue(migrated["integrity_checked"])
        self.assertEqual(migrated["processing_policy"]["source_class"], "local_file")
        self.assertFalse(migrated["processing_policy"]["remote_processing_allowed"])
        self.assertIsNone(migrated["provenance"])
        self.assertEqual(migrated["legacy_provenance_unverified"]["capture_job"], "unverified-legacy-job")
        self.assertEqual(Path(migrated["source_file"]), Path(legacy["source_file"]))
        self.assertTrue(pipeline._chunk_complete(migrated["chunks"][0]))
        self.assertEqual((job_dir / "chunks" / "000.txt").read_text(), "completed before migration")
        calls = []
        self.assertEqual(pipeline.process_next_chunk(job_dir, lambda _: calls.append(True) or {
            "success": True, "transcript": "next chunk",
        }), 1)
        self.assertEqual(calls, [True])

    def test_transcriber_exception_is_visible_in_status(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", chunk_seconds=3,
                                   frame_interval=3)
        job_dir = Path(job["job_dir"])

        def crash(_):
            raise RuntimeError("speech service unavailable")

        with self.assertRaises(RuntimeError):
            pipeline.process_next_chunk(job_dir, crash)
        self.assertEqual(pipeline.job_status(job_dir)["error"], "speech service unavailable")

    def test_segment_timestamps_are_offset_to_the_full_video(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", chunk_seconds=3,
                                   frame_interval=3)
        job_dir = Path(job["job_dir"])
        pipeline.process_next_chunk(job_dir, lambda _: {"success": True, "transcript": "first"})
        pipeline.process_next_chunk(job_dir, lambda _: {
            "success": True, "transcript": "second",
            "segments": [{"start": 0.5, "end": 1.2, "text": "second"}],
        })
        saved = __import__("json").loads((job_dir / "chunks" / "001.json").read_text())
        self.assertEqual(saved["absolute_segments"][0]["start"], 3.5)

    def test_explicit_local_no_speech_is_a_completed_silent_chunk(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", chunk_seconds=3,
                                   frame_interval=3)
        job_dir = Path(job["job_dir"])
        calls = []
        result = pipeline.process_next_chunk(job_dir, lambda _: calls.append(True) or {
            "success": False, "transcript": "", "provider": "faster-whisper-local",
            "error": "The model returned no speech segments.", "segments": [], "duration": 3.0,
        })
        self.assertEqual(result, 0)
        self.assertEqual(pipeline.job_status(job_dir)["completed_chunks"], 1)
        silent = json.loads((job_dir / "chunks" / "000.json").read_text())
        self.assertEqual(silent["status"], "silent")
        self.assertEqual(silent["no_speech_evidence"]["provider"], "faster-whisper-local")
        with self.assertRaisesRegex(RuntimeError, "empty response"):
            pipeline.process_next_chunk(job_dir, lambda _: {
                "success": False, "transcript": "", "provider": "faster-whisper-local",
                "error": "provider returned an empty response", "segments": [], "duration": 3.0,
            })

    def test_historical_success_metadata_preserves_all_completed_chunks(self):
        pipeline = load_script()
        source = self.root / "nine-seconds.mp4"
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=160x120:r=1:d=9",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=9", "-shortest",
            "-c:v", "libx264", "-c:a", "aac", str(source),
        ], check=True, capture_output=True)
        job = pipeline.prepare_job(source, self.root / "jobs", chunk_seconds=1)
        self.assertEqual(len(job["chunks"]), 9)
        job_dir = Path(job["job_dir"])
        originals = {}
        for chunk in job["chunks"]:
            text = f"historical transcript {chunk['index']}"
            Path(chunk["transcript_file"]).write_text(text, encoding="utf-8")
            metadata_path = Path(chunk["transcript_file"]).with_suffix(".json")
            metadata = {
                "success": True, "transcript": text, "provider": "faster-whisper-local",
                "quality_status": "verified", "segments": [],
            }
            metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
            originals[metadata_path] = metadata_path.read_bytes()

        manifest_path = job_dir / "manifest.json"
        legacy_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for key in ("schema_version", "source_sha256", "visual_mode", "requested_frame_interval_s",
                    "processing_policy", "visual_analysis_status", "visual_batches", "visual_sampling",
                    "integrity_checked"):
            legacy_manifest.pop(key, None)
        manifest_path.write_text(json.dumps(legacy_manifest), encoding="utf-8")
        migrated = pipeline._load_job(job_dir)
        self.assertEqual(migrated["schema_version"], pipeline.MANIFEST_VERSION)

        status = pipeline.job_status(job_dir)
        self.assertEqual(status["completed_chunks"], len(job["chunks"]))
        calls = []
        self.assertIsNone(pipeline.process_next_chunk(job_dir, lambda path: calls.append(path)))
        self.assertEqual(calls, [])
        for path, contents in originals.items():
            self.assertEqual(path.read_bytes(), contents)

    def test_chunk_completion_rejects_malformed_failed_and_contradictory_metadata(self):
        pipeline = load_script()
        transcript = self.root / "chunk.txt"
        metadata_path = transcript.with_suffix(".json")
        transcript.write_text("saved transcript", encoding="utf-8")
        chunk = {"transcript_file": str(transcript)}
        cases = (
            ("historical success", {"success": True, "transcript": "saved transcript"}, True),
            ("historical empty", {"success": True, "transcript": "  "}, False),
            ("historical mismatch", {"success": True, "transcript": "other transcript"}, False),
            ("explicit modern complete", {"status": "complete", "text": "saved transcript"}, True),
            ("explicit failure", {"status": "failed", "success": True,
                                  "transcript": "saved transcript"}, False),
            ("contradictory success flag", {"status": "complete", "success": False,
                                             "text": "saved transcript"}, False),
            ("contradictory modern text", {"status": "complete", "text": "other transcript"}, False),
        )
        for label, metadata, expected in cases:
            with self.subTest(label=label):
                metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
                self.assertEqual(pipeline._chunk_complete(chunk), expected)
        metadata_path.write_text("not valid json", encoding="utf-8")
        self.assertFalse(pipeline._chunk_complete(chunk))

    def test_provenance_checksum_and_policy_are_retained(self):
        pipeline = load_script()
        provenance = {
            "platform": "youtube", "video_id": "0M7EXtYko04",
            "capture_job": "a" * 32, "submitted_url": "https://youtu.be/0M7EXtYko04",
            "final_url": "https://www.youtube.com/watch?v=0M7EXtYko04",
            "media_source_verified": True, "post_metadata_verified": True,
            "source_verification": "matched-youtube-video-id-duration-full-audio-video-decode",
            "integrity": {"full_audio_video_decode": True}, "file": str(self.source),
            "sha256": "trusted-capture-checksum",
        }
        policy = {"source_class": "validated_public_capture", "remote_processing_allowed": True,
                  "basis": "capture service report validated by the installed extractor"}
        with patch.object(pipeline, "_pin_capture"):
            job = pipeline.prepare_job(self.source, self.root / "jobs", chunk_seconds=3,
                                       frame_interval=3, provenance=provenance,
                                       processing_policy=policy)
        self.assertEqual(job["source_sha256"], pipeline._sha256(Path(job["source_file"])))
        self.assertEqual(job["processing_policy"], policy)
        self.assertEqual(job["provenance"]["capture_job"], "a" * 32)

    def test_bounded_excerpt_keeps_full_source_hash_and_absolute_timestamps(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", chunk_seconds=2,
                                   frame_interval=1, analysis_start_s=2, analysis_duration_s=3)
        self.assertEqual(job["analysis_scope"], {
            "start_s": 2.0, "end_s": 5.0, "duration_s": 3.0, "scope": "bounded_excerpt",
        })
        self.assertEqual([(item["start_s"], item["end_s"]) for item in job["chunks"]],
                         [(2.0, 4.0), (4.0, 5.0)])
        self.assertTrue(all(2.0 <= frame["time_s"] <= 5.0 for frame in job["frames"]))
        self.assertEqual(job["source_sha256"], pipeline._sha256(Path(job["source_file"])))
        self.assertEqual(Path(job["source_file"]).stat().st_size, self.source.stat().st_size)
        self.assertEqual(pipeline.job_status(Path(job["job_dir"]))["analysis_scope"]["scope"],
                         "bounded_excerpt")

    def test_prepare_rejects_a_silent_speech_to_demo_mode_change(self):
        pipeline = load_script()
        speech_job = pipeline.prepare_job(self.source, self.root / "jobs", chunk_seconds=3,
                                          frame_interval=3, visual_mode="speech")
        with self.assertRaisesRegex(ValueError, "different chunk, frame, visual-mode"):
            pipeline.prepare_job(self.source, self.root / "jobs", chunk_seconds=3,
                                 frame_interval=1, visual_mode="demo")
        resumed = pipeline.prepare_job(Path(speech_job["job_dir"]))
        self.assertEqual(resumed["visual_mode"], "speech")
        self.assertEqual(resumed["requested_frame_interval_s"], 3)

    def test_dense_visual_modes_keep_planned_timestamps_inside_excerpt(self):
        pipeline = load_script()
        sampler_path = SCRIPT.with_name("sample_video_frames.py")
        spec = importlib.util.spec_from_file_location("sample_video_frames", sampler_path)
        sampler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sampler)
        for mode, interval, maximum in (("slides", 2, 2), ("demo", 1, 1)):
            with self.subTest(mode=mode):
                report = sampler.plan_video(self.source, mode=mode, interval=interval,
                                            start_s=2, end_s=5)
                times = [frame["time_s"] for frame in report["frames"]]
                self.assertTrue(times)
                self.assertTrue(all(2 <= second <= 5 for second in times))
                self.assertTrue(all(b - a <= maximum for a, b in zip(times, times[1:])))
                self.assertEqual(report["analysis_scope"]["scope"], "bounded_excerpt")

    def test_visual_batch_success_checkpoints_and_resume_skips_completed_batches(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", frame_interval=1)
        job_dir = Path(job["job_dir"])
        for frame in job["frames"]:
            make_jpeg(frame["file"])
        extractor = pipeline._load_extractor()
        extractor._provider_name = lambda _config, _section: "local"
        extractor._is_local_provider = lambda _name: True
        extractor._decode_video_analysis = lambda raw: {"status": "complete", "text": raw}
        calls = []

        async def vision(_path, _prompt):
            calls.append(True)
            return "fixture visual report"

        pipeline._analyze_visual_batches(job_dir, extractor, vision, {}, remote_allowed=False)
        self.assertEqual(pipeline.job_status(job_dir)["visual_analysis_status"], "complete")
        planned = len(job["frames"])
        self.assertEqual(pipeline.job_status(job_dir)["completed_visual_frames"], planned)
        self.assertEqual(pipeline.job_status(job_dir)["visual_coverage"]["generated_frames"], planned)
        pipeline._analyze_visual_batches(job_dir, extractor, vision, {}, remote_allowed=False)
        self.assertEqual(len(calls), 1)

    def test_visual_batch_retry_preserves_later_successes_in_checkpoints_and_final_manifest(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", frame_interval=1)
        job_dir = Path(job["job_dir"])
        shared_frame = job_dir / "frames" / "fixture.jpg"
        make_jpeg(shared_frame)
        job["frames"] = [
            {"time_s": float(index), "reasons": ["periodic"], "file": str(shared_frame)}
            for index in range(71)
        ]
        job["visual_batches"] = []
        for index in range(8):
            start = index * 9
            stop = min(71, start + 9)
            job["visual_batches"].append({
                "index": index, "batch": index + 1,
                "timestamps_seconds": list(range(start, stop)),
                "planned_frame_count": stop - start, "frame_count": stop - start,
                "status": "failed" if index == 5 else "complete",
                "text": "" if index == 5 else f"completed batch {index}",
            })
        pipeline._atomic_json(job_dir / "manifest.json", job)

        extractor = pipeline._load_extractor()
        extractor._provider_name = lambda _config, _section: "gemini"
        extractor._is_local_provider = lambda _name: False
        extractor.make_contact_sheet = lambda _frames, path, **_kwargs: make_jpeg(path)
        extractor._decode_video_analysis = lambda raw: {"status": "complete", "text": raw}

        async def vision(_path, _prompt):
            return "retried batch 6"

        manifest_writes = []
        atomic_json = pipeline._atomic_json

        def capture_manifest_write(path, value):
            if Path(path).name == "manifest.json" and Path(path).parent == job_dir:
                manifest_writes.append(list(value.get("visual_batches", [])))
            return atomic_json(path, value)

        with patch.object(pipeline, "_atomic_json", side_effect=capture_manifest_write):
            pipeline._analyze_visual_batches(job_dir, extractor, vision, {}, remote_allowed=True)

        saved = pipeline._load_job(job_dir)
        batches = saved["visual_batches"]
        self.assertEqual([batch["index"] for batch in batches], list(range(8)))
        self.assertTrue(all(batch["status"] == "complete" for batch in batches))
        self.assertEqual(batches[5]["text"], "retried batch 6")
        self.assertEqual(batches[6]["text"], "completed batch 6")
        self.assertEqual(batches[7]["text"], "completed batch 7")
        self.assertTrue(manifest_writes)
        self.assertTrue(all([batch["index"] for batch in write] == list(range(8))
                            for write in manifest_writes))
        self.assertEqual(saved["visual_analysis_status"], "complete")
        self.assertEqual(saved["visual_coverage"]["analysis_batches"], 8)
        self.assertEqual(saved["visual_coverage"]["analyzed_frames"], 71)

    def test_visual_analysis_with_no_planned_batches_is_not_complete(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", frame_interval=1)
        job_dir = Path(job["job_dir"])
        job["frames"] = []
        job["visual_batches"] = []
        pipeline._atomic_json(job_dir / "manifest.json", job)
        extractor = pipeline._load_extractor()
        extractor._provider_name = lambda _config, _section: "local"
        extractor._is_local_provider = lambda _name: True

        async def unused_vision(_path, _prompt):
            raise AssertionError("no batch should be submitted")

        pipeline._analyze_visual_batches(job_dir, extractor, unused_vision, {}, remote_allowed=False)
        saved = pipeline._load_job(job_dir)
        self.assertEqual(saved["visual_analysis_status"], "failed")
        self.assertEqual(saved["visual_coverage"]["planned_frames"], 0)
        self.assertEqual(saved["visual_coverage"]["analysis_batches"], 0)

    def test_missing_visual_frame_records_partial_coverage_and_retries_batch(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", frame_interval=1)
        job_dir = Path(job["job_dir"])
        for frame in job["frames"][1:]:
            make_jpeg(frame["file"], color="red")
        extractor = pipeline._load_extractor()
        extractor._provider_name = lambda _config, _section: "local"
        extractor._is_local_provider = lambda _name: True
        extractor._decode_video_analysis = lambda raw: {"status": "complete", "text": raw}
        calls = []

        async def vision(_path, _prompt):
            calls.append(True)
            return "partial visual report"

        pipeline._analyze_visual_batches(job_dir, extractor, vision, {}, remote_allowed=False)
        status = pipeline.job_status(job_dir)
        self.assertEqual(status["visual_analysis_status"], "partial")
        batch = pipeline._load_job(job_dir)["visual_batches"][0]
        self.assertEqual(batch["status"], "partial")
        self.assertEqual(batch["planned_frame_count"], len(job["frames"]))
        self.assertEqual(batch["missing_timestamps_seconds"], [job["frames"][0]["time_s"]])
        pipeline._analyze_visual_batches(job_dir, extractor, vision, {}, remote_allowed=False)
        self.assertEqual(len(calls), 2)

    def test_visual_contact_sheet_preserves_portrait_frame_aspect_ratio(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", frame_interval=1)
        job_dir = Path(job["job_dir"])
        for frame in job["frames"]:
            make_jpeg(frame["file"], size="100x200", color="red")
        extractor = pipeline._load_extractor()
        extractor._provider_name = lambda _config, _section: "local"
        extractor._is_local_provider = lambda _name: True
        extractor._decode_video_analysis = lambda raw: {"status": "complete", "text": raw}
        observed = []

        async def vision(path, _prompt):
            observed.append((pixel_at(path, 100, 200), pixel_at(path, 320, 200)))
            return "portrait preserved"

        pipeline._analyze_visual_batches(job_dir, extractor, vision, {}, remote_allowed=False)
        self.assertEqual(len(observed), 1)
        self.assertGreater(observed[0][0][0], 220)
        self.assertGreater(observed[0][1][0], 180)
        self.assertLess(observed[0][1][1], 100)

    def test_low_space_stops_audio_and_frame_writes_before_ffmpeg(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", chunk_seconds=3)
        job_dir = Path(job["job_dir"])
        with patch.object(pipeline, "_ensure_analysis_space", side_effect=OSError("low space")), \
             patch.object(pipeline, "_ffmpeg") as ffmpeg:
            with self.assertRaisesRegex(OSError, "low space"):
                pipeline.process_next_chunk(job_dir, lambda _path: {"success": True, "transcript": "x"})
            ffmpeg.assert_not_called()
            with self.assertRaisesRegex(OSError, "low space"):
                pipeline._produce_frames(job_dir, pipeline._load_job(job_dir))
            ffmpeg.assert_not_called()

    def test_frame_writer_rejects_output_path_outside_the_job(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", frame_interval=1)
        job_dir = Path(job["job_dir"])
        job["frames"][0]["file"] = str(self.root / "outside.jpg")
        with patch.object(pipeline, "_ffmpeg") as ffmpeg:
            with self.assertRaisesRegex(RuntimeError, "escapes its analysis job"):
                pipeline._produce_frames(job_dir, job)
        ffmpeg.assert_not_called()

    def test_frame_writer_repairs_only_missing_legacy_final_frame_and_keeps_successes(self):
        pipeline = load_script()
        source = self.root / "audio-outlasts-video.mkv"
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=blue:s=160x120:r=10:d=1.4",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2.5",
            "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-c:a", "aac",
            str(source),
        ], check=True, capture_output=True)
        job = pipeline.prepare_job(source, self.root / "jobs", frame_interval=10)
        job_dir = Path(job["job_dir"])
        final = job["frames"][-1]
        self.assertIn("final", final["reasons"])
        for frame in job["frames"][:-1]:
            make_jpeg(frame["file"], color="red")
        successful_before = {frame["file"]: Path(frame["file"]).read_bytes()
                             for frame in job["frames"][:-1]}

        legacy = pipeline._load_job(job_dir)
        legacy_final = legacy["frames"][-1]
        legacy_final["time_s"] = 2.4
        legacy_final.pop("reasons", None)
        legacy["visual_sampling"].pop("final_frame_source", None)
        pipeline._atomic_json(job_dir / "manifest.json", legacy)
        pipeline._produce_frames(job_dir, legacy)

        repaired = pipeline._load_job(job_dir)["frames"][-1]
        self.assertEqual(repaired["requested_time_s"], 2.4)
        self.assertLessEqual(repaired["time_s"], 1.300001)
        self.assertTrue(pipeline._load_sampler()._is_jpeg(repaired["file"]))
        for path, contents in successful_before.items():
            self.assertEqual(Path(path).read_bytes(), contents)

    def test_frame_writer_rejects_zero_exit_with_empty_jpeg(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", frame_interval=3)
        job_dir = Path(job["job_dir"])

        def write_empty(*args):
            Path(args[-1]).write_bytes(b"")

        with patch.object(pipeline, "_ffmpeg", side_effect=write_empty):
            with self.assertRaisesRegex(RuntimeError, "empty or invalid JPEG"):
                pipeline._produce_frames(job_dir, pipeline._load_job(job_dir))
        self.assertFalse(Path(job["frames"][0]["file"]).exists())

    def test_ffmpeg_errors_keep_the_encoder_stderr(self):
        pipeline = load_script()
        failure = subprocess.CalledProcessError(234, ["ffmpeg"], stderr="encoder failed before EOF")
        with patch.object(pipeline.subprocess, "run", side_effect=failure):
            with self.assertRaisesRegex(RuntimeError, "encoder failed before EOF"):
                pipeline._ffmpeg("-i", "source.mkv", "frame.jpg")

    def test_low_space_contact_sheet_marks_batch_failed_without_writing_it(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", frame_interval=1)
        job_dir = Path(job["job_dir"])
        for frame in job["frames"]:
            make_jpeg(frame["file"])
        extractor = pipeline._load_extractor()
        extractor._provider_name = lambda _config, _section: "local"
        extractor._is_local_provider = lambda _name: True
        extractor._decode_video_analysis = lambda raw: {"status": "complete", "text": raw}

        async def vision(_path, _prompt):
            return "unused"

        with patch.object(pipeline, "_ensure_analysis_space", side_effect=OSError("low space")):
            pipeline._analyze_visual_batches(job_dir, extractor, vision, {}, remote_allowed=False)
        self.assertEqual(pipeline.job_status(job_dir)["visual_analysis_status"], "failed")
        self.assertFalse((job_dir / "visual" / "batch-0001.jpg").exists())

    def test_remote_permission_survives_scratch_expiry_but_trusts_service_hash(self):
        pipeline = load_script()
        job_id = "d" * 32
        service_dir = self.root / job_id
        service_dir.mkdir()
        original = service_dir / "0M7EXtYko04.mp4"
        original.write_bytes(b"verified public source")
        digest = pipeline._sha256(original)
        retained = self.root / "retained.mp4"
        retained.write_bytes(original.read_bytes())
        result = {
            "ok": True, "status": "complete", "platform": "youtube", "video_id": "0M7EXtYko04",
            "canonical_url": "https://www.youtube.com/watch?v=0M7EXtYko04",
            "media_source_verified": True, "post_metadata_verified": True,
            "availability": "public", "source_verification": pipeline._capture_source.__doc__ or "matched",
            "file": str(original), "bytes": original.stat().st_size, "sha256": digest,
            "integrity": {"full_audio_video_decode": True, "video_id_matches": True, "sha256": digest},
        }
        result["source_verification"] = "matched-youtube-video-id-duration-full-audio-video-decode"
        record = {"id": job_id, "status": "complete",
                  "platform": "youtube", "canonical_id": "0M7EXtYko04",
                  "url": "https://youtu.be/0M7EXtYko04", "result": result}
        client_module = types.SimpleNamespace(CaptureClient=lambda _base: types.SimpleNamespace(get=lambda _id: record))
        job = {
            "job_dir": str(self.root / "analysis"), "source_file": str(retained),
            "source_sha256": digest, "provenance": {
                "capture_job": job_id, "platform": "youtube", "video_id": "0M7EXtYko04",
                "capture_original_submitted_url": record["url"],
                "canonical_url": result["canonical_url"], "capture_media_path": str(original),
                "capture_sha256": digest,
            },
            "processing_policy": {"source_class": "validated_public_capture",
                                  "remote_processing_allowed": True},
        }
        with patch.dict(sys.modules, {"capture_remote": client_module}), \
             patch.dict(os.environ, {"VIDEO_CAPTURE_URL": "http://127.0.0.1:8080"}):
            self.assertTrue(pipeline._remote_processing_allowed(job, None))
            original.unlink()  # The six-hour scratch file expires; service provenance remains.
            record.update(status="expired", error="scratch media expired after six hours; capture again",
                          error_code="expired")
            self.assertTrue(pipeline._remote_processing_allowed(job, None))
            # Must fail: a job that failed for another reason is not an expired verified capture.
            record.update(error_code="verification_failed")
            self.assertFalse(pipeline._remote_processing_allowed(job, None))
            record.update(error_code="expired")
            altered = retained.with_name("altered.mp4")
            altered.write_bytes(b"tampered bytes")
            forged = {**job, "source_file": str(altered),
                      "source_sha256": pipeline._sha256(altered),
                      "provenance": {**job["provenance"], "capture_sha256": pipeline._sha256(altered)}}
            self.assertFalse(pipeline._remote_processing_allowed(forged, None))

    def test_a_tiktok_capture_job_is_accepted_and_a_carousel_is_not(self):
        pipeline = load_script()
        job_id, post = "e" * 32, "7714074422688238887"
        media_dir = self.root / job_id
        media_dir.mkdir()
        media = media_dir / f"{post}.mp4"
        media.write_bytes(b"tiktok video bytes")
        digest = pipeline._sha256(media)
        result = {"ok": True, "status": "complete", "platform": "tiktok", "kind": "video", "post_id": post,
                  "final_url": f"https://www.tiktok.com/@a/video/{post}", "file": str(media),
                  "bytes": media.stat().st_size, "sha256": digest,
                  "source_verification": "matched-tiktok-post-id-post-metadata-media-field"}
        service_job = {"id": job_id, "status": "complete", "platform": "tiktok", "canonical_id": post,
                       "url": "https://vt.tiktok.com/ZSsmxvE6n/", "result": result}
        client_module = types.SimpleNamespace(CaptureClient=lambda _base: types.SimpleNamespace(get=lambda _id: service_job))
        with patch.dict(sys.modules, {"capture_remote": client_module}), \
             patch.dict(os.environ, {"VIDEO_CAPTURE_URL": "http://127.0.0.1:8080"}):
            source, provenance, policy = pipeline._capture_job_source(job_id)
            self.assertEqual(source, media.resolve())
            self.assertEqual((provenance["platform"], provenance["sha256"]), ("tiktok", digest))
            self.assertTrue(policy["remote_processing_allowed"])
            service_job["result"] = {**result, "kind": "note", "files": [str(media)]}
            service_job.pop("record", None)
            with self.assertRaisesRegex(RuntimeError, "verified video"):
                pipeline._capture_job_source(job_id)

    def test_verified_capture_reuses_decode_evidence_but_remote_flag_does_not_skip_local_decode(self):
        pipeline = load_script()
        fake_extractor = self.root / "fake_extractor.py"
        full_decode_marker = self.root / "full-decode-called"
        fake_extractor.write_text(
            "from pathlib import Path\n"
            "LOCAL_ASR_PYTHON = Path('/unused')\n"
            "def probe_media(path): return {'duration_seconds': 7.0}\n"
            "def validate_media_info(raw): return raw\n"
            f"def verify_full_decode(path, info): Path({str(full_decode_marker)!r}).touch()\n"
            "def _load_hermes_tools(): return (None, None, lambda: {'stt': {'provider': 'local'}})\n"
            "def analysis_runtime_preflight(): return {'status': 'ready', 'hermes_source': '/fixture'}\n"
            "def _provider_name(config, section): return 'local'\n"
            "def _is_local_provider(name): return name == 'local'\n"
        )
        with patch.object(pipeline, "_pin_capture"):
            public_job = pipeline.prepare_job(self.source, self.root / "public-jobs", frame_interval=7,
                                              provenance={"capture_job": "trusted-service-job"},
                                              processing_policy={"source_class": "validated_public_capture",
                                                                 "remote_processing_allowed": True})
        with patch.dict(os.environ, {"HERMES_VIDEO_EXTRACTOR": str(fake_extractor)}), \
             patch.object(pipeline, "_remote_processing_allowed", return_value=True), \
             patch.object(pipeline, "process_next_chunk", return_value=None), \
             patch.object(pipeline, "_produce_frames"), \
             patch.object(pipeline, "_analyze_visual_batches"):
            pipeline.run_job(Path(public_job["job_dir"]))
        self.assertFalse(full_decode_marker.exists())
        self.assertTrue(pipeline._load_job(Path(public_job["job_dir"]))["integrity_checked"])

        full_decode_marker.unlink(missing_ok=True)
        local_job = pipeline.prepare_job(self.source, self.root / "local-jobs", frame_interval=7)
        with patch.dict(os.environ, {"HERMES_VIDEO_EXTRACTOR": str(fake_extractor)}), \
             patch.object(pipeline, "_remote_processing_allowed", return_value=False), \
             patch.object(pipeline, "process_next_chunk", return_value=None), \
             patch.object(pipeline, "_produce_frames"), \
             patch.object(pipeline, "_analyze_visual_batches"):
            pipeline.run_job(Path(local_job["job_dir"]), allow_remote=True)
        self.assertTrue(full_decode_marker.exists())

    def test_analysis_cancel_kills_only_its_owned_process_group(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs")
        job_dir = Path(job["job_dir"])
        owned = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                 start_new_session=True)
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                     start_new_session=True)
        def stop(proc):
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        self.addCleanup(stop, owned)
        self.addCleanup(stop, unrelated)
        pipeline._CHILDREN[owned.pid] = owned
        pipeline._atomic_json(job_dir / "worker.json", {
            "pid": owned.pid, "job_dir": str(job_dir), "process_start": pipeline._process_start_token(owned.pid),
        })
        saved = pipeline._load_job(job_dir)
        saved["job_status"] = "running"
        pipeline._atomic_json(job_dir / "manifest.json", saved)
        self.assertEqual(pipeline.cancel_job(job_dir)["job_status"], "cancelled")
        self.assertIsNotNone(owned.poll())
        self.assertIsNone(unrelated.poll())

    def test_dismissing_review_closes_only_the_local_review_record(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs")
        job_dir = Path(job["job_dir"])
        saved = pipeline._load_job(job_dir)
        saved["review"] = {"status": "review_ready", "approved": False, "saved": False}
        pipeline._atomic_json(job_dir / "manifest.json", saved)
        result = pipeline.close_review(job_dir, "dismissed")
        self.assertEqual(result["status"], "dismissed_by_user")
        self.assertFalse(result.get("approved", False))

    def test_background_worker_finishes_and_reports_transcript(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs", chunk_seconds=3,
                                   frame_interval=3)
        job_dir = Path(job["job_dir"])
        fake_extractor = self.root / "extract_video_info.py"
        fake_extractor.write_text(
            "from pathlib import Path\n"
            "LOCAL_ASR_PYTHON = Path('/unused')\n"
            "def probe_media(path): return {'ok': True}\n"
            "def validate_media_info(probe): return probe\n"
            "def verify_full_decode(path, info): pass\n"
            "def _load_hermes_tools(): return (None, None, lambda: {})\n"
            "def normalize_transcription(raw):\n"
            "    return {'status': 'complete' if raw.get('success') and raw.get('transcript') else 'failed', 'text': raw.get('transcript', ''), 'error': raw.get('error')}\n"
            "def _provider_name(config, section): return 'local'\n"
            "def _is_local_provider(name): return name == 'local'\n"
            "def _transcribe_local(path, duration, config, asr_python):\n"
            "    return {'success': True, 'transcript': 'heard ' + str(path)}\n"
        )

        with patch.dict(os.environ, {"HERMES_VIDEO_EXTRACTOR": str(fake_extractor)}):
            pipeline.start_job(job_dir)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                status = pipeline.job_status(job_dir)
                if status["transcript_file"] and not status["running"]:
                    break
                time.sleep(0.05)
        self.assertIsNotNone(status["transcript_file"], status)
        self.assertEqual(status["completed_chunks"], 3)
        self.assertEqual(status["completed_frames"], 3)
        self.assertTrue(status["integrity_checked"])
        self.assertIn("heard", Path(status["transcript_file"]).read_text())

    def test_runtime_preflight_blocks_a_mismatched_worker_before_media_work(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs")
        job_dir = Path(job["job_dir"])
        fake_extractor = self.root / "mismatched_extractor.py"
        decode_marker = self.root / "decode-called"
        fake_extractor.write_text(
            "from pathlib import Path\n"
            "LOCAL_ASR_PYTHON = Path('/fixture/asr/python')\n"
            "def analysis_runtime_preflight(): return {'status': 'ready', 'worker_interpreter': '/wrong/python', 'local_asr_python': '/fixture/asr/python'}\n"
            "def probe_media(path): return {'duration_seconds': 7.0}\n"
            "def validate_media_info(raw): return raw\n"
            f"def verify_full_decode(path, info): Path({str(decode_marker)!r}).touch()\n"
            "def _load_hermes_tools(): return (None, None, lambda: {})\n"
        )

        with patch.dict(os.environ, {"HERMES_VIDEO_EXTRACTOR": str(fake_extractor)}), \
             patch.object(pipeline.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(RuntimeError, "checked /wrong/python.*launch"):
                pipeline.start_job(job_dir)
            popen.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "checked /wrong/python.*launch"):
                pipeline.run_job(job_dir)

        self.assertFalse(decode_marker.exists())

    def test_run_failure_preserves_checkpoints_written_during_the_worker(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs")
        job_dir = Path(job["job_dir"])
        fake_extractor = self.root / "checkpoint_extractor.py"
        fake_extractor.write_text(
            "from pathlib import Path\n"
            "LOCAL_ASR_PYTHON = Path('/fixture/asr/python')\n"
            f"def analysis_runtime_preflight(): return {{'status': 'ready', 'worker_interpreter': {sys.executable!r}, 'local_asr_python': '/fixture/asr/python'}}\n"
            "def _load_hermes_tools(): return (None, None, lambda: {'stt': {'provider': 'local'}})\n"
            "def _provider_name(config, section): return 'local'\n"
            "def _is_local_provider(name): return name == 'local'\n"
        )

        def save_checkpoint_then_fail(directory, _transcribe):
            manifest = Path(directory) / "manifest.json"
            checkpoint = json.loads(manifest.read_text())
            checkpoint["worker_checkpoint"] = "saved before failure"
            pipeline._atomic_json(manifest, checkpoint)
            raise RuntimeError("later stage failed")

        with patch.dict(os.environ, {"HERMES_VIDEO_EXTRACTOR": str(fake_extractor)}), \
             patch.object(pipeline, "_remote_processing_allowed", return_value=True), \
             patch.object(pipeline, "process_next_chunk", side_effect=save_checkpoint_then_fail):
            with self.assertRaisesRegex(RuntimeError, "later stage failed"):
                pipeline.run_job(job_dir)

        saved = json.loads((job_dir / "manifest.json").read_text())
        self.assertEqual(saved["worker_checkpoint"], "saved before failure")
        self.assertEqual(saved["job_status"], "failed")

    def test_failed_preflight_does_not_migrate_a_legacy_manifest(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs")
        job_dir = Path(job["job_dir"])
        manifest_path = job_dir / "manifest.json"
        legacy = json.loads(manifest_path.read_text())
        for key in ("schema_version", "source_sha256", "visual_mode", "requested_frame_interval_s",
                    "processing_policy", "visual_analysis_status", "visual_batches", "visual_sampling",
                    "integrity_checked"):
            legacy.pop(key, None)
        manifest_path.write_text(json.dumps(legacy))
        fake_extractor = self.root / "failed_preflight_extractor.py"
        decode_marker = self.root / "legacy-decode-called"
        fake_extractor.write_text(
            "from pathlib import Path\n"
            "LOCAL_ASR_PYTHON = Path('/fixture/asr/python')\n"
            "def analysis_runtime_preflight(): return {'status': 'failed', 'interpreter': '/missing/hermes/python', 'local_asr_python': '/fixture/asr/python', 'local_asr_error': 'Hermes import failed'}\n"
            "def probe_media(path): return {'duration_seconds': 7.0}\n"
            "def validate_media_info(raw): return raw\n"
            f"def verify_full_decode(path, info): Path({str(decode_marker)!r}).touch()\n"
        )

        with patch.dict(os.environ, {"HERMES_VIDEO_EXTRACTOR": str(fake_extractor)}):
            with patch.object(pipeline.subprocess, "Popen") as popen:
                with self.assertRaisesRegex(RuntimeError, "missing/hermes/python"):
                    pipeline.start_job(job_dir)
                popen.assert_not_called()
            self.assertNotIn("schema_version", json.loads(manifest_path.read_text()))
            with self.assertRaisesRegex(RuntimeError, "missing/hermes/python"):
                pipeline.run_job(job_dir)

        self.assertFalse(decode_marker.exists())
        failed_manifest = json.loads(manifest_path.read_text())
        self.assertIn("Hermes import failed", failed_manifest["error"])

    def test_hermes_source_selection_prefers_official_and_honors_explicit_override(self):
        pipeline = load_script()
        extractor = pipeline._load_extractor()
        required = ("tools/transcription_tools.py", "tools/vision_tools.py", "hermes_cli/config.py")
        official = Path("/opt/hermes").resolve()
        legacy = Path("/opt/data/hermes-agent").resolve()
        adjacent = (extractor.BASE.parent / "hermes-agent").resolve()
        valid_files = {str(root / relative) for root in (official, legacy, adjacent) for relative in required}

        def fake_is_file(path):
            return str(path) in valid_files

        with patch.object(Path, "is_file", fake_is_file), \
             patch.dict(os.environ, {"HERMES_AGENT_SOURCE": ""}):
            self.assertEqual(extractor._hermes_source_root(), official)

        override = (self.root / "hermes-override").resolve()
        valid_files.update(str(override / relative) for relative in required)
        with patch.object(Path, "is_file", fake_is_file), \
             patch.dict(os.environ, {"HERMES_AGENT_SOURCE": str(override)}):
            self.assertEqual(extractor._hermes_source_root(), override.resolve())

    @unittest.skipIf(Path("/opt/hermes/.venv").is_dir(), "Hermes is installed here, so its tools always import")
    def test_hermes_import_error_names_source_and_python_interpreter(self):
        pipeline = load_script()
        extractor = pipeline._load_extractor()
        source = self.root / "incomplete-hermes-source"
        with patch.object(extractor, "_hermes_source_root", return_value=source):
            with self.assertRaisesRegex(RuntimeError, str(source)) as raised:
                extractor._load_hermes_tools()
        self.assertIn(sys.executable, str(raised.exception))

    def test_start_records_worker_and_asr_interpreters_separately(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs")
        job_dir = Path(job["job_dir"])
        fake_extractor = self.root / "ready_extractor.py"
        fake_extractor.write_text(
            "from pathlib import Path\n"
            "LOCAL_ASR_PYTHON = Path('/fixture/asr/python')\n"
            f"def analysis_runtime_preflight(): return {{'status': 'ready', 'worker_interpreter': {sys.executable!r}, 'local_asr_python': '/fixture/asr/python'}}\n"
        )
        worker = types.SimpleNamespace(pid=987654, poll=lambda: None)
        with patch.dict(os.environ, {"HERMES_VIDEO_EXTRACTOR": str(fake_extractor)}), \
             patch.object(pipeline.subprocess, "Popen", return_value=worker):
            pipeline.start_job(job_dir)

        record = json.loads((job_dir / "worker.json").read_text())
        self.assertEqual(record["worker_interpreter"], sys.executable)
        self.assertEqual(record["asr_interpreter"], "/fixture/asr/python")
        pipeline._CHILDREN.pop(worker.pid, None)

    def test_start_returns_for_running_or_complete_jobs_without_loading_tools(self):
        pipeline = load_script()
        job = pipeline.prepare_job(self.source, self.root / "jobs")
        job_dir = Path(job["job_dir"])
        statuses = (
            {"prepared": True, "running": True, "transcription_status": "partial",
             "visual_analysis_status": "pending"},
            {"prepared": True, "running": False, "transcription_status": "complete",
             "visual_analysis_status": "complete"},
        )
        for status in statuses:
            with self.subTest(status=status), \
                 patch.object(pipeline, "job_status", return_value=status), \
                 patch.object(pipeline, "_load_extractor", side_effect=AssertionError("tools loaded")):
                self.assertEqual(pipeline.start_job(job_dir), status)


if __name__ == "__main__":
    unittest.main()
