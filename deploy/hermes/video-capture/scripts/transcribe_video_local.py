#!/opt/hermes/.venv/bin/python
"""Local Mandarin-capable ASR helper; emits a JSON transcript on stdout."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit


def validate_audio_file(path: Path) -> Path:
    candidate = Path(path).expanduser()
    if urlsplit(str(candidate)).scheme.lower() in {"http", "https", "ftp", "file"}:
        raise ValueError("ASR helper accepts local files only")
    resolved = candidate.resolve()
    if resolved.suffix.lower() != ".m4a":
        raise ValueError("ASR helper accepts only the locally extracted .m4a audio track")
    if not resolved.is_file() or resolved.stat().st_size == 0:
        raise ValueError("ASR audio file is missing or empty")
    return resolved


def join_segments(segments: list[dict], language: str) -> str:
    separator = "" if language.lower().split("-")[0] in {"zh", "ja", "th", "lo", "km", "my"} else " "
    return separator.join(str(segment.get("text", "")).strip() for segment in segments).strip()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("audio", type=Path)
    parser.add_argument("--model", default="base")
    parser.add_argument("--language", default="")
    args = parser.parse_args()
    try:
        audio_path = validate_audio_file(args.audio)
        from faster_whisper import WhisperModel
        model = WhisperModel(args.model, device="cpu", compute_type="int8")
        segments, info = model.transcribe(
            str(audio_path),
            language=args.language or None,
            vad_filter=True,
            beam_size=5,
            condition_on_previous_text=False,
        )
        segment_data = [
            {
                "start": round(float(segment.start), 3),
                "end": round(float(segment.end), 3),
                "text": str(segment.text).strip(),
                "avg_logprob": round(float(segment.avg_logprob), 4),
                "no_speech_prob": round(float(segment.no_speech_prob), 4),
            }
            for segment in segments
        ]
        text = join_segments(segment_data, info.language)
        low_confidence = [
            s for s in segment_data
            if s["avg_logprob"] < -1.0 or s["no_speech_prob"] > 0.6
        ]
        payload = {
            "success": bool(text),
            "transcript": text,
            "segments": segment_data,
            "provider": "faster-whisper-local",
            "model": args.model,
            "language": info.language,
            "language_probability": round(float(info.language_probability), 4),
            "duration": round(float(info.duration), 3),
            "quality_status": "review_recommended" if low_confidence else "no_low_confidence_flags",
            "quality_metrics": {
                "low_confidence_segment_count": len(low_confidence),
                "segment_count": len(segment_data),
                "heuristic": "review flag if avg_logprob < -1.0 or no_speech_prob > 0.6; not an accuracy score",
            },
        }
        if not text:
            payload["error"] = "The model returned no speech segments."
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({
            "success": False,
            "transcript": "",
            "provider": "faster-whisper-local",
            "model": args.model,
            "error": str(exc),
        }, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
