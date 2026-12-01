#!/opt/hermes/.venv/bin/python
"""Submit one YouTube video to the private capture service. Same as capture.py with a YouTube-only check."""
from capture_remote import main


if __name__ == "__main__":
    raise SystemExit(main(expected_platform="youtube"))
