"""Real-daemon scenario test for cassini-u39: `StatsApp`'s per-row 'k' kill,
driven over ACTUAL containers rather than a hand-built `RunState`.

The hazard the whole feature exists to prevent (Core Invariant, cassini-u39's
design): "a per-row kill must act on the exact (wid, run_id) pair the cursor
is over — never on whatever this worktree currently has running". A synthetic
one-run-per-worktree fixture cannot exercise that at all — it is only a real
question when a worktree carries TWO concurrent runs, which is exactly what
`tests/worlds.py`'s TWO_SIMULTANEOUSLY_LIVE_RUNS builds (cassini-qay.28: real
containers, real `cassini.run-id` labels, both supervisors up at once).

Sibling to tests/test_scenario_top.py — same `built_worlds`/`runs` fixtures
(tests/worlds.py, re-exported once by tests/conftest.py so the session-scoped
dind daemon and its eight worlds are paid for once), same
`pytest.mark.capture` / `requires_daemon` skip-vs-fail split documented there.
This file adds nothing to the daemon; it only feeds the SAME poll reply
top.py's own scenario tests already assert over into `StatsApp._render()`.
"""

from __future__ import annotations

import pytest
from textual.widgets import DataTable

from cassini import kill, state
from cassini.stats import BoxStats
from cassini.stats_app import StatsApp
from cassini.top import HostStats
from tests import capabilities, capture
from tests.test_stats_app import _plain

pytestmark = pytest.mark.capture

# ABSENCE of a daemon skips; the WRONG daemon fails (capture.DaemonRefused,
# raised inside the built_worlds/scenario_daemon fixtures). Matches
# tests/test_scenario_top.py's own requires_daemon exactly.
requires_daemon = pytest.mark.skipif(not capture.daemon_name(), reason="no local Docker daemon")


def _mine(runs: dict, wid: str) -> dict:
    """One world's runs out of the whole-daemon poll.

    Same slice tests/test_scenario_top.py's own `_mine` takes — eight worlds
    share one daemon, and `state._group` keys on `wid:run-id`, so per-world
    exactness is preserved by slicing before anything decides a row rather
    than by isolating the daemon per test.
    """
    return {k: r for k, r in runs.items() if r.wid == wid}


def _box_stats(runs: dict) -> BoxStats:
    """A BoxStats carrying REAL runs (from the scenario daemon's own poll)
    under host/disk/cache figures the kill-targeting behavior under test does
    not care about — StatsApp._render() paints them from whatever it is
    handed, exactly as a real _poll_and_render() tick would."""
    return BoxStats(
        host=HostStats(cores=8, load1=1.0, load5=1.0, mem_total_gb=32.0, mem_used_gb=8.0, psi_cpu=1.0),
        disk=None,
        cache=(),
        runs=runs,
        error=None,
    )


