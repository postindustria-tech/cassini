"""Waiting for an event must not be a race against the machine's speed.

cassini-1b7. tests/tmux_harness.py's wait_until() decides pass/fail by polling
a predicate against a fixed deadline, so every test built on it is partly a
measurement of how busy the box is. That number has already been retuned once
(6.0 -> 12.0, cassini-mwx) and the same class of failure came back under
different contention, which is what makes a third retune the wrong move.

Contention is modelled here by SLOWING THE APP rather than by loading the
machine. From the harness's side those are the same fact: an app that takes 14s
to exit is indistinguishable from a 1s app on a box oversubscribed 14x, and only
one of the two is reproducible on demand. A test that tried to create real load
would itself be a race.

Note what these tests do NOT pin: whether the wait polls or subscribes to an
event. They pin the property -- the verdict does not depend on machine speed,
and a genuinely stuck app still fails rather than hanging the suite. That
independence is why they survived the implementation being rewritten mid-ticket.
"""

from __future__ import annotations

import subprocess
import time
import uuid

import pytest

from tests.tmux_harness import Session, available

pytestmark = [pytest.mark.capture, pytest.mark.tui]

requires_tmux = pytest.mark.skipif(not available(), reason="tmux not installed")

# The default wait_until() budget at the time this test was written was 12.0s.
# 14s is chosen to sit just past it: a session that exits after this delay is
# one the OLD deadline-based wait could not have waited for, and the NEW
# event-based wait does not care about at all. Deliberately not 60s or 300s --
# the point is to cross the old boundary, not to make the suite slow.
SLOWER_THAN_THE_OLD_BUDGET = 14


@requires_tmux
class TestWaitingForAnAppToExit:
    def test_it_waits_for_the_actual_exit_however_slow_the_machine_is(self):
        """The bug, stated as a test.

        Under the old mechanism this is a timeout: the app is alive at every
        poll until 14s, and the deadline lands at 12s. Under an event-driven
        wait there is no deadline in the success path at all, so the app's
        speed simply stops being part of the verdict.
        """
        with Session(f"sh -c 'sleep {SLOWER_THAN_THE_OLD_BUDGET}'", width=80, height=24) as s:
            s.wait_for_exit()
            assert not s.is_alive(), "wait_for_exit returned while the session was still running"

    def test_an_app_that_already_exited_does_not_hang_the_waiter(self):
        """The race the whole design rests on.

        If the exit signal were only delivered to a waiter already listening,
        an app that finished before the test got around to asking would block
        forever -- turning a flaky test into a hanging one, which is worse.
        Proven here rather than trusted to tmux's documentation.
        """
        with Session("sh -c 'exit 0'", width=80, height=24) as s:
            time.sleep(2)  # let it finish well before anyone waits
            s.wait_for_exit()
            assert not s.is_alive()

    def test_a_hung_app_still_fails_rather_than_blocking_the_suite_forever(self):
        """Removing the budget must not remove the hang detector.

        A bound that contention cannot reach is not a race; a missing bound is
        a hung CI job. The distinction is the entire point of the change, so
        both halves get asserted.
        """
        with Session("sh -c 'sleep 600'", width=80, height=24) as s:
            with pytest.raises(AssertionError):
                s.wait_for_exit(hang_after=2.0)
            assert s.is_alive(), "the hang detector killed the session instead of just reporting"


@requires_tmux
class TestTheSessionStillEndsCleanly:
    """The review's finding 1, discharged empirically rather than by argument.

    An earlier draft made exit observable by appending a signalling command to
    the session, which meant the session ran one more command after the app
    quit. Four tests in test_stats_tui_e2e.py assert on is_alive() in the
    positive direction and one is named
    test_q_exits_cleanly_and_leaves_no_process_behind, so "the extra command is
    only microseconds" was exactly the kind of claim this ticket exists because
    someone made twice -- and it was these tests that caught it, with a 120s
    hang no amount of contention explains. That draft was dropped (see
    Session.wait_for_exit's docstring); these stay, because the property they
    check is worth holding whatever the implementation does next.
    """

    def test_the_tmux_session_is_gone_once_the_app_has_exited(self):
        with Session("sh -c 'exit 0'", width=80, height=24) as s:
            s.wait_for_exit()
            assert not s.is_alive(), "the session outlived the app it was running"

    def test_no_process_from_the_session_survives_it(self):
        # Unique to this run: pgrep sees every process on the machine, and
        # another worktree's hook may be running this same test (the gate on
        # e964f93 failed on the other run's sleep).
        marker = f"cassini-1b7-liveness-probe-{uuid.uuid4().hex}"
        with Session(f"sh -c 'sleep 600 # {marker}'", width=80, height=24) as s:
            assert s.is_alive()
        # __exit__ has run; nothing carrying the marker may still be running.
        found = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True, check=False)
        assert found.returncode != 0, f"the session left a process behind: {found.stdout.strip()}"
