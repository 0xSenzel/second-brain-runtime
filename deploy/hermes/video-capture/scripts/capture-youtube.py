#!/opt/hermes/.venv/bin/python
"""Submit one YouTube video to the private capture service."""
from capture_remote import main


if __name__ == "__main__":
    raise SystemExit(main(expected_platform="youtube"))
