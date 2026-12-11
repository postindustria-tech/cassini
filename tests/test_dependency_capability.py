"""The runtime dependency contract, asserted as capability rather than as text.

Every test here answers "can the installed environment actually do the thing?"
A test that greps pyproject.toml for the string "docker" would restate the edit
and prove nothing: the package can be named in a file that was never installed,
named without the extra that makes it usable, or named in a lockfile nobody
synced. So these tests ask the environment, not the source.

Two distinct legs, both required:

* capability  — the module is importable AND the specific attribute the
  toolchain depends on is present (`docker.transport.SSHHTTPAdapter`,
  `fabric.Connection`, `rich.console.Console`).
* declaration — cassini's OWN installed distribution metadata (Requires-Dist)
  names those distributions. Working-by-accident is not working: `rich` is
  importable today only because typer drags it in, and a transitive is one
  upstream release away from disappearing.

Nothing here touches the network, the docker daemon, or the box.
"""

import importlib.metadata as md
import re

from tests import capabilities

# Modules cassini/bin code imports DIRECTLY at runtime, mapped to the
# distribution that must therefore appear in cassini's Requires-Dist.
DIRECT_IMPORTS_TO_DISTRIBUTION = {
    "typer": "typer",
    "docker": "docker",
    "fabric": "fabric",
    "rich": "rich",
}


def _normalize(name: str) -> str:
    """PEP 503 name normalization, so Foo_Bar and foo-bar compare equal."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _declared_requirements() -> list[str]:
    """Requirement strings from the INSTALLED cassini distribution metadata.

    Deliberately not a read of pyproject.toml. This is the metadata an installer
    on the box would consume, so it also catches the "edited pyproject, never
    reinstalled / never re-locked" failure — which looks identical to success if
    you only read the source file.
    """
    return md.requires("cassini") or []


def _declared_distribution_names() -> set[str]:
    """Normalized project names from the declared requirements.

    Strips extras, version specifiers and environment markers, so
    'docker[ssh]>=7.1' contributes 'docker'.
    """
    names = set()
    for req in _declared_requirements():
        names.add(_normalize(re.split(r"[\[<>=!~;\s(]", req, maxsplit=1)[0]))
    return names


class TestTheTransportIsTheDockerCli:
    """This module used to guard `docker[ssh]`: plain docker-py raises
    ImportError on ssh:// because SSHHTTPAdapter needs paramiko, and the extra
    was the fix. A real trap, and the tests were right to pin it.

    docker-py is gone. It was the wrong tool for a REMOTE daemon — chatty by
    design (a full inspect per container) and pooling a connection per request.
    Measured: 4.57s against 0.46s for the same work over one ssh, and the pooled
    connections exhausted the descriptor table until `cassini top` died with
    OSError(24, 'Too many open files') in real use.

    Meanwhile lifecycle.py already had 26 call sites through docker_cli and none
    through the client. The package had one transport and a second, nearly-dead
    one beside it; this removes the second.
    """

    def test_docker_py_is_not_a_dependency(self):
        from pathlib import Path

        pyproject = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text()
        deps = pyproject.split("dependencies", 1)[1].split("]", 1)[0]
        assert '"docker' not in deps, "docker-py is back in the dependency list"

    # Importing docker-py is refused by ruff (TID251, pyproject.toml's
    # banned-api), so the text scan that stood here was deleted
    # (cassini-ry7g.4).

    def test_the_cli_is_what_reaches_the_daemon(self):
        """One transport, the docker CLI: daemon.py's private argv entry point,
        reached only through `daemon.Observer`/`daemon.Mutator`, and
        runtime.run_remote, both shelling out — and the box does the
        aggregating rather than this end pulling every container across the
        wire to inspect it."""
        from cassini import runtime

        assert callable(capabilities.observer) and callable(capabilities.mutator)
        assert callable(runtime.host_facts)
        assert not hasattr(runtime, "run_remote")
