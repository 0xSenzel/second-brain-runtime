#!/usr/bin/env python3
"""Sample periodic frames, scene changes, and the final frame from a local video."""

import argparse
import json
import math
import os
import re
import subprocess
from fractions import Fraction
from pathlib import Path


def interval_for(mode, duration, interval=None):
    if mode not in {"speech", "slides", "demo"}:
        raise ValueError("Visual mode must be speech, slides, or demo")
    maximum = {"speech": 10 if duration <= 600 else 120, "slides": 2, "demo": 1}[mode]
    if interval is not None and (not math.isfinite(interval) or interval <= 0):
        raise ValueError("Frame interval must be positive and finite")
    return min(interval, maximum) if interval is not None else maximum


def _error_detail(exc):
    detail = exc.stderr or exc.stdout or str(exc)
    if isinstance(detail, bytes):
        detail = detail.decode("utf-8", errors="replace")
    return str(detail).strip()[-2000:]


def last_video_frame_time(source, start_s=0.0, end_s=None):
    """Return the last decoded video timestamp inside an absolute time range."""
    source = Path(source).expanduser().resolve()
    try:
        duration_probe = subprocess.run([
            "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
            "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1",
            str(source),
        ], check=True, capture_output=True, text=True, timeout=30)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"ffprobe could not read source duration: {_error_detail(exc)}") from exc
    try:
        duration = float(duration_probe.stdout.strip())
    except ValueError:
        duration = 0
    timeout = max(300, duration * 0.25 + 120)
    command = [
        "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
        "-select_streams", "v:0", "-show_frames", "-show_entries",
        "frame=best_effort_timestamp_time", "-of", "json", str(source),
    ]
    try:
        probe = subprocess.run(command, check=True, capture_output=True, text=True, timeout=timeout)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"ffprobe could not read video frame timestamps: {_error_detail(exc)}") from exc
    frames = json.loads(probe.stdout).get("frames", [])
    eligible = []
    for frame in frames:
        value = frame.get("best_effort_timestamp_time")
        if value is None:
            continue
        try:
            timestamp = float(value)
        except (TypeError, ValueError):
            continue
        if (math.isfinite(timestamp) and timestamp >= start_s
                and (end_s is None or timestamp <= end_s)):
            eligible.append(timestamp)
    return max(eligible) if eligible else None


def frame_plan(duration, fps, interval, scene_times, *, final_frame_time=None):
    if not math.isfinite(duration) or duration <= 0 or not math.isfinite(interval) or interval <= 0:
        raise ValueError("Duration and interval must be positive and finite")
    if final_frame_time is None:
        final = max(0, duration - max(1 / fps if fps > 0 else 1, 0.05))
    else:
        final = final_frame_time
    points = {}

    def add(second, reason):
        if not math.isfinite(second) or second < 0 or second > final:
            return
        points.setdefault(round(second, 3), set()).add(reason)

    for index in range(math.ceil(duration / interval)):
        add(index * interval, "periodic")
    for second in scene_times:
        add(second, "scene-change")
    if final >= 0:
        add(final, "final")
    return [{"time_s": second, "reasons": sorted(points[second])} for second in sorted(points)]