@requires_daemon
class TestPerRowKillTargetsTheExactRunSelected:
    """cassini-u39's Core Invariant, proven against real containers: pressing
    'k' on ONE row must call lifecycle.kill_supervisor with THAT row's own
    run_id, never the sibling concurrent run's — the exact hazard "killing
    the wrong one of two concurrent runs in the same worktree" this whole
    atom exists to close.

    show_all=True is passed through to StatsApp (which must route it into
    run_rows()) because top._visible() collapses two-simultaneously-live-runs
    to ONE row by default (test_scenario_top.py's own
    test_two_simultaneously_live_runs_still_collapse_to_one_row) — without
    it, only one of the two runs would ever be selectable and this scenario
    would pass vacuously over a one-row table.
    """

    @pytest.mark.asyncio
    async def test_pressing_k_kills_only_the_selected_runs_run_id(self, built_worlds, runs, monkeypatch):
        w = built_worlds["two-simultaneously-live-runs"]
        mine = _mine(runs, w.wid)
        assert len(mine) == 2, f"expected both concurrent runs for {w.wid} in the poll, got {list(mine)}"

        recorded: list[tuple[str, str | None]] = []

        def recording_kill_supervisor(observer, mutator, wid, *, run_id=None, force=False):
            recorded.append((wid, run_id))
            # A real kill_supervisor() always returns a Killed (cassini-21hq),
            # not a bare list -- cassini-0xop's _kill_and_notify() now reads
            # killed.supervisors directly (not just len()/truthiness) to word
            # a leftover-only cleanup correctly, so the mock must match the
            # real contract. This test only asserts WHICH (wid, run_id) got
            # called, never the notify() wording.
            return kill.Killed(supervisors=(f"{wid}-supervisor-fake",))

        # Patched at its DEFINITION module — cassini-u39's Refined
        # Implementation Plan (step 8) has action_kill_run() call
        # `kill.kill_supervisor(daemon.observer(), daemon.mutator(), wid, run_id=run_id)` — so this is the
        # real function, never actually reaching the scenario daemon.
        monkeypatch.setattr("cassini.kill.kill_supervisor", recording_kill_supervisor)

        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator(), show_all=True)
        # One column per run, headed by its RUN cell (cassini-8cd5).
        async with app.run_test(size=(200, 50)):
            app._render(_box_stats(mine))
            table = app.query_one("#runs", DataTable)
            assert len(table.columns) == 2, (
                f"two concurrent runs in one worktree produced {len(table.columns)} column(s) with "
                "show_all=True -- without both columns selectable this scenario is vacuous"
            )

            target_run_id, other_run_id = w.run_ids[0], w.run_ids[1]

            def _column_for(run_id: str) -> int:
                cell = f"{w.wid}:{run_id[:8]}"  # RUN is wid:run_id (cassini-qf6)
                return next(i for i, column in enumerate(table.ordered_columns) if _plain(column.label) == cell)

            target_column = _column_for(target_run_id)
            assert target_column != _column_for(other_run_id), "both runs' RUN cells resolved to the same column"

            table.move_cursor(column=target_column)
            app.action_kill_run()
            kill_workers = [wk for wk in app.workers if wk.group == "kill"]
            await app.workers.wait_for_complete(kill_workers)

        assert recorded, "action_kill_run() on a selected column never called lifecycle.kill_supervisor at all"
        # recorded[0], not recorded[-1] (cassini-5kxe): this scenario's runs are
        # genuinely live on the real dind daemon and the mock removes nothing,
        # so the handler's re-poll correctly finds the worktree still in flight
        # and correctly escalates to one more, UNSCOPED kill -- making the last
        # call (wid, None) by design. The invariant this test is named for is
        # about the SCOPED call: which run_id the selected COLUMN resolved to.
        # That is the first one, and it is asserted exactly as before.
        killed_wid, killed_run_id = recorded[0]
        assert {recorded_wid for recorded_wid, _ in recorded} == {w.wid}, (
            f"a kill attempt targeted a different worktree than the selected column's: {recorded!r}"
        )
        assert killed_wid == w.wid
        assert killed_run_id == target_run_id, (
            f"pressed kill on the column for run {target_run_id!r} but lifecycle.kill_supervisor was called "
            f"with run_id={killed_run_id!r} instead (the OTHER concurrent run is {other_run_id!r}) — this "
            "is the exact hazard cassini-u39 exists to close: killing the wrong one of two concurrent runs "
            "sharing a worktree."
        )


@requires_daemon
class TestFindSupervisorNarrowsToTheExactRunId:
    """The OTHER half of the same claim, unmocked: TestPerRowKillTargetsThe
    ExactRunSelected proves the UI asks for the right run_id; this proves
    lifecycle.find_supervisor/kill_supervisor's own run_id filter genuinely
    narrows against a REAL daemon, rather than trusting the --filter string
    is well-formed. Same real containers, same two-simultaneously-live-runs
    world -- this is the acceptance's actual locus (a real docker query),
    not a mock recording what it was called with.
    """

    def test_find_supervisor_with_run_id_returns_only_that_containers_id(
        self, built_worlds, runs, scenario_daemon, monkeypatch
    ):
        # state.find_supervisor(daemon.observer(), ) resolves its own docker context via
        # identity.docker_socket(), which reads DOCKER_HOST from the ambient
        # environment -- the built_worlds/runs fixtures instead poll the
        # scenario daemon through an explicit env dict passed to their own
        # subprocess calls, so calling find_supervisor() directly (as this
        # test does, unlike the mocked-kill_supervisor test above) needs
        # DOCKER_HOST pointed at the scenario daemon for real, or it queries
        # this machine's own default daemon and finds nothing.
        monkeypatch.setenv("DOCKER_HOST", scenario_daemon.host)

        w = built_worlds["two-simultaneously-live-runs"]
        mine = _mine(runs, w.wid)
        assert len(mine) == 2, f"expected both concurrent runs for {w.wid} in the poll, got {list(mine)}"

        target_run_id, other_run_id = w.run_ids[0], w.run_ids[1]

        both = state.find_supervisor(capabilities.observer(), w.wid)
        assert len(both) == 2, f"expected both supervisors for {w.wid} with no run_id filter, got {both}"

        only_target = state.find_supervisor(capabilities.observer(), w.wid, run_id=target_run_id)
        assert len(only_target) == 1, (
            f"find_supervisor(run_id={target_run_id!r}) returned {len(only_target)} container(s), "
            f"expected exactly 1 -- the filter did not narrow correctly: {only_target}"
        )
        assert only_target[0] in both and only_target != both, (
            "the run_id-filtered result must be a strict subset of the unfiltered one"
        )

        only_other = state.find_supervisor(capabilities.observer(), w.wid, run_id=other_run_id)
        assert only_other != only_target, (
            f"find_supervisor(run_id={target_run_id!r}) and find_supervisor(run_id={other_run_id!r}) "
            f"returned the SAME container -- the run_id filter is not distinguishing the two runs at all"
        )
