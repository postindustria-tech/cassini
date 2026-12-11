"""A controller needs the Docker client, without a second daemon or overwrite."""

import hashlib
import runpy
from pathlib import Path

import pytest


@pytest.fixture
def publish():
    script = Path(__file__).parents[1] / "scripts/controller-vm/install-docker-cli.py"
    return runpy.run_path(str(script))["publish"]


def test_changed_client_is_refused_before_any_installation(publish, tmp_path):
    source = tmp_path / "downloaded-client"
    source.write_bytes(b"changed after verification")
    target = tmp_path / "docker"
    with pytest.raises(RuntimeError, match="digest changed"):
        publish(source, target, hashlib.sha256(b"verified bytes").hexdigest())
    assert not target.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["downloaded-client"]


@pytest.mark.parametrize("symlink", [False, True])
def test_existing_operator_client_is_never_replaced(publish, tmp_path, symlink):
    source = tmp_path / "downloaded-client"
    source.write_bytes(b"new client")
    old = tmp_path / "operator-client"
    old.write_bytes(b"existing client")
    target = tmp_path / "docker"
    if symlink:
        target.symlink_to(old)
    else:
        target.write_bytes(old.read_bytes())
    with pytest.raises(FileExistsError):
        publish(source, target, hashlib.sha256(source.read_bytes()).hexdigest())
    assert target.read_bytes() == old.read_bytes()
    assert target.is_symlink() is symlink
    assert not list(tmp_path.glob(".cassini-docker-*"))


def test_only_verified_executable_is_published(publish, tmp_path):
    source = tmp_path / "downloaded-client"
    source.write_bytes(b"verified client")
    target = tmp_path / "docker"
    publish(source, target, hashlib.sha256(source.read_bytes()).hexdigest())
    assert target.read_bytes() == source.read_bytes()
    assert target.stat().st_mode & 0o777 == 0o755
    assert {p.name for p in tmp_path.iterdir()} == {"downloaded-client", "docker"}
