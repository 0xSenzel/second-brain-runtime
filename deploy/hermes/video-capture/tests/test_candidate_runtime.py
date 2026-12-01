"""Offline acceptance-contract tests for pinned capture candidates."""

import importlib.util
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "docker" / "candidate_runtime.py"
spec = importlib.util.spec_from_file_location("candidate_runtime", SCRIPT)
candidate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(candidate)


class CandidateRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.runtime = {"yt_dlp": "2026.8.20", "yt_dlp_ejs": "0.8.1", "deno": "2.9.9"}
        self.report = {
            "ok": True, "status": "complete", "platform": "youtube", "kind": "video",
            "submitted_url": candidate.REFERENCE_URL, "availability": "public",
            "video_id": candidate.REFERENCE_VIDEO_ID,
            "source_verification": candidate.EXPECTED_VERIFICATION,
            "media_source_verified": True, "post_metadata_verified": True,
            "bytes": 1000, "sha256": "a" * 64, "duration_s": 60.0,
            "media_duration_s": 59.9, "height": 1080,
            "integrity": {"video_id_matches": True, "duration_matches_metadata": True,
                          "full_audio_video_decode": True, "has_audio": True, "has_video": True},
        }
        self.report["integrity"].update({"metadata_duration_s": 60.0,
                                          "media_duration_s": 59.9,
                                          "height": 1080, "runtime": self.runtime})

    def test_candidate_passes_only_with_matching_complete_reference_report(self):
        accepted = candidate.validate_reference_report(self.report, self.runtime)
        self.assertEqual(accepted["status"], "accepted")
        self.assertEqual(accepted["video_id"], candidate.REFERENCE_VIDEO_ID)
        self.assertEqual(accepted["runtime"], self.runtime)
        self.assertEqual(accepted["height"], 1080)

    def test_real_worker_shape_uses_nested_runtime_and_checks_media_measurements(self):
        report = {**self.report}
        report.pop("runtime", None)
        accepted = candidate.validate_reference_report(report, self.runtime)
        self.assertEqual(accepted["media_duration_s"], 59.9)
        for changed in (
            {"duration_s": 90.0},
            {"integrity": {**report["integrity"], "height": 1081}, "height": None},
        ):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                candidate.validate_reference_report({**report, **changed}, self.runtime)

    def test_rejects_wrong_video_runtime_and_incomplete_decode(self):
        for changed, message in (
            ({"video_id": "another"}, "does not prove"),
            ({"runtime": {"yt_dlp": "different"}}, "does not match"),
            ({"integrity": {"full_audio_video_decode": False}}, "does not prove"),
        ):
            report = {**self.report, **changed}
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, message):
                candidate.validate_reference_report(report, self.runtime)

    def test_rejects_missing_checksum_and_out_of_limit_media(self):
        for changed in ({"sha256": None}, {"bytes": 2 * 1024 * 1024 * 1024 + 1}):
            report = {**self.report, **changed}
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                candidate.validate_reference_report(report, self.runtime)


if __name__ == "__main__":
    unittest.main()
