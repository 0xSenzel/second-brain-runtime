"""Install or roll back the managed Hermes capture files, preserving prior contents."""
import argparse
import hashlib
import json
import shutil
import time
from pathlib import Path

FILES = {
    "scripts/capture.py": "scripts/capture.py",
    "scripts/capture-douyin.py": "scripts/capture-client-douyin.py",
    "scripts/capture-youtube.py": "scripts/capture-youtube.py",
    "scripts/capture_remote.py": "scripts/capture_remote.py",
    "scripts/capture_platforms.py": "scripts/capture_platforms.py",
    "scripts/capture_errors.py": "scripts/capture_errors.py",
    "scripts/youtube_urls.py": "scripts/youtube_urls.py",
    "scripts/extract_video_info.py": "scripts/extract_video_info.py",
    "scripts/process_video.py": "scripts/process_video.py",
    "scripts/sample_video_frames.py": "scripts/sample_video_frames.py",
    "scripts/review_boundary.py": "scripts/review_boundary.py",
    "skills/personal/short-video-capture/SKILL.md": "skills/personal/short-video-capture/SKILL.md",
    "skills/personal/short-video-capture/references/runtime-paths.md": "skills/personal/short-video-capture/references/runtime-paths.md",
    "skills/media/youtube-content/SKILL.md": "skills/media/youtube-content/SKILL.md",
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def install(source, home):
    for target, origin in FILES.items():
        if not (source / origin).is_file() or (home / target).is_symlink():
            raise RuntimeError(f"missing source or symlinked target: {target}")
    if all(digest(home / target) == digest(source / origin) for target, origin in FILES.items()):
        print(json.dumps({"installed": [], "unchanged": list(FILES), "backup": None}))
        return
    backup = home / "backups" / "video-capture-client" / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    backup.mkdir(parents=True, exist_ok=False)
    manifest = {}
    for target, origin in FILES.items():
        dest, src = home / target, source / origin
        before = digest(dest)
        if dest.exists():
            saved = backup / target
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest, saved)
        manifest[target] = {"previous": before, "installed": digest(src)}
    (backup / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    for target, origin in FILES.items():
        dest = home / target
        if digest(dest) != manifest[target]["previous"]:
            raise RuntimeError(f"file changed during deployment; restore from {backup}: {target}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        temporary = dest.with_name(dest.name + ".capture-install")
        shutil.copyfile(source / origin, temporary)
        temporary.chmod(0o755 if target.endswith(("capture.py", "capture-douyin.py", "capture-youtube.py")) else 0o644)
        temporary.replace(dest)
    print(json.dumps({"installed": list(FILES), "backup": str(backup)}))


def rollback(backup, home):
    manifest = json.loads((backup / "manifest.json").read_text())
    if set(manifest) != set(FILES):
        raise RuntimeError("backup manifest does not match the managed capture files")
    for target, hashes in manifest.items():
        dest = home / target
        if dest.is_symlink() or digest(dest) != hashes["installed"]:
            raise RuntimeError(f"file changed after deployment; preserve it before rollback: {target}")
        if hashes["previous"] and digest(backup / target) != hashes["previous"]:
            raise RuntimeError(f"backup checksum mismatch: {target}")
    for target, hashes in manifest.items():
        dest = home / target
        if hashes["previous"] is None:
            dest.unlink()
        else:
            temporary = dest.with_name(dest.name + ".capture-rollback")
            shutil.copy2(backup / target, temporary)
            temporary.replace(dest)
    print(json.dumps({"restored": list(FILES)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=Path("/opt/data"))
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--source", type=Path)
    group.add_argument("--rollback", type=Path)
    args = parser.parse_args()
    if args.rollback:
        rollback(args.rollback, args.home)
    else:
        install(args.source, args.home)
