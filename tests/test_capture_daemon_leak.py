"""cassini-0sy: the capture harness must not leak dind daemons on a hard kill.

`tests/capture.py::_isolated_daemon` starts a privileged dind container and
passes `--rm`. That looked like coverage and is not: `--rm` removes a container
when it EXITS, and a dind daemon is a long-running server that never exits on
its own. The only thing that stops it is `worlds.py::scenario_daemon`'s
`finally`, which cannot run on SIGKILL -- so a killed test session leaves a
privileged container running, holding a published port, forever. Seven of them
were found alive on this machine, aged 4h to 43h.

This project already has an answer to that class of problem, and it is not a
better exit hook. `cassini/lifecycle.py`: "every leak in this system lives on
the crash path: the happy path tidies up, the crash path leaves everything
behind forever" -- so it cleans at START, from labels, which survive in
Docker's own store across a reboot.

## Why abandonment is decided by the CREATOR'S PID, not by age

This working tree is shared between concurrent agent sessions, so a sweep is
one careless predicate away from destroying a peer's live daemon mid-run --
the cross-tenant blast radius `cassini/reaper.py`'s opening docstring refuses a
blanket prune for. An age gate only makes that unlikely: a session paused on a
breakpoint owns a genuinely live daemon at any age.

The creating process's liveness decides it instead, and its failure mode is the
safe one: a recycled pid reads as ALIVE and the sweep declines, which costs one
more cycle of leak. Age would fail the other way.

These tests run against this machine's REAL daemon -- the locus where the
acceptance lives. Nothing here is mocked: real containers, real labels, real
kills.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from tests import capture

pytestmark = pytest.mark.capture

requires_daemon = pytest.mark.skipif(not capture.daemon_name(), reason="no local Docker daemon")

REPO = Path(__file__).resolve().parent.parent

# A pid that cannot exist. macOS caps pid_max at 99998, so this is permanently
# dead -- deterministic, with none of the reuse risk of recycling a real one.
DEAD_PID = 999999


def _stamped(session: str, pid: int, suffix: str) -> str:
    """A container carrying exactly the labels a leaked capture daemon carries.

    `alpine sleep`, not a real dind: what is under test is the sweep's
    PREDICATE over labels, and a privileged daemon costs ~17s to become ready
    while proving nothing extra about a label comparison. The end-to-end test
    below pays that cost once, against a real one.
    """
    name = f"cassini-capture-{session}-{suffix}"
    capture._docker(
        "run",
        "-d",
        "--name",
        name,
        "--label",
        f"{capture.CAPTURE_LABEL}={session}",
        "--label",
        f"{capture.CAPTURE_PID_LABEL}={pid}",
        "alpine",
        "sleep",
        "300",
    )
    return name


def _exists(name: str) -> bool:
    return bool(capture._docker("ps", "-aq", "--filter", f"name=^{name}$", check=False).strip())


@pytest.fixture
def session_id() -> str:
    """A label value unique to one test, so a failure cannot strand a container
    that a later run would mistake for a real leak."""
    sid = uuid.uuid4().hex[:8]
    yield sid
    ids = capture._docker("ps", "-aq", "--filter", f"label={capture.CAPTURE_LABEL}={sid}", check=False).split()
    if ids:
        capture._docker("rm", "-f", "-v", *ids, check=False)


@requires_daemon
def test_a_container_whose_creator_is_gone_is_swept(session_id) -> None:
    """The leak itself: nothing is left to remove it, so the next run must."""
    orphan = _stamped(session_id, DEAD_PID, "orphan")
    assert _exists(orphan), "the fixture failed to create the container under test"

    capture.sweep_abandoned_capture_containers()

    assert not _exists(orphan), (
        "a capture container whose creating process is gone survived the sweep; this is the leak cassini-0sy is about"
    )


@requires_daemon
def test_a_container_whose_creator_is_alive_is_spared(session_id) -> None:
    """The one that matters most. This machine runs concurrent agent sessions
    against one Docker daemon, so a sweep that cannot tell a peer's live run
    from an abandoned one is worse than the leak it fixes."""
    live = _stamped(session_id, os.getpid(), "live")

    capture.sweep_abandoned_capture_containers()

    assert _exists(live), (
        "the sweep removed a capture container whose creating process is STILL RUNNING -- "
        "on this shared machine that is a peer session's daemon destroyed mid-run"
    )


@requires_daemon
def test_a_container_with_no_pid_label_is_left_alone(session_id) -> None:
    """The seven leaks found on this machine predate the pid label entirely.
    They must be removed by hand, not by widening the sweep to a name prefix --
    acting on `cassini-capture-*` would work and is exactly the guessing the
    label schema exists to replace (cassini/reaper.py:12-17). Unprovable
    ownership means LEFT ALONE, permanently."""
    name = f"cassini-capture-{session_id}-nopid"
    capture._docker(
        "run", "-d", "--name", name, "--label", f"{capture.CAPTURE_LABEL}={session_id}", "alpine", "sleep", "300"
    )

    capture.sweep_abandoned_capture_containers()

    assert _exists(name), (
        "the sweep removed a container it could not prove it owns the lifecycle of; "
        "unprovable ownership must mean left alone"
    )


@requires_daemon
def test_a_foreign_container_is_never_a_candidate(session_id) -> None:
    """No cassini.capture label at all: another tenant's container, which this
    machine has plenty of."""
    name = f"not-ours-{session_id}"
    try:
        capture._docker("run", "-d", "--name", name, "alpine", "sleep", "300")

        capture.sweep_abandoned_capture_containers()

        assert _exists(name), "the sweep touched a container carrying none of our labels"
    finally:
        capture._docker("rm", "-f", "-v", name, check=False)


@requires_daemon
def test_a_real_killed_session_leaves_no_daemon_behind(session_id) -> None:
    """The acceptance, end to end, against a REAL dind daemon and a REAL kill.

    A child process starts an isolated daemon exactly as the session fixture
    does, then is SIGKILLed -- the one signal no `finally`, no `__exit__` and
    no `--rm` can survive. The next capture session must clean it up.

    Costs one real daemon start (~17s). Paid once, here, because a label
    comparison over `alpine sleep` cannot prove that `_isolated_daemon` itself
    stamps what the sweep reads -- and that wiring is the whole fix.
    """
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"import sys; sys.path.insert(0, {str(REPO)!r})\n"
            "from tests import capture\n"
            f"host, cid = capture._isolated_daemon({session_id!r})\n"
            "print(cid, flush=True)\n"
            "import time; time.sleep(300)\n",
        ],
        stdout=subprocess.PIPE,
        text=True,
        cwd=str(REPO),
    )
    try:
        cid = (child.stdout.readline() or "").strip()
        assert cid, "the child never reported a daemon container id"
        assert _exists(f"cassini-capture-{session_id}"), "the child's daemon is not on this daemon"

        child.kill()
        child.wait(timeout=30)
        # The container is still UP: --rm fires on EXIT, and a dind daemon
        # does not exit when the process that started it dies. That is the bug.
        assert _exists(f"cassini-capture-{session_id}"), (
            "premise broken -- the daemon vanished on its own, so this test would pass vacuously"
        )

        capture.sweep_abandoned_capture_containers()

        assert not _exists(f"cassini-capture-{session_id}"), (
            "a real killed session's dind daemon survived the next run's sweep"
        )
    finally:
        if child.poll() is None:
            child.kill()
        capture._docker("rm", "-f", "-v", f"cassini-capture-{session_id}", check=False)


@requires_daemon
def test_starting_an_isolated_daemon_sweeps_first(session_id, monkeypatch) -> None:
    """The wiring. A sweep nothing calls is the leak with extra code.

    It has to run at SETUP rather than teardown for the reason the whole design
    rests on: teardown is precisely what a killed session skips.
    """
    called: list[str] = []
    monkeypatch.setattr(capture, "sweep_abandoned_capture_containers", lambda: called.append("swept"))
    # Stop before the expensive part: the assertion is that the sweep already
    # ran by the time daemon creation is attempted, not that a daemon starts.
    # Only `run` is intercepted -- `_isolated_daemon`'s first act is
    # require_local_daemon(), which asks the daemon its name and must still work.
    real_docker = capture._docker

    def only_block_run(*args, **kw):
        if args and args[0] == "run":
            raise RuntimeError("stop-after-sweep")
        return real_docker(*args, **kw)

    monkeypatch.setattr(capture, "_docker", only_block_run)

    with pytest.raises(RuntimeError, match="stop-after-sweep"):
        capture._isolated_daemon(session_id)

    assert called == ["swept"], "_isolated_daemon created a daemon without sweeping abandoned ones first"
