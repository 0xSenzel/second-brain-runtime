"""Apply exact, reviewed runtime files without changing persistent Hermes data."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import tempfile


def digest(data):
    return hashlib.sha256(data).hexdigest()


def confined(base, relative):
    path = PurePosixPath(relative)
    if path.is_absolute() or not path.parts or any(part in {".", ".."} for part in path.parts):
        raise ValueError(f"invalid relative path: {relative}")
    current = base
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"symlinked path: {current}")
    return current


def apply(context, root=Path("/")):
    context, root = Path(context).resolve(), Path(root).resolve()
    manifest = json.loads((context / "manifest.json").read_text())
    if manifest.get("schema") != 1 or not manifest.get("patches"):
        raise ValueError("unsupported or empty runtime patch manifest")
    changes, seen = [], set()
    for patch in manifest["patches"]:
        target = patch["target"]
        if not target.startswith("/opt/hermes/") or target in seen:
            raise ValueError(f"invalid or duplicate runtime target: {target}")
        seen.add(target)
        destination = confined(root, target.lstrip("/"))
        if not patch["source"].startswith("patched/"):
            raise ValueError("patch sources must be under patched/")
        source = confined(context, patch["source"])
        data = source.read_bytes()
        if digest(data) != patch["after_sha256"]:
            raise ValueError(f"candidate checksum mismatch: {target}")
        actual = digest(destination.read_bytes()) if destination.exists() else None
        if actual not in {patch["before_sha256"], patch["after_sha256"]}:
            raise ValueError(f"baseline checksum mismatch: {target}: {actual}")
        changes.append((destination, data, actual == patch["after_sha256"]))
    # Validate every input before replacing any runtime file.
    for destination, data, unchanged in changes:
        if unchanged:
            continue
        descriptor, temporary = tempfile.mkstemp(prefix=".durable-runtime-", dir=destination.parent)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                os.fchmod(stream.fileno(), 0o644)
                if os.geteuid() == 0:
                    os.fchown(stream.fileno(), 0, 0)
            os.replace(temporary, destination)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return {"patched": sum(not entry[2] for entry in changes), "unchanged": sum(entry[2] for entry in changes)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", type=Path, default=Path(__file__).resolve().parent)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("runtime image installation must run as root")
    print(json.dumps(apply(args.context), sort_keys=True))
