#!/usr/bin/env python3
"""Prepare the dedicated controller guest on controller-host; never starts its scheduler.

Run on the hypervisor as root, passing an administrator's PUBLIC SSH key.
Existing domains are refused. No credentials enter cloud-init or the seed ISO.
"""

import argparse
import pathlib
import subprocess
import xml.etree.ElementTree as ET


def run(*args):
    return subprocess.run(args, check=True, text=True, capture_output=True).stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-key", required=True, type=pathlib.Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    name = "cassini-controller"
    key = args.public_key.read_text().strip()
    if not key.startswith("ssh-ed25519 ") or "\n" in key:
        parser.error("one ed25519 public key is required")
    if subprocess.run(["virsh", "dominfo", name], capture_output=True).returncode == 0:
        parser.error("controller domain already exists; inspect it instead of recreating")
    image = pathlib.Path("/srv/vm-images/noble-server-cloudimg-amd64.img")
    if not image.is_file():
        parser.error("expected existing Ubuntu Noble cloud image")
    if not args.apply:
        print("Would create cassini-controller: 2 vCPUs, 4096 MiB RAM, 25 GiB disk, 192.168.50.2")
        return
    target = pathlib.Path("/srv/vm-images/cassini-controller")
    target.mkdir(mode=0o700)
    network = ET.Element("network")
    ET.SubElement(network, "name").text = name
    ET.SubElement(network, "forward", mode="nat")
    ET.SubElement(network, "bridge", name="virbr-cassini", stp="on", delay="0")
    ip = ET.SubElement(network, "ip", address="192.168.50.1", netmask="255.255.255.0")
    dhcp = ET.SubElement(ip, "dhcp")
    ET.SubElement(dhcp, "host", mac="52:54:00:ca:55:01", name=name, ip="192.168.50.2")
    network_path = target / "network.xml"
    ET.ElementTree(network).write(network_path, encoding="unicode")
    run("virsh", "net-define", str(network_path))
    run("virsh", "net-autostart", name)
    run("virsh", "net-start", name)
    user_data = target / "user-data"
    docker_cli = pathlib.Path(__file__).with_name("install-docker-cli.py").read_text()
    user_data.write_text(
        "#cloud-config\n"
        f"hostname: {name}\nmanage_etc_hosts: true\nssh_pwauth: false\ndisable_root: true\n"
        "users:\n  - name: cassini\n    groups: [sudo]\n    shell: /bin/bash\n"
        "    sudo: ALL=(ALL) NOPASSWD:ALL\n    lock_passwd: true\n    ssh_authorized_keys:\n"
        f"      - {key}\n"
        "package_update: true\npackage_upgrade: true\n"
        "packages: [python3-venv, python3-pip, rsync, git, cron, curl, ca-certificates, nftables, qemu-guest-agent]\n"
        "growpart:\n  mode: auto\n  devices: ['/']\nresize_rootfs: true\n"
        "write_files:\n  - path: /usr/local/sbin/cassini-install-docker-cli\n"
        "    owner: root:root\n    permissions: '0755'\n    content: |\n"
        + "".join("      " + line + "\n" for line in docker_cli.splitlines())
        + "runcmd:\n  - [/usr/bin/python3, /usr/local/sbin/cassini-install-docker-cli]\n"
        "  - systemctl enable --now qemu-guest-agent\n"
    )
    metadata = target / "meta-data"
    metadata.write_text(f"instance-id: {name}-20261201\nlocal-hostname: {name}\n")
    seed = target / "seed.iso"
    disk = target / "root.qcow2"
    run("cloud-localds", str(seed), str(user_data), str(metadata))
    run("qemu-img", "convert", "-O", "qcow2", str(image), str(disk))
    run("qemu-img", "resize", str(disk), "25G")
    run("chmod", "755", str(target))
    run("chown", "libvirt-qemu:kvm", str(disk), str(seed))
    run("chmod", "600", str(disk))
    print(
        run(
            "virt-install",
            "--name",
            name,
            "--memory",
            "4096",
            "--vcpus",
            "2",
            "--cpu",
            "host-passthrough",
            "--import",
            "--os-variant",
            "ubuntu24.04",
            "--disk",
            f"path={disk},bus=virtio,format=qcow2",
            "--disk",
            f"path={seed},device=cdrom",
            "--network",
            f"network={name},model=virtio,mac=52:54:00:ca:55:01",
            "--graphics",
            "none",
            "--noautoconsole",
            "--autostart",
        )
    )


if __name__ == "__main__":
    main()
