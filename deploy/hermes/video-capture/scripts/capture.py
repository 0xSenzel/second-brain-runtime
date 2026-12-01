#!/opt/hermes/.venv/bin/python
"""Submit one TikTok, Douyin, or YouTube link to the private capture service and print the result.

Usage: capture.py URL [OUTDIR]
       capture.py --wait JOB_ID | --status JOB_ID | --cancel JOB_ID
"""
from capture_remote import main


if __name__ == "__main__":
    raise SystemExit(main())
