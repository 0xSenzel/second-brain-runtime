"""Compare executable image contents while ignoring build and tagging metadata."""
import json
import subprocess
import sys


def runtime_signature(image):
    config = dict(image["Config"])
    # Image labels describe the build; runtime settings remain part of the comparison.
    config.pop("Labels", None)
    return image["RootFS"]["Layers"], config


if __name__ == "__main__":
    images = json.loads(subprocess.check_output(["docker", "image", "inspect", *sys.argv[1:]], text=True))
    if len(images) != 2:
        raise SystemExit("compare exactly two images")
    raise SystemExit(0 if runtime_signature(images[0]) == runtime_signature(images[1]) else 1)
