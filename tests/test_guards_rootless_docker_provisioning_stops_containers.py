"""STRUCTURAL GUARD for cassini-tjzo's disease: a path that installs rootless
Docker without the drop-in that stops a dead daemon's containers with it.

The three paths that install it today are proven by behavior
(tests/test_a_dead_daemons_containers_die_with_it.py). This guard is for the
next one. Azure is the fleet's planned third provider, and a cloud-init or a
script written for it by copying the installer line without the write_files
entry before it would bring back, on every server it made, the containers
that outlived their daemon on worker-a-vm and held 42.6 GB.

Every provisioning artifact in the repo (YAML, shell, Python under cassini/,
scripts/ and docs/) that installs rootless Docker must install the drop-in
too, by its path. Installing it means fetching Docker's rootless installer,
installing its rootless-extras package, or running its setup tool's
`install`.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.test_a_dead_daemons_containers_die_with_it import DROP_IN

ROOT = Path(__file__).resolve().parent.parent
_INSTALLS = re.compile(r"get\.docker\.com/rootless|docker-ce-rootless-extras|dockerd-rootless-setuptool\.sh\s+install")
_ARTIFACT_SUFFIXES = {".yaml", ".yml", ".sh", ".py"}


def _artifacts() -> dict[str, str]:
    found = {}
    for top in ("cassini", "scripts", "docs"):
        for path in sorted((ROOT / top).rglob("*")):
            if path.is_file() and path.suffix in _ARTIFACT_SUFFIXES and "__pycache__" not in path.parts:
                found[str(path.relative_to(ROOT))] = path.read_text()
    return found


def offenders(texts: dict[str, str]) -> list[str]:
    """Every artifact that installs rootless Docker and not the drop-in."""
    return sorted(name for name, text in texts.items() if _INSTALLS.search(text) and DROP_IN not in text)


def test_every_path_that_installs_rootless_docker_installs_the_drop_in():
    assert offenders(_artifacts()) == []


def test_the_guard_is_not_vacuous():
    """It reads the three paths that install rootless Docker today."""
    installing = sorted(name for name, text in _artifacts().items() if _INSTALLS.search(text))
    assert installing == [
        "cassini/fleet/cloud-init.yaml",
        "docs/vm-cloud-init.yaml",
        "scripts/setup-rootless-docker.sh",
    ]


def test_the_guard_catches_an_install_without_the_drop_in():
    """Meta-test (positive): the fleet's own installer line, copied alone."""
    line = "  - su - sacirunner -c 'curl -fsSL https://get.docker.com/rootless | FORCE_ROOTLESS_INSTALL=1 sh'\n"
    assert offenders({"azure/cloud-init.yaml": line}) == ["azure/cloud-init.yaml"]


def test_the_guard_ignores_an_install_with_the_drop_in_and_a_rootful_one():
    """Meta-test (negative): the drop-in beside the installer passes, and a
    box that installs only rootful Docker installs nothing this is about."""
    with_drop_in = f"  - path: {DROP_IN}\n  - curl -fsSL https://get.docker.com/rootless | sh\n"
    rootful = "packages:\n  - docker.io\n  - docker-compose-v2\n"
    assert offenders({"a.yaml": with_drop_in, "b.yaml": rootful}) == []


def test_the_guard_catches_the_package_route_and_a_spaced_setup_tool():
    """Meta-test (would-be-missed): the apt package and the setup tool,
    spaced oddly, install rootless Docker without the static installer's
    URL ever appearing."""
    script = "apt-get install -y docker-ce-rootless-extras\ndockerd-rootless-setuptool.sh  install --skip-iptables\n"
    assert offenders({"setup.sh": script}) == ["setup.sh"]
    assert offenders({"setup.sh": "dockerd-rootless-setuptool.sh\tinstall\n"}) == ["setup.sh"]
