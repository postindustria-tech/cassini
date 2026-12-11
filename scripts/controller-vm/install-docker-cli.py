#!/usr/bin/env python3
"""Install Ubuntu's Docker client without installing or starting its daemon."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def publish(source: Path, target: Path, expected_sha256: str) -> None:
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise RuntimeError("Docker client digest changed before installation")
    fd, temporary = tempfile.mkstemp(prefix=".cassini-docker-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(raw)
            output.flush()
            os.fchmod(output.fileno(), 0o755)
            os.fsync(output.fileno())
        # Publish only if absent. Never overwrite an existing operator client.
        os.link(temporary, target)
        directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        os.unlink(temporary)


def install() -> dict:
    if existing := shutil.which("docker"):
        version = subprocess.check_output([existing, "--version"], text=True).strip()
        return {"client": existing, "version": version, "installed": False}
    policy = subprocess.check_output(["apt-cache", "policy", "docker.io"], text=True)
    version = next(
        line.split(":", 1)[1].strip() for line in policy.splitlines() if line.strip().startswith("Candidate:")
    )
    if version == "(none)":
        raise RuntimeError("Ubuntu docker.io package unavailable; update the apt package index")
    metadata = subprocess.check_output(["apt-cache", "show", "docker.io=" + version], text=True)
    fields = dict(
        line.split(": ", 1)
        for line in metadata.split("\n\n")[0].splitlines()
        if ": " in line and not line.startswith(" ")
    )
    architecture = subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip()
    if (
        fields.get("Package") != "docker.io"
        or fields.get("Version") != version
        or fields.get("Architecture") != architecture
    ):
        raise RuntimeError("Unexpected Docker package identity in the apt index")
    with tempfile.TemporaryDirectory(prefix="cassini-docker-cli-") as temporary:
        stage = Path(temporary)
        subprocess.run(["apt-get", "download", "docker.io=" + version], cwd=stage, check=True)
        packages = list(stage.glob("*.deb"))
        if len(packages) != 1 or hashlib.sha256(packages[0].read_bytes()).hexdigest() != fields.get("SHA256"):
            raise RuntimeError("Downloaded Docker package does not match the apt index digest")
        # Extraction does not register the package or execute its maintainer
        # scripts. Only the client is published; no dockerd, socket or service.
        subprocess.run(["dpkg-deb", "--extract", str(packages[0]), str(stage / "package")], check=True)
        source = stage / "package/usr/bin/docker"
        if source.is_symlink() or not source.is_file():
            raise RuntimeError("Docker package has no regular client executable")
        client_version = subprocess.check_output([str(source), "--version"], text=True).strip()
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        target = Path("/usr/local/bin/docker")
        publish(source, target, digest)
        return {
            "client": str(target),
            "version": client_version,
            "installed": True,
            "package_version": version,
            "package_sha256": fields["SHA256"],
            "client_sha256": digest,
        }


if __name__ == "__main__":
    print(json.dumps(install(), indent=2))
