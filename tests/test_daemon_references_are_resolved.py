"""A write names only what the process resolved: a caller cannot mint a reference.

docs/architecture/daemon-boundary.md, design step 3 and its test obligation "A
write takes a resolved reference, not a constructed name". `Mutator`'s writes
take `ContainerRef`, `NetworkName` and `ImageRef`, and the property that makes
those types worth having is that only `cassini/daemon.py` can build one: a
caller gets a reference from an `Observer` answer or from the `Mutator` call
that created the thing. A `NewType` gives none of this -- `ContainerRef("x")`
runs anywhere, and the type checker is the only thing that ever looks.

Logic tests: no daemon is involved, because the claim is about who may
construct a value, not about anything Docker says.
"""

from __future__ import annotations

import pytest

from cassini import daemon
from tests import capabilities

REFERENCE_TYPES = [daemon.ContainerRef, daemon.NetworkName, daemon.ImageRef, daemon.VolumeName]


@pytest.mark.parametrize("ref_type", REFERENCE_TYPES, ids=lambda t: t.__name__)
def test_a_caller_cannot_build_a_reference_from_a_string(ref_type) -> None:
    """The name a caller composed is not a reference to anything the daemon has."""
    with pytest.raises(TypeError):
        ref_type("sa-composed-by-the-caller")


@pytest.mark.parametrize("ref_type", REFERENCE_TYPES, ids=lambda t: t.__name__)
def test_a_reference_is_not_a_plain_string(ref_type) -> None:
    """A `str` subclass would let any string stand in wherever a reference is
    asked for, which is the NewType hole by another route."""
    assert not issubclass(ref_type, str)


@pytest.fixture
def no_daemon(monkeypatch, tmp_path):
    """DOCKER_HOST at port 0, so that a write which wrongly reached docker
    would fail to connect rather than touch any real daemon, and could not pass
    for the refusal asserted below.

    Port 0 can never be listened on, so the connect fails in the kernel at once.
    A bound port that is not listening does not: macOS drops the SYN, and each
    docker call waited 25.5s on timers before failing (cassini-1686)."""
    config = tmp_path / "docker-config"
    config.mkdir()
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:0")
    monkeypatch.setenv("DOCKER_CONFIG", str(config))
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)


@pytest.mark.parametrize(
    "write",
    [
        lambda m: m.remove_containers(["sa-composed-pg"], because="a test"),
        lambda m: m.remove_network("sa-composed-net"),
        lambda m: m.remove_image("sa-composed-tests"),
        lambda m: m.exec_shell("sa-composed-pg", "true"),
        lambda m: m.remove_volume("sa-composed-data"),
    ],
    ids=["remove_containers", "remove_network", "remove_image", "exec_shell", "remove_volume"],
)
def test_a_mutator_write_refuses_a_plain_string(no_daemon, write) -> None:
    """Refused at the write, before any argv exists: a plain string is a name
    nobody resolved. `remove_leftover_container()` is the one write that takes
    a composed name, and its name says so."""
    with pytest.raises(TypeError, match="resolved by cassini.daemon"):
        write(capabilities.mutator())
