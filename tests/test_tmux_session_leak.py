"""A tmux session must not outlive the test that started it.

cassini-jvi. tests/tmux_harness.py's Session cleans up in __exit__, and this
project's own argument against relying on that is already written down in
cassini/lifecycle.py: "every leak in this system lives on the crash path: the
happy path tidies up, the crash path leaves everything behind forever". SIGKILL
skips __exit__, and an agent harness timing out mid-suite is exactly that.

The cost is not an idle process. The session runs `cassini stats`, which POLLS
the shared box on a timer, so a leaked session keeps hitting worker-vm
indefinitely from a test nobody is running -- on a machine that already has
concurrent agent sessions asserting on that box's state.

The sweep is therefore held to the same standard as cassini/reaper.py: it may
destroy only what it can PROVE is abandoned. The hardest test here is not that
it sweeps -- it is that it REFUSES to.
"""

from __future__ import annotations

import os
import subprocess
import uuid

import pytest

from tests.tmux_harness import Session, available, sweep_abandoned_sessions

pytestmark = [pytest.mark.capture, pytest.mark.tui]

requires_tmux = pytest.mark.skipif(not available(), reason="tmux not installed")


def _sessions() -> set[str]:
    out = subprocess.run(
        ["tmux", "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True, check=False
    )
    return {line.strip() for line in out.stdout.splitlines() if line.strip()}


def _make_raw_session(name: str) -> None:
    """A session created BEHIND the harness's back, so the test controls the
    name exactly -- which is the whole variable under test."""
    subprocess.run(
        ["tmux", "new-session", "-d", "-s", name, "-x", "80", "-y", "24", "sh -c 'sleep 600'"],
        check=True,
    )


def _kill(name: str) -> None:
    subprocess.run(["tmux", "kill-session", "-t", name], capture_output=True, check=False)


@requires_tmux
class TestTheSweepDestroysOnlyWhatItCanProveIsAbandoned:
    def test_a_session_whose_creator_is_gone_is_swept(self):
        """A pid that no longer exists is proof of abandonment."""
        dead = subprocess.run(["sh", "-c", "echo $$"], capture_output=True, text=True, check=True)
        dead_pid = int(dead.stdout.strip())  # exited before this line ran
        name = f"pytest-{dead_pid}-{uuid.uuid4().hex[:8]}"
        _make_raw_session(name)
        try:
            assert name in _sessions(), "the fixture session was not created, so this proves nothing"
            sweep_abandoned_sessions()
            assert name not in _sessions(), "a session whose creator is gone survived the sweep"
        finally:
            _kill(name)

    def test_a_session_whose_creator_is_alive_is_spared(self):
        """The test that matters most.

        This machine runs concurrent agent sessions. A sweep that kills a live
        peer's TUI mid-run is far worse than the leak it is fixing, which is why
        an age gate was rejected for this (see the bead): age cannot tell
        "abandoned" from "slow", and its failure destroys live work.
        """
        name = f"pytest-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        _make_raw_session(name)
        try:
            sweep_abandoned_sessions()
            assert name in _sessions(), "the sweep killed a session whose creator is still running"
        finally:
            _kill(name)

    def test_the_old_pidless_name_shape_is_left_alone(self):
        """The review's flagged risk.

        pytest-<8 hex> was the shape before this change and carries no pid, so
        nothing about it PROVES abandonment. Sweeping it on shape alone is the
        blanket prune cassini/reaper.py refuses -- and it would kill a session
        started by a peer running older code.
        """
        name = f"pytest-{uuid.uuid4().hex[:8]}"
        _make_raw_session(name)
        try:
            sweep_abandoned_sessions()
            assert name in _sessions(), "a pid-less pytest- session was swept without proof it was abandoned"
        finally:
            _kill(name)

    def test_a_session_this_harness_did_not_create_is_never_a_candidate(self):
        """Hand-made sessions live on this machine right now (clickrepro,
        loadtime, rawcap). A sweep that touches them is a bug, not a tidy-up."""
        name = f"not-ours-{uuid.uuid4().hex[:8]}"
        _make_raw_session(name)
        try:
            sweep_abandoned_sessions()
            assert name in _sessions(), "the sweep destroyed a session belonging to something else"
        finally:
            _kill(name)

    def test_the_sweep_survives_a_machine_with_no_tmux_sessions_at_all(self):
        """`tmux list-sessions` exits non-zero with "no server running" when
        nothing is up. A sweep that raises there would break every first
        Session() of a run on a clean machine."""
        sweep_abandoned_sessions()  # must not raise regardless of ambient state


@requires_tmux
class TestTheSweepRunsAtSetup:
    def test_constructing_a_session_sweeps_abandoned_ones_first(self):
        """Clean-at-START, for the reason cassini/lifecycle.py already gives:
        an exit hook cannot fire on SIGKILL, so cleanup must act at setup on
        evidence rather than at teardown on hope."""
        dead = subprocess.run(["sh", "-c", "echo $$"], capture_output=True, text=True, check=True)
        stale = f"pytest-{int(dead.stdout.strip())}-{uuid.uuid4().hex[:8]}"
        _make_raw_session(stale)
        try:
            assert stale in _sessions()
            with Session("sh -c 'sleep 600'", width=80, height=24):
                assert stale not in _sessions(), "constructing a Session did not sweep abandoned ones"
        finally:
            _kill(stale)

    def test_a_new_session_carries_its_creators_pid(self):
        """Without this the sweep has nothing to read, and every session
        created from here on would be un-sweepable for the same reason the old
        shape is."""
        with Session("sh -c 'sleep 600'", width=80, height=24) as s:
            assert s.name.startswith(f"pytest-{os.getpid()}-"), f"name carries no usable creator pid: {s.name}"
