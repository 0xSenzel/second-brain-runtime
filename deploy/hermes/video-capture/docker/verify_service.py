"""Verify the reference post through the same standard-library client Hermes uses."""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from capture_remote import CaptureClient, check_output
from capture_service import validate_result

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--job-id")
args = parser.parse_args()
client = CaptureClient(os.environ["VIDEO_CAPTURE_URL"])
job_id = args.job_id or client.submit("https://v.douyin.com/xPT6-IlysBI/")["id"]
print(json.dumps({"capture_job": job_id}), file=sys.stderr, flush=True)
result = check_output(client.wait(job_id), "/opt/data/cache/videos")
assert result["ok"] is True and result["status"] == "complete"
assert result["media_source_verified"] is True
assert str(result["post_id"]) == "7700306112087723314"
validate_result(result, Path("/opt/data/cache/videos") / job_id)
result["capture_job"] = job_id
report = Path("/opt/data/cache/videos") / f"{job_id}.verification.json"
report.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
print(json.dumps(result, ensure_ascii=False, indent=2))
