"""Build, test, and accept a pinned YouTube runtime candidate."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REFERENCE_URL = "https://youtu.be/0M7EXtYko04"
REFERENCE_VIDEO_ID = "0M7EXtYko04"
EXPECTED_VERIFICATION = "matched-youtube-video-id-duration-full-audio-video-decode"


def validate_reference_report(report: dict, expected_runtime: dict[str, str]) -> dict:
    integrity = report.get("integrity") or {}
    runtime = report.get("runtime") or integrity.get("runtime")
    media_duration = report.get("media_duration_s") or integrity.get("media_duration_s")
    height = report.get("height") or integrity.get("height")
    if (report.get("ok") is not True or report.get("status") != "complete"
            or report.get("platform") != "youtube" or report.get("kind") != "video"
            or report.get("video_id") != REFERENCE_VIDEO_ID
            or report.get("submitted_url") != REFERENCE_URL
            or report.get("availability") != "public"
            or report.get("source_verification") != EXPECTED_VERIFICATION
            or report.get("media_source_verified") is not True
            or report.get("post_metadata_verified") is not True
            or integrity.get("video_id_matches") is not True
            or integrity.get("duration_matches_metadata") is not True
            or integrity.get("full_audio_video_decode") is not True
            or integrity.get("has_audio") is not True or integrity.get("has_video") is not True):
        raise ValueError("candidate reference capture does not prove the expected completed video and full decode")
    if runtime != expected_runtime:
        raise ValueError("reference capture runtime does not match the candidate image pins")
    try:
        metadata_duration = float(report.get("duration_s") or integrity.get("metadata_duration_s"))
        media_duration = float(media_duration)
        height = int(height)
    except (TypeError, ValueError):
        raise ValueError("reference capture report has invalid duration or height evidence") from None
    if (not math.isfinite(metadata_duration) or not math.isfinite(media_duration)
            or metadata_duration <= 0 or media_duration <= 0
            or abs(metadata_duration - media_duration) > max(1.0, metadata_duration * 0.01)
            or not 1 <= height <= 1080):
        raise ValueError("reference capture duration or height evidence is outside acceptance bounds")
    digest = report.get("sha256")
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("reference capture report has no valid media SHA-256")
    size = report.get("bytes")
    if not isinstance(size, int) or not 0 < size <= 2 * 1024 * 1024 * 1024:
        raise ValueError("reference capture report has an invalid final-media size")
    return {"status": "accepted", "video_id": REFERENCE_VIDEO_ID,
            "runtime": runtime, "duration_s": metadata_duration,
            "media_duration_s": media_duration, "height": height,
            "bytes": size, "sha256": digest}


def _docker(*args: str, capture_output=False):
    return subprocess.run(["docker", *args], check=True, text=True,
                          capture_output=capture_output, timeout=1800,
                          stdin=subprocess.DEVNULL)


def image_runtime(image: str) -> dict[str, str]:
    code = (
        "import importlib.metadata,json,subprocess,shutil; "
        "d=subprocess.run([shutil.which('deno'),'--version'],check=True,capture_output=True,text=True).stdout; "
        "print(json.dumps({'yt_dlp':importlib.metadata.version('yt-dlp'),"
        "'yt_dlp_ejs':importlib.metadata.version('yt-dlp-ejs'),"
        "'deno':next((x.split()[1] for x in d.splitlines() if x.startswith('deno ')),'unknown')}))"
    )
    result = _docker("run", "--rm", "--network", "none", "--entrypoint", "python",
                     image, "-c", code, capture_output=True)
    return json.loads(result.stdout.strip().splitlines()[-1])


def run_offline_tests(image: str) -> None:
    _docker(
        "run", "--rm", "--network", "none",
        "--mount", f"type=bind,source={ROOT / 'tests'},target=/app/tests,readonly",
        "--mount", f"type=bind,source={ROOT / 'skills'},target=/app/skills,readonly",
        "--mount", f"type=bind,source={ROOT / 'docker'},target=/app/docker,readonly",
        "--entrypoint", "python", image, "-m", "unittest", "discover", "-s", "/app/tests", "-v",
    )


def run_reference_capture(image: str, network: str, egress_proxy: str | None = None) -> dict:
    with tempfile.TemporaryDirectory(prefix="capture-candidate-") as folder:
        root = Path(folder)
        media = root / "media"
        media.mkdir()
        root.chmod(0o777)
        media.chmod(0o777)
        process = _docker(
            "run", "--rm", "--network", network,
            *(["--env", f"CAPTURE_EGRESS_PROXY={egress_proxy}"] if egress_proxy else []),
            "--mount", f"type=bind,source={root},target=/candidate",
            "--entrypoint", "python", image,
            "/app/scripts/capture_youtube.py", REFERENCE_URL, "/candidate/media",
            capture_output=True,
        )
        try:
            report = json.loads(process.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError) as exc:
            raise RuntimeError("candidate capture did not return a structured report") from exc
        integrity = report.get("integrity") or {}
        report["runtime"] = report.get("runtime") or integrity.get("runtime")
        report["height"] = report.get("height") or integrity.get("height")
        container_path = Path(report.get("file", ""))
        try:
            relative = container_path.relative_to(Path("/candidate"))
        except ValueError as exc:
            raise ValueError("candidate capture returned media outside its temporary output mount") from exc
        output = root / relative
        if not output.is_file():
            raise RuntimeError("candidate capture media is missing from its output mount")
        digest = hashlib.sha256()
        with output.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        report["sha256"] = digest.hexdigest()
        report.pop("file", None)
        return report


def build_candidate(image: str) -> None:
    _docker("build", "--provenance=false", "-t", image, "-f", str(ROOT / "docker/Dockerfile"), str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="candidate image tag or image ID")
    parser.add_argument("--build", action="store_true", help="build the candidate before testing it")
    parser.add_argument("--network", help="Docker network for the reference acceptance run (deployment_capture-backend)")
    parser.add_argument("--egress-proxy", default="http://capture-gateway:3128",
                        help="egress proxy on that network; pass an empty value for a network with direct egress")
    parser.add_argument("--report", type=Path, help="write the sanitized reference acceptance report")
    parser.add_argument("--validate-report", type=Path, help="validate an earlier candidate acceptance report")
    parser.add_argument("--old-image", help="compare deployed runtime pins before promotion")
    parser.add_argument("--acceptance-report", type=Path, help="reference report required when runtime pins change")
    args = parser.parse_args()

    if args.build:
        build_candidate(args.image)
    candidate_runtime = image_runtime(args.image)

    if args.old_image:
        old_runtime = image_runtime(args.old_image)
        if old_runtime == candidate_runtime:
            print(json.dumps({"runtime_changed": False, "runtime": candidate_runtime}))
            return 0
        if not args.acceptance_report:
            raise SystemExit("Runtime pins changed. Run the reference acceptance workflow and pass --acceptance-report.")
        report = json.loads(args.acceptance_report.read_text(encoding="utf-8"))
        accepted = validate_reference_report(report, candidate_runtime)
        print(json.dumps({"runtime_changed": True, "acceptance": accepted}))
        return 0

    if args.validate_report:
        report = json.loads(args.validate_report.read_text(encoding="utf-8"))
        print(json.dumps(validate_reference_report(report, candidate_runtime)))
        return 0

    if not args.network or not args.report:
        parser.error("provide --network and --report to run candidate acceptance")
    run_offline_tests(args.image)
    report = run_reference_capture(args.image, args.network, args.egress_proxy or None)
    accepted = validate_reference_report(report, candidate_runtime)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.report.chmod(0o600)
    print(json.dumps(accepted))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
