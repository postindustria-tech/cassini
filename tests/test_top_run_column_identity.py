"""cassini-qf6: `cassini stats`/`cassini top`'s "RUN" column must show a
value a caller can actually act on -- pass to `cassini status`/`kill`/`fetch`
-- not a value that silently cannot be looked up.

## The bug this pins

top.rows() (top.py:441-475) renders 'RUN': (run.run_id or '-')[:8] -- the
first 8 hex chars of the run_id, a fresh UUID minted per invocation. But
cassini/main.py's status()/kill()/fetch() all take their id_ argument as a
bare WID (help text: 'Run id (sa-<hash>)') and pass it straight to
latest_run(wid)/kill_supervisor(wid) with no run_id lookup path at all.

Live-confirmed: a user/agent reading only the TUI's RUN cell for worktree
salesagent-sbsweep saw '733e7f18' -- passing that to `cassini status
733e7f18` would silently fail to find the run (worktree_id()'s own hash
scheme never produces a bare 8-hex-char string with no 'sa-' prefix, and
even with the prefix it is the WRONG hash -- a run_id, not a wid hash). The
launch banner (bin/salesagent-remote-run) only ever prints the wid
('sa-67ae7993'), so the two surfaces show genuinely different identity
strings for the exact same run.
"""

from __future__ import annotations

from cassini import labels as lbl
from cassini import main, model, top
from tests.test_model import daemon_at


def _running_supervisor(*, wid: str, run_id: str) -> model.Observation:
    return model.Observation(
        {
            "State": {"Running": True, "StartedAt": "2026-08-17T10:00:00.000000000Z"},
            "Config": {
                "Labels": lbl.build(
                    role=lbl.Role.SUPERVISOR,
                    wid=wid,
                    worktree="salesagent-sbsweep",
                    run_id=run_id,
                    kind=lbl.Kind.RUN,
                )
            },
        }
    )


class TestTheRunColumnIsSomethingACallerCanActOn:
    def test_acting_on_the_run_cell_must_find_the_same_run(self) -> None:
        """Fix-direction-agnostic invariant: whatever value the TUI's RUN
        column shows, feeding it to the SAME lookup main.status()/fetch()
        use (main.latest_of, PURE and box-free) must find THIS run. Today it
        does not -- the RUN cell is a run_id prefix, and latest_of() filters
        on r.wid, which is a structurally different string."""
        wid = "sa-67ae7993"
        run_id = "733e7f1855d84a1db75db671b2675170"
        run = model.RunState(
            observed_at=daemon_at("2026-08-17T10:06:00.000000000Z"),
            containers=(_running_supervisor(wid=wid, run_id=run_id),),
        )
        runs = {f"{wid}:{run_id}": run}

        rows, _hidden = top.rows(runs)
        assert len(rows) == 1, f"expected exactly one row for the one live run: {rows}"
        run_cell = rows[0]["RUN"]

        found = main.latest_of(runs, run_cell)

        assert found is run, (
            f"cassini-qf6: acting on the TUI's RUN cell ({run_cell!r}) via the same lookup "
            f"`cassini status`/`fetch` use did not find this run -- a caller reading only the RUN "
            f"column cannot reach the run it names. main.latest_of(runs, {run_cell!r}) returned {found!r}, "
            f"not the run keyed by wid {wid!r}"
        )
