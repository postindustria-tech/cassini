#!/usr/bin/env python3
"""Stage a consistent Cassini VM image for the existing example restic job.

No S3 credentials or repository password are read here. Restic's existing
driver encrypts/uploads the completed directory and applies its own retention.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import grp
import hashlib
import json
import os
import pathlib
import pwd
import shutil
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import libvirt


def command(*args):
    return subprocess.run(args, check=True, text=True, capture_output=True).stdout


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def begin_live_backup(domain, xml, timeout, *, watchdog_factory=None):
    """Take the point-in-time image, always thawing after the snapshot starts."""
    with contextlib.suppress(libvirt.libvirtError):
        domain.jobStats(libvirt.VIR_DOMAIN_JOB_STATS_COMPLETED)
    factory = watchdog_factory or subprocess.Popen
    watchdog = factory(
        [
            sys.executable,
            "-c",
            "import time,subprocess;time.sleep(30);"
            "subprocess.run(['virsh','domfsthaw','cassini-controller'],capture_output=True)",
        ],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    thawed = False
    try:
        domain.fsFreeze()
        try:
            domain.backupBegin(xml, None, 0)
        finally:
            domain.fsThaw()
            thawed = True
    finally:
        if thawed:
            watchdog.terminate()
            watchdog.wait()
    deadline = time.monotonic() + timeout
    while domain.jobStats().get("type", libvirt.VIR_DOMAIN_JOB_NONE) != libvirt.VIR_DOMAIN_JOB_NONE:
        if time.monotonic() > deadline:
            domain.abortJob()
            raise TimeoutError("controller disk backup did not finish before its deadline")
        time.sleep(0.5)
    completed = domain.jobStats(libvirt.VIR_DOMAIN_JOB_STATS_COMPLETED)
    if completed.get("type") != libvirt.VIR_DOMAIN_JOB_COMPLETED:
        raise RuntimeError(f"controller backup did not complete successfully: {completed}")


def stage(output: pathlib.Path, *, apply: bool, timeout: int):
    connection = libvirt.open("qemu:///system")
    try:
        domain = connection.lookupByName("cassini-controller")
        xml = domain.XMLDesc(0)
        definition = ET.fromstring(xml)
        disks = definition.findall("./devices/disk")
        system = next(disk for disk in disks if disk.find("target").get("dev") == "vda")
        source = pathlib.Path(system.find("source").get("file"))
        if not apply:
            print(
                json.dumps(
                    {
                        "domain": domain.name(),
                        "source": str(source),
                        "output": str(output),
                        "mode": "quiesced live backup" if domain.isActive() else "offline copy",
                    }
                )
            )
            return
        output.mkdir(parents=True, mode=0o710, exist_ok=True)
        os.chown(output, 0, grp.getgrnam("kvm").gr_gid)
        output.chmod(0o710)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        staging = output / (stamp + ".incomplete")
        staging.mkdir(mode=0o700)
        os.chown(staging, pwd.getpwnam("libvirt-qemu").pw_uid, grp.getgrnam("kvm").gr_gid)
        image = staging / "disk.qcow2"
        was_running = bool(domain.isActive())
        if was_running:
            job = ET.Element("domainbackup", mode="push")
            selected = ET.SubElement(job, "disks")
            for disk in disks:
                target = disk.find("target").get("dev")
                child = ET.SubElement(selected, "disk", name=target, backup="yes" if target == "vda" else "no")
                if target == "vda":
                    child.set("type", "file")
                    ET.SubElement(child, "driver", type="qcow2")
                    ET.SubElement(child, "target", file=str(image))
            begin_live_backup(domain, ET.tostring(job, encoding="unicode"), timeout)
        else:
            command("qemu-img", "convert", "-O", "qcow2", str(source), str(image))
            if domain.isActive():
                raise RuntimeError("controller started during its offline backup")
        command("qemu-img", "check", str(image))
        (staging / "domain.xml").write_text(xml)
        for disk in disks:
            if disk.get("device") == "cdrom":
                path = pathlib.Path(disk.find("source").get("file"))
                shutil.copyfile(path, staging / "seed.iso")
        network = connection.networkLookupByName("cassini-controller")
        (staging / "network.xml").write_text(network.XMLDesc(0))
        for path, target in (
            ("/etc/nftables.d/cassini-controller.nft", "hypervisor.nft"),
            ("/etc/systemd/system/cassini-controller-firewall.service", "hypervisor-firewall.service"),
        ):
            shutil.copyfile(path, staging / target)
        metadata = {
            "format": 1,
            "domain": domain.name(),
            "domain_uuid": domain.UUIDString(),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "quiesced": was_running,
            "virtual_disk_bytes": json.loads(command("qemu-img", "info", "--output=json", str(image)))["virtual-size"],
        }
        (staging / "manifest.json").write_text(json.dumps(metadata, indent=2) + "\n")
        checksums = {path.name: digest(path) for path in sorted(staging.iterdir()) if path.is_file()}
        (staging / "SHA256SUMS").write_text("".join(f"{value}  {name}\n" for name, value in checksums.items()))
        for path in staging.iterdir():
            if path.is_file():
                path.chmod(0o600)
                with path.open("rb") as opened:
                    os.fsync(opened.fileno())
        final = output / stamp
        staging.rename(final)
        print(
            json.dumps(
                {
                    "path": str(final),
                    "quiesced": was_running,
                    "files": len(checksums) + 1,
                    "virtual_disk_bytes": metadata["virtual_disk_bytes"],
                }
            )
        )
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=pathlib.Path, default=pathlib.Path("/tmp/restic-dumps/cassini-controller"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args()
    with open("/run/lock/cassini-controller-backup.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stage(args.output, apply=args.apply, timeout=args.timeout)


if __name__ == "__main__":
    main()
