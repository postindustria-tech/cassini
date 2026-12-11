"""cassini-c7vj: a run id shown on screen resolves back to the run it names.

`cassini top`, `top --history` and the `cassini stats` TUI show a run as
`wid:<first 8 hex of its run id>`, the string their own help text tells a
caller to paste into `cassini status`/`fetch`/`follow`/`logs`/`kill`. Those
commands compared the pasted run id with `==` against the full 32-character
id, so the shown string never resolved: `status` fell through to the newest
run and printed "SUBJECT CHANGED" about the very run the caller had named, and
`kill` scoped its label query to a run id no container carries.

The fix is one key type (`model.RunKey`) that every surface renders and every
command resolves, not a longer slice of the id. A shown key resolves by prefix
to exactly one run; a prefix that names two runs names neither, because a
guess is a confident wrong answer.

The logic tests pass values: RunStates built from labelled observations, the
same way tests/test_model.py builds them, with no daemon. The last test runs
the same round trip over a real poll of the scenario daemon.
"""

from __future__ import annotations

import pytest

from cassini import labels, main, model, state, top
from cassini.model import DaemonTime, Observation, RunState
from tests import capabilities

WID = "sa-1f2e3d4c"
OTHER_WID = "sa-9a8b7c6d"
# Two real-shaped run ids (uuid4().hex, what lifecycle mints) of one worktree.
RUN_A = "3c9e1a7f5b2d4e6f8a0b1c2d3e4f5a6b"
RUN_B = "d41d8cd98f00b204e9800998ecf8427e"
# Two run ids sharing their first eight characters, which is what the screen shows.
TWIN_1 = "abcdef1200000000000000000000aaaa"
TWIN_2 = "abcdef1299999999999999999999bbbb"


def _run(wid: str, run_id: str, *, running: bool = True) -> RunState:
    state = {"Running": running, "StartedAt": "2026-08-19T12:00:00.000000000Z", "ExitCode": 0}
    if not running:
        state["FinishedAt"] = "2026-08-19T12:04:00.000000000Z"
    obs = Observation(
        {
            "State": state,
            "Config": {
                "Labels": {
                    labels.OWNER: labels.OWNER_VALUE,
                    labels.ROLE: labels.Role.SUPERVISOR.value,
                    labels.KIND: labels.Kind.RUN.value,
                    labels.WID: wid,
                    labels.RUN_ID: run_id,
                    labels.WORKDIR: f"/srv/sa-runs/{wid}",
                }
            },
        }
    )
    return RunState(observed_at=DaemonTime(info={"SystemTime": "2026-08-19T12:05:00.000000000Z"}), containers=(obs,))


def _poll(*runs: RunState) -> dict[str, RunState]:
    """Keyed the way state._group keys a poll: `wid:run_id`."""
    return {f"{r.wid}:{r.run_id}": r for r in runs}


def _resolve(shown: str, runs: dict[str, RunState]):
    """What `cassini status <shown>` looks up: the wid half, then the run it names."""
    return main.run_by_id(runs, main.resolve_wid(shown), main.requested_run_id(shown))


