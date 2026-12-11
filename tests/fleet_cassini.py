"""A local stand-in for cassini's own repository, for the bake's supervisor
pre-build (cassini-2i57.19).

`cassini fleet bake` pre-builds the supervisor image every fresh server
otherwise builds at its first launch: it resolves the checkout of cassini's
main through the source cache a launch's fingerprint check reads
(cassini/srccache.py) and ships that tree to the builder over ssh -- the
repository is private, so nothing fetches it. Still no test may reach
GitHub: the controller-side clone reads this stand-in through
srccache.REMOTE_URL, which fleet_world.World points at it for every test
the world serves, as tests/test_srccache.py's origins stand in for the same
remote. The stand-in is a real git repository in the test's own directory,
holding one file of every shape the image fingerprint hashes
(cassini/fingerprint.py's DEPLOYED).
"""

from __future__ import annotations

import atexit
import shutil
import subprocess
import tempfile
from pathlib import Path

from cassini.fleet.ports import SupervisorSource

# One file of every shape the image fingerprint hashes, so a change to any
# of them moves it: the package's own modules, the fleet subpackage's three
# kinds, the shipped profiles, and the two files at the root.
FILES = {
    "pyproject.toml": '[project]\nname = "cassini"\n',
    "Dockerfile.supervisor": "FROM python:3.12-slim\n",
    "cassini/__init__.py": "",
    "cassini/supervisor.py": "# the supervisor the image runs\n",
    "cassini/fleet/bake.py": "# the bake itself\n",
    "cassini/fleet/bake.sh": "# the builder's step\n",
    "cassini/fleet/cloud-init.yaml": "#cloud-config\n",
    "cassini/profiles/salesagent.toml": "[tool.cassini]\n",
}

# The supervisor source a test hands bake.bake() or builder_user_data()
# itself, rather than have the command resolve one: a placeholder checkout
# and fingerprint, as SRC holds salesagent's.
ROOT = "/a-checkout-of-cassini-main"
FINGERPRINT = "0123456789abcdef"


def source(fingerprint: str = FINGERPRINT, root: str = ROOT) -> SupervisorSource:
    """A bake's supervisor source: cassini's main checkout at `root`,
    whose image fingerprint is `fingerprint`, for a test that renders or
    runs a bake without resolving one."""
    return SupervisorSource(root=root, fingerprint=fingerprint)


# The stand-in as first committed, made once per test process and copied
# into each test's directory, as fleet_salesagent copies its own.
_FIRST: list[Path] = []


def _first() -> Path:
    if not _FIRST:
        root = Path(tempfile.mkdtemp(prefix="cassini-cassini-"))
        atexit.register(shutil.rmtree, root, ignore_errors=True)
        _FIRST.append(_commit_once(root / "remote"))
    return _FIRST[0]


def _commit_once(root: Path) -> Path:
    path = root / "cassini"
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    for name, text in FILES.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "--allow-empty", "-m", "cassini")
    return path


def _git(path: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, f"git {' '.join(args)}: {done.stderr}"
    return done.stdout.strip()


class Cassini:
    """The stand-in under a test's own remote directory: the template
    copied in, a repository with a `main` branch whose checkout the bake's
    source cache resolves and fingerprints."""

    def __init__(self, root: Path) -> None:
        self.path = root / "cassini"
        shutil.copytree(_first(), self.path, symlinks=True)

    @property
    def head(self) -> str:
        return _git(self.path, "rev-parse", "main")
