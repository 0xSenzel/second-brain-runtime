import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from image_guard import require_hermes_image
require_hermes_image(__name__)


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/sample_video_frames.py"


def load():
    spec = importlib.util.spec_from_file_location("sample_video_frames", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SamplingTests(unittest.TestCase):
    def test_demo_and_slide_modes_sample_more_densely_than_speech(self):
        sampler = load()
        self.assertEqual(sampler.interval_for("demo", 900), 1)
        self.assertEqual(sampler.interval_for("slides", 900), 2)
        self.assertEqual(sampler.interval_for("speech", 900), 120)

    def test_scene_and_final_frame_are_kept_with_evidence_times(self):
        plan = load().frame_plan(12, 30, 10, [3.5])
        times = [frame["time_s"] for frame in plan]
        self.assertIn(3.5, times)
        self.assertAlmostEqual(times[-1], 11.95, places=2)
        self.assertIn("scene-change", next(frame for frame in plan if frame["time_s"] == 3.5)["reasons"])

    def test_actual_scene_change_is_detected_and_frames_are_written(self):
        sampler = load()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "scene.mp4"
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=black:s=160x120:r=10:d=2",
                "-f", "lavfi", "-i", "color=white:s=160x120:r=10:d=2",
                "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0", str(source),
            ], check=True, capture_output=True)
            report = sampler.sample_video(source, root / "frames", mode="speech")
            self.assertEqual(report["status"], "complete")
            self.assertEqual(report["coverage"], "sampled")
            self.assertTrue(any("scene-change" in frame["reasons"] for frame in report["frames"]))
            self.assertTrue(all(Path(frame["file"]).is_file() for frame in report["frames"]))

    def test_final_sample_uses_last_decoded_video_frame_inside_the_scope(self):
        sampler = load()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "audio-outlasts-video.mkv"
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "color=c=blue:s=160x120:r=10:d=1.4",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2.5",
                "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-c:a", "aac",
                str(source),
            ], check=True, capture_output=True)
            probe = subprocess.run([
                "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_frames",
                "-show_entries", "frame=best_effort_timestamp_time",
                "-of", "json", str(source),
            ], check=True, capture_output=True, text=True)
            decoded_times = [float(frame["best_effort_timestamp_time"])
                             for frame in json.loads(probe.stdout)["frames"]
                             if "best_effort_timestamp_time" in frame]
            self.assertTrue(decoded_times)

            for start_s, end_s in ((0, 2.5), (0.2, 0.8), (0.2, 1.8)):
                with self.subTest(start_s=start_s, end_s=end_s):
                    with patch.object(sampler, "last_video_frame_time",
                                      side_effect=AssertionError("unexpected second video scan")):
                        report = sampler.plan_video(source, mode="speech", interval=10,
                                                    start_s=start_s, end_s=end_s)
                    final = next(frame for frame in report["frames"] if "final" in frame["reasons"])
                    eligible = [value for value in decoded_times if start_s <= value <= end_s]
                    self.assertTrue(eligible)
                    self.assertLessEqual(final["time_s"], eligible[-1] + 0.001)
                    self.assertLess(eligible[-1] - final["time_s"], 0.002)

            with self.assertRaisesRegex(ValueError, "No decoded video frame"):
                sampler.plan_video(source, mode="speech", interval=10, start_s=0.01, end_s=0.09)

    def test_sample_failure_keeps_ffmpeg_stderr(self):
        sampler = load()
        plan = {
            "duration_s": 1, "mode": "speech", "interval_s": 1, "coverage": "sampled",
            "analysis_scope": {"start_s": 0, "end_s": 1, "duration_s": 1, "scope": "whole_source"},
            "scene_detection_status": "complete", "frames": [{"time_s": 0, "reasons": ["final"]}],
        }
        failure = subprocess.CalledProcessError(234, ["ffmpeg"], stderr=b"encoder refused frame")
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(sampler, "plan_video", return_value=plan), \
             patch.object(sampler.subprocess, "run", side_effect=failure):
            report = sampler.sample_video(Path(directory) / "source.mkv", Path(directory) / "frames")
        self.assertFalse(report["frames"][0]["captured"])
        self.assertIn("encoder refused frame", report["frames"][0]["capture_error"])

    def test_sample_failure_detects_empty_output_after_zero_exit(self):
        sampler = load()
        plan = {
            "duration_s": 1, "mode": "speech", "interval_s": 1, "coverage": "sampled",
            "analysis_scope": {"start_s": 0, "end_s": 1, "duration_s": 1, "scope": "whole_source"},
            "scene_detection_status": "complete", "frames": [{"time_s": 0, "reasons": ["final"]}],
        }

        def write_empty(command, **kwargs):
            Path(command[-1]).write_bytes(b"")
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with tempfile.TemporaryDirectory() as directory, \
             patch.object(sampler, "plan_video", return_value=plan), \
             patch.object(sampler.subprocess, "run", side_effect=write_empty):
            report = sampler.sample_video(Path(directory) / "source.mkv", Path(directory) / "frames")
        self.assertEqual(report["status"], "partial")
        self.assertIn("did not produce a valid JPEG", report["frames"][0]["capture_error"])


if __name__ == "__main__":
    unittest.main()