class TestTheShownRunIdResolvesToTheRunItNames:
    def test_every_live_view_run_cell_resolves_to_its_own_row(self) -> None:
        """The reported defect: two runs of one worktree, each row's RUN cell
        pasted back must name THAT row's run, not nothing."""
        runs = _poll(_run(WID, RUN_A), _run(WID, RUN_B, running=False))
        ordered, _hidden = top.rows(runs, show_all=True)

        assert len(ordered) == 2
        for row in ordered:
            found = _resolve(row["RUN"], runs)
            assert found is runs[row["_key"]], (
                f"the RUN cell {row['RUN']!r} does not resolve to the run it was drawn from "
                f"({row['_key']}); `cassini status {row['RUN']}` reports a different run"
            )

    def test_every_history_run_cell_resolves_to_its_own_run(self) -> None:
        """`top --history` shows the same identity, and it must round-trip too."""
        runs = _poll(_run(WID, RUN_A, running=False), _run(OTHER_WID, RUN_B, running=False))
        table = top.history_table(runs)
        run_column = next(c for c in table.columns if c.header == "RUN")
        cells = [str(c) for c in run_column.cells]

        assert len(cells) == 2
        assert {_resolve(cell, runs).run_id for cell in cells} == {RUN_A, RUN_B}

    def test_the_full_run_id_still_resolves(self) -> None:
        runs = _poll(_run(WID, RUN_A), _run(WID, RUN_B))

        assert _resolve(f"{WID}:{RUN_A}", runs) is runs[f"{WID}:{RUN_A}"]

    def test_a_prefix_of_another_worktrees_run_names_nothing(self) -> None:
        """The wid half is part of the identity: a run id prefix under the wrong
        worktree is not that run."""
        runs = _poll(_run(OTHER_WID, RUN_A))

        assert _resolve(f"{WID}:{RUN_A[:8]}", runs) is None

    def test_a_prefix_naming_two_runs_names_neither(self) -> None:
        """Eight hex characters can collide. A prefix two runs share must be
        refused with both named, never answered with whichever came first."""
        runs = _poll(_run(WID, TWIN_1), _run(WID, TWIN_2))

        with pytest.raises(ValueError, match="names 2 runs") as refused:
            _resolve(f"{WID}:{TWIN_1[:8]}", runs)
        assert TWIN_1 in str(refused.value) and TWIN_2 in str(refused.value)

    def test_kill_and_containers_scope_by_the_full_id_of_the_run_the_cell_names(self) -> None:
        """lifecycle's label filter matches a run id exactly, so the commands
        that scope a Docker query by it complete the shown prefix first."""
        runs = _poll(_run(WID, RUN_A), _run(WID, RUN_B))
        cell = next(row["RUN"] for row in top.rows(runs, show_all=True)[0] if row["_key"].endswith(RUN_A))

        assert main._completed_run_id(cell, WID, runs) == RUN_A

    def test_a_full_id_the_poll_does_not_hold_is_passed_on_unchanged(self) -> None:
        """A run the poll missed keeps the id the caller gave, so the label
        query still decides what exists, exactly as before."""
        assert main._completed_run_id(f"{WID}:{RUN_A}", WID, _poll(_run(WID, RUN_B))) == RUN_A
        assert main._completed_run_id(WID, WID, _poll(_run(WID, RUN_B))) is None

    def test_a_kill_is_refused_on_a_prefix_two_runs_share(self) -> None:
        with pytest.raises(ValueError, match="names 2 runs"):
            main._completed_run_id(f"{WID}:{TWIN_1[:8]}", WID, _poll(_run(WID, TWIN_1), _run(WID, TWIN_2)))

    def test_the_key_reads_back_what_it_writes(self) -> None:
        key = model.RunKey(WID, RUN_A)

        assert model.RunKey.parse(str(key)) == key
        assert str(key) == f"{WID}:{RUN_A}", "the full form is the poll's own key"
        assert model.RunKey.parse(key.shown).names(WID, RUN_A)
        assert model.RunKey.parse(WID) == model.RunKey(WID), "a bare wid names a worktree, not a run"


@pytest.mark.capture
def test_every_shown_run_id_on_a_real_poll_resolves_to_its_own_run(built_worlds, poll, runs, monkeypatch) -> None:
    """The same round trip over a real poll of the scenario daemon, whose run
    ids are minted the way lifecycle mints them (uuid4().hex). The fixtures
    start the isolated daemon lazily and refuse without one, so this module does
    no work at import."""
    two = built_worlds["two-runs-one-worktree"]
    ordered, _hidden = top.rows(runs, show_all=True)
    mine = [row for row in ordered if row["_key"].startswith(f"{two.wid}:")]

    assert {runs[row["_key"]].run_id for row in mine} == set(two.run_ids), "both runs of the world have a row"
    for row in mine:
        assert _resolve(row["RUN"], runs) is runs[row["_key"]], f"{row['RUN']!r} does not name its own run"

    # What `cassini status <cell>` resolves through, over that same real poll:
    # the named run, and the caller's id completed to its full id, which is
    # what reconcile() compares before it would print "SUBJECT CHANGED".
    reading = state.runs_from(poll)
    monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: reading)
    for row in mine:
        target = main.resolve_target(capabilities.observer(), row["RUN"], two.wid)
        assert target.run is not None and target.run.run_id == runs[row["_key"]].run_id
        assert target.asked == target.run.run_id, f"{row['RUN']!r} was not completed to the run it names"
