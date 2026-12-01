#!/opt/hermes/.venv/bin/python
"""Installed in Hermes as capture-douyin.py so existing commands keep working. Use capture.py."""
from capture_remote import main


if __name__ == "__main__":
    raise SystemExit(main())
