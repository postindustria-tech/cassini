#!/usr/bin/env python3
"""Sample the controller VM and its writable disk on the physical host."""

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.etree import ElementTree

SAMPLE = Path("/run/cassini-controller-health/status.json")


def virsh(domain: str, command: str, *options: str) -> str:
    return subprocess.run(
        ["/usr/bin/virsh", "--readonly", "--connect", "qemu:///system", command, "--domain", domain, *options],
        stdout=subprocess.PIPE,
        text=True,
        check=True,
        timeout=5,
        env={**os.environ, "LC_ALL": "C"},
    ).stdout.strip()


def vm_state(domain: str) -> int:
    result = virsh(domain, "domstate", "--reason")
    match = re.fullmatch(r"([a-z ]+)(?: \(([^()\n]+)\))?", result)
    if match is None:
        raise ValueError(f"unrecognized libvirt state: {result!r}")
    state, reason = match.groups()
    if state == "paused":
        return 2 if reason == "I/O error" else 1
    if state in {"running", "blocked"}:
        # domblkerror can still report an old error after a successful resume.
        return 0
    if state in {"no state", "in shutdown", "shut off", "crashed", "pmsuspended", "idle"}:
        return 3
    raise ValueError(f"unrecognized libvirt state: {result!r}")


def available_bytes(domain: str, target: str) -> int:
    # Active XML follows the writable disk across qcow2 snapshot pivots.
    root = ElementTree.fromstring(virsh(domain, "dumpxml"))
    disks = root.findall("./devices/disk[@device='disk'][@type='file']")
    sources = [
        disk.find("source")
        for disk in disks
        if (disk_target := disk.find("target")) is not None and disk_target.get("dev") == target
    ]
    if len(sources) != 1 or sources[0] is None:
        raise ValueError(f"expected a file-backed disk for target {target!r}")
    image = Path(sources[0].attrib.get("file", ""))
    if not image.is_absolute() or not stat.S_ISREG(image.stat().st_mode):
        raise ValueError(f"expected an absolute regular file for target {target!r}")
    fs = os.statvfs(image)
    if fs.f_frsize <= 0 or fs.f_bavail < 0:
        raise ValueError("invalid filesystem capacity")
    return fs.f_bavail * fs.f_frsize


def collect(domain: str, target: str) -> dict[str, int | float | None]:
    sample: dict[str, int | float | None] = {"sampled_at": time.monotonic(), "vm_state": None, "available_bytes": None}
    try:
        sample["vm_state"] = vm_state(domain)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"controller VM state probe failed: {exc}", file=sys.stderr)
    try:
        sample["available_bytes"] = available_bytes(domain, target)
    except (OSError, ValueError, subprocess.SubprocessError, ElementTree.ParseError) as exc:
        print(f"controller backing filesystem probe failed: {exc}", file=sys.stderr)
    return sample


def write_sample(path: Path, sample: dict[str, int | float | None]) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as pending:
        temporary = Path(pending.name)
        try:
            json.dump(sample, pending)
            pending.close()
            temporary.chmod(0o644)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("domain")
    parser.add_argument("target")
    parser.add_argument("--output", type=Path, default=SAMPLE)
    args = parser.parse_args()
    sample = collect(args.domain, args.target)
    write_sample(args.output, sample)


if __name__ == "__main__":
    main()