def plan_video(source, *, mode="speech", interval=None, start_s=0.0, end_s=None):
    source = Path(source).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    probe = subprocess.run([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
        "-select_streams", "v:0", "-show_entries",
        "format=duration:stream=avg_frame_rate", "-of", "json", str(source),
    ], check=True, capture_output=True, text=True, timeout=30)
    metadata = json.loads(probe.stdout)
    if not metadata.get("streams"):
        raise ValueError("Video has no visual stream")
    duration = float(metadata["format"]["duration"])
    start_s = float(start_s)
    end_s = duration if end_s is None else float(end_s)
    if (not math.isfinite(start_s) or not math.isfinite(end_s)
            or start_s < 0 or end_s <= start_s or end_s > duration):
        raise ValueError("Sampling range must be inside the source duration")
    scope_duration = end_s - start_s
    rate = metadata["streams"][0].get("avg_frame_rate", "0/1")
    fps = float(Fraction(rate)) if rate != "0/0" else 0
    interval = interval_for(mode, scope_duration, interval)
    report = {"duration_s": duration, "mode": mode, "interval_s": interval, "coverage": "sampled",
              "final_frame_source": "decoded_video_pts",
              "analysis_scope": {"start_s": round(start_s, 3), "end_s": round(end_s, 3),
                                 "duration_s": round(scope_duration, 3),
                                 "scope": "whole_source" if start_s == 0 and end_s == duration else "bounded_excerpt"}}
    last_frame = None
    try:
        scan = subprocess.run([
            "ffmpeg", "-hide_banner", "-nostdin", "-ss", str(start_s),
            "-protocol_whitelist", "file,pipe", "-i", str(source),
            "-t", str(scope_duration), "-map", "0:v:0",
            "-vf", "showinfo@decoded,select='gt(scene,0.3)',showinfo@scenes",
            "-an", "-sn", "-dn", "-f", "null", "-",
        ], check=True, capture_output=True, text=True)
        decoded = [start_s + float(value) for value in re.findall(
            r"\[showinfo@decoded[^\]]*\][^\n]*?pts_time:([0-9.]+)", scan.stderr,
        )]
        scenes = [start_s + float(value) for value in re.findall(
            r"\[showinfo@scenes[^\]]*\][^\n]*?pts_time:([0-9.]+)", scan.stderr,
        )]
        eligible = [value for value in decoded if start_s <= value <= end_s]
        last_frame = max(eligible) if eligible else None
        report["scene_detection_status"] = "complete"
    except subprocess.CalledProcessError as exc:
        scenes = []
        last_frame = last_video_frame_time(source, start_s, end_s)
        report.update(scene_detection_status="failed",
                      scene_error=f"Scene detection failed; periodic sampling remains available. {_error_detail(exc)}")
    if last_frame is None:
        raise ValueError("No decoded video frame exists inside the analysis scope")
    relative_last_frame = last_frame - start_s
    frames = frame_plan(scope_duration, fps, interval,
                        [value - start_s for value in scenes],
                        final_frame_time=relative_last_frame)
    report["frames"] = [
        {**frame, "time_s": last_frame if "final" in frame["reasons"] and last_frame is not None
         else round(frame["time_s"] + start_s, 3)}
        for frame in frames
    ]
    return report


def sample_video(source, outdir, *, mode="speech", interval=None, start_s=0.0, end_s=None):
    report = plan_video(source, mode=mode, interval=interval, start_s=start_s, end_s=end_s)
    outdir = Path(outdir).expanduser().resolve()
    outdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    missing = []
    for index, frame in enumerate(report["frames"]):
        target = outdir / f"{index:04d}-{frame['time_s']:.3f}.jpg"
        temporary = target.with_name(f".{target.stem}.tmp.jpg")
        temporary.unlink(missing_ok=True)
        succeeded = False
        capture_error = None
        try:
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-ss", str(frame["time_s"]), "-protocol_whitelist", "file,pipe",
                "-i", str(source), "-map", "0:v:0",
                "-frames:v", "1", "-vf", "scale=960:-2", "-q:v", "4", str(temporary),
            ], check=True, capture_output=True)
            if _is_jpeg(temporary):
                temporary.chmod(0o600)
                os.replace(temporary, target)
                succeeded = True
            else:
                capture_error = "ffmpeg exited successfully but did not produce a valid JPEG"
        except subprocess.CalledProcessError as exc:
            capture_error = f"ffmpeg could not capture the frame: {_error_detail(exc)}"
        finally:
            temporary.unlink(missing_ok=True)
        frame["file"] = str(target)
        frame["captured"] = succeeded
        if not succeeded:
            frame["capture_error"] = capture_error
        if not frame["captured"]:
            missing.append(frame["time_s"])
    report["missing_frame_times"] = missing
    report["status"] = "partial" if missing or report["scene_detection_status"] != "complete" else "complete"
    manifest = outdir / "sampling.json"
    manifest.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    manifest.chmod(0o600)
    return report


def _is_jpeg(path):
    path = Path(path)
    try:
        if not path.is_file() or path.stat().st_size < 4:
            return False
        with path.open("rb") as image:
            if image.read(2) != b"\xff\xd8":
                return False
            image.seek(-2, os.SEEK_END)
            return image.read(2) == b"\xff\xd9"
    except OSError:
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--visual-mode", choices=["speech", "slides", "demo"], default="speech")
    parser.add_argument("--frame-interval", type=float)
    args = parser.parse_args()
    print(json.dumps(sample_video(args.video, args.output_dir, mode=args.visual_mode,
                                  interval=args.frame_interval), indent=2))


if __name__ == "__main__":
    main()
