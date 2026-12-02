#!/usr/bin/env python3
"""Write docker/chromium-seccomp.json: Docker's default seccomp profile plus Chromium's sandbox.

Chromium's sandbox creates user, PID, and network namespaces and calls chroot inside them.
Docker's default profile allows those system calls only to containers with CAP_SYS_ADMIN or
CAP_SYS_CHROOT, which the capture container drops. This adds one rule that allows them
without the capabilities. The kernel still refuses chroot, mount, and namespace operations
that need capabilities the process lacks outside its own new namespace.

Regenerate after a Docker engine upgrade from that engine's default profile:

    gh api -H "Accept: application/vnd.github.raw" \\
      "repos/moby/moby/contents/vendor/github.com/moby/profiles/seccomp/default.json?ref=docker-vX.Y.Z" \\
      > /tmp/docker-default.json
    python3 docker/make_chromium_seccomp.py /tmp/docker-default.json docker/chromium-seccomp.json

The committed profile came from docker-v29.8.2 (upstream SHA-256
536529b665dd0972c37bfb569f5d4ac8a53592e7b00752bc39ff063ca9864c74).
"""
import json
import sys

RULE = {
    "names": ["chroot", "clone", "setns", "unshare"],
    "action": "SCMP_ACT_ALLOW",
    "comment": "Chromium's sandbox: create user, PID, and network namespaces and chroot inside them, "
               "without CAP_SYS_ADMIN.",
}


def main(source: str, target: str) -> int:
    profile = json.load(open(source, encoding="utf-8"))
    if profile.get("defaultAction") != "SCMP_ACT_ERRNO" or not profile.get("syscalls"):
        raise SystemExit("source is not a default-deny Docker seccomp profile")
    profile["syscalls"] = [rule for rule in profile["syscalls"] if rule.get("comment") != RULE["comment"]] + [RULE]
    with open(target, "w", encoding="utf-8") as stream:
        json.dump(profile, stream, indent=1)
        stream.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:3]))
