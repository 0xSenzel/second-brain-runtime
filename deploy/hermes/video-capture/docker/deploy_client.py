"""Copy only the managed client files into Hermes, then install with a backup."""
import json
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(*args):
    return subprocess.check_output(args, text=True).strip()


def main():
    target = run("docker", "exec", "--user", "hermes", "hermes", "mktemp", "-d", "/tmp/video-capture-release.XXXXXX")
    files = [
        "scripts/capture_remote.py", "scripts/capture.py", "scripts/capture-client-douyin.py",
        "scripts/capture-youtube.py", "scripts/capture_platforms.py", "scripts/capture_errors.py",
        "scripts/youtube_urls.py",
        "scripts/extract_video_info.py", "scripts/process_video.py",
        "scripts/sample_video_frames.py", "scripts/review_boundary.py", "docker/install_client.py",
        "skills/personal/short-video-capture/SKILL.md",
        "skills/personal/short-video-capture/references/runtime-paths.md",
        "skills/media/youtube-content/SKILL.md",
    ]
    with tempfile.TemporaryDirectory(prefix="video-capture-release-") as temporary:
        stage = Path(temporary)
        for relative in files:
            dest = stage / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((ROOT / relative).read_bytes())
        # docker cp preserves modes but assigns container ownership. Explicit
        # readability is required even when the host uses a private umask.
        for item in stage.rglob("*"):
            item.chmod(0o755 if item.is_dir() else 0o644)
        stage.chmod(0o755)
        subprocess.run(["docker", "cp", str(stage) + "/.", "hermes:" + target], check=True)
    try:
        output = run("docker", "exec", "--user", "hermes", "hermes", "/opt/hermes/.venv/bin/python",
                     target + "/docker/install_client.py", "--source", target)
        result = json.loads(output)
        # Keep the exact installer with its backup so rollback survives source updates.
        if result["backup"]:
            subprocess.run(["docker", "exec", "--user", "hermes", "hermes", "cp",
                            target + "/docker/install_client.py", result["backup"] + "/install_client.py"], check=True)
    finally:
        subprocess.run(["docker", "exec", "--user", "0", "hermes", "/opt/hermes/.venv/bin/python",
                        "-c", "import shutil,sys; shutil.rmtree(sys.argv[1])", target], check=True)
    print(output)


if __name__ == "__main__":
    main()
