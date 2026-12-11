"""Which run `cassini status` is talking about, over real containers.

cassini-qay.2, step 8. Two deciders, both over a real poll of a real daemon:

    main.latest_of(runs, wid)   which run of this worktree status reports on
    state.is_live(wid)  whether that worktree is busy right now

## What is deliberately NOT covered

The exit code `cassini status` PRINTS comes from the run MANIFEST
(main.run_manifest:576, reconcile:692), read off the box over rsync. No local
world can produce it, and a file claiming to cover "cassini status" while
covering only the container-derived half would be the overstatement this epic
keeps finding. What is covered is `RunState.exit_code` — the container-derived
answer — and the CHOICE of which run to report, which is where the reported
defect ("status reports a previous run's exit code") actually lives.

`state.is_live` reaches the box through `runtime.run_remote`. That one seam is
replaced with a local `bash -c` carrying the scenario daemon's DOCKER_HOST, so
the real `_poll -> _parse -> _group -> is_live` chain runs unmodified against
the isolated daemon and never against the developer's own. See
`worlds.local_run_remote` for why the substitution is at the transport and not
at the decision.
"""

from __future__ import annotations

import pytest
import typer

from cassini import labels as lbl
from cassini import main, state
from tests import capabilities, capture, worlds

pytestmark = pytest.mark.capture

requires_daemon = pytest.mark.skipif(not capture.daemon_name(), reason="no local Docker daemon")


@pytest.fixture
def local_state(scenario_daemon, built_worlds, monkeypatch):
    """`state`'s own transport, pointed at the scenario daemon.

    The whole read path runs for real; only the ssh hop is replaced, and it is
    replaced with something that provably cannot reach the box.
    """
    worlds.use_scenario_daemon_for_state(monkeypatch, scenario_daemon)
    return scenario_daemon


@requires_daemon
def test_status_reports_this_run_and_not_the_previous_one(built_worlds, runs) -> None:
    """Two runs in one worktree: the live one is the one status is about.

    The reported defect is a status header describing one run above totals
    belonging to another. `latest_of` orders by the SUPERVISOR's clock — not by
    `RunState.started_at`, which follows the work container and is None for every
    finished run, i.e. for every run status is ever asked about.

    The older run exited 7. If it ever wins this choice, status prints a failure
    for a run that is currently passing.
    """
    w = built_worlds["two-runs-one-worktree"]
    older, newer = w.run_ids

    latest = main.latest_of(runs, w.wid)
    assert latest is not None
    assert latest.run_id == newer
    assert latest.run_id != older

    assert latest.exit_code is None, "a running supervisor has no exit code; 0 would read as 'passed'"
    previous = next(r for r in runs.values() if r.run_id == older)
    assert previous.exit_code == 7, "the earlier run really did fail; the assertion above is not vacuous"


@requires_daemon
def test_a_worktree_with_nothing_running_is_not_live(built_worlds, local_state) -> None:
    """`is_live` is the ONE definition, and it answers from containers only.

    Four hand-synchronised copies of this rule (top.py, salesagent-remote-run,
    main.reconcile, the ATTACH heuristic) drifted, and a run orphaned by a host
    panic stayed `testing` forever because the file it was read from was never
    cleaned up. A container either exists and is running, or it does not.

    finished-run-2 has an exited supervisor and an exited work container: nothing
    is running, so it is not live. The PRIMARY finished-run world is deliberately
    not used here — its stack is still winding down, so it IS live, which is a
    fact about that world and not a contradiction.
    """
    assert state.is_live(capabilities.observer(), built_worlds["finished-run-2"].wid) is False
    assert state.is_live(capabilities.observer(), built_worlds["expired-corpse"].wid) is False


@requires_daemon
def test_a_worktree_with_work_or_a_supervisor_running_is_live(built_worlds, local_state) -> None:
    """Live means work OR a supervisor — never a warm sidecar.

    A sidecar runs for hours with nothing using it. Counting it made an IDLE
    workspace look busy, and `cassini is-live` sits on the critical path of every
    launch, so a false "busy" blocks a run that should start.
    """
    assert state.is_live(capabilities.observer(), built_worlds["live-run"].wid) is True
    assert state.is_live(capabilities.observer(), built_worlds["two-runs-one-worktree"].wid) is True
    assert state.is_live(capabilities.observer(), built_worlds["warm-sidecar"].wid) is False


@requires_daemon
def test_a_finished_run_still_says_what_it_exited_with(built_worlds, runs) -> None:
    """The container-derived exit code, from the supervisor whose life IS the run.

    Docker reports ExitCode 0 both for a container still running and for one that
    never started, so reading it without checking Running first turns "in
    progress" into "succeeded" — which is the false green this epic is named for.
    """
    w = built_worlds["expired-corpse"]
    run = main.latest_of(runs, w.wid)

    assert run is not None
    assert run.supervisor is not None and run.supervisor.running is False
    assert run.exit_code == 0
    assert run.duration is not None, "a finished run knows how long it took"


@requires_daemon
def test_an_ad_hoc_slice_does_not_displace_the_full_run_it_shares_a_worktree_with(built_worlds, runs) -> None:
    """cassini-zn0: a `cassini test` slice must not become "this worktree's run".

    `cassini wid` is a pure function of the worktree path, so a slice and a
    full run launched from the same worktree carry the SAME `cassini.wid`
    while writing under DIFFERENT roots (/srv/sa-tests vs /srv/sa-runs). Every
    lookup `cassini status`, `follow` and `kill` make keys on that wid alone,
    and `latest_of` breaks the tie by the supervisor's clock -- so the slice,
    being younger, wins.

    Observed live: a full run in flight since 08:45 was displaced at 09:08 by a
    subagent's slice, and `cassini status` then read the OTHER root's manifest
    and reported `state: UNKNOWN -- the box's manifest belongs to a different
    run`. The full run's own exit code and suite totals were never reported.

    The run being asked about is the FULL RUN. Whatever gives a slice an
    identity of its own -- a distinct wid, or a refusal to start one beside an
    in-flight run -- this is the invariant it has to buy: a transient slice
    never answers for the baseline.
    """
    w = built_worlds["slice-beside-a-full-run"]
    full_run, slice_run = w.run_ids

    latest = main.latest_of(runs, w.wid)

    assert latest is not None
    assert latest.run_id != slice_run, (
        "the ad-hoc slice displaced the full run it shares a worktree with: "
        "`cassini status`/`follow`/`kill` for this worktree now answer for the slice, "
        "and the full run's own bookkeeping is unreachable under its own id (cassini-zn0)"
    )
    assert latest.run_id == full_run
    assert latest.kind is lbl.Kind.RUN

    # Not vacuous: the slice really is present, really is live, and really does
    # carry the same wid -- the collision is real, only its consequence is not.
    slice_state = next(r for r in runs.values() if r.run_id == slice_run)
    assert slice_state.wid == latest.wid
    assert slice_state.kind is lbl.Kind.TEST
    assert slice_state.is_running


@requires_daemon
def test_a_finished_full_run_does_not_outrank_the_slice_that_is_actually_happening(built_worlds, runs) -> None:
    """The other half of cassini-zn0, and the trap in fixing it.

    A rule that simply preferred `Kind.RUN` would answer with this worktree's
    finished run -- exit 7, over some time ago -- while a slice is live in the
    same worktree right now. That is a finished failure presented as the
    current state: cassini-03k.16's shape ("an old run's exit code as this
    one's") reintroduced by the fix for its sibling.

    So the preference is only ever among RUNNING full runs. With none running,
    this falls through to the supervisor's clock exactly as before.
    """
    w = built_worlds["slice-beside-a-finished-run"]
    finished_run, slice_run = w.run_ids

    latest = main.latest_of(runs, w.wid)

    assert latest is not None
    assert latest.run_id == slice_run, (
        "a FINISHED full run outranked the live slice beside it: `cassini status` would report "
        "exit=7 from a run that is over as this worktree's current state"
    )
    assert latest.kind is lbl.Kind.TEST
    assert latest.is_running

    # Not vacuous: the finished run really is a Kind.RUN and really did fail,
    # so it is exactly the row a kind-preferring rule would have picked.
    older = next(r for r in runs.values() if r.run_id == finished_run)
    assert older.kind is lbl.Kind.RUN
    assert older.is_running is False
    assert older.exit_code == 7


@requires_daemon
def test_a_worktree_running_only_a_slice_still_reports_that_slice(built_worlds, runs) -> None:
    """Non-regression for the overwhelmingly common case: no full run is
    involved at all, so nothing about the cassini-zn0 tie-break may apply.

    `unhealthy-but-working` is a single live Kind.TEST supervisor -- what every
    `cassini test` looks like when nobody is holding a baseline."""
    w = built_worlds["unhealthy-but-working"]

    latest = main.latest_of(runs, w.wid)

    assert latest is not None
    assert latest.kind is lbl.Kind.TEST
    assert latest.is_running


@requires_daemon
def test_follow_attaches_to_the_full_run_and_not_the_slice_beside_it(built_worlds, local_state, monkeypatch) -> None:
    """`cassini follow` must answer to the same run `cassini status` reports.

    Left to itself, `lifecycle.follow_supervisor(wid)` takes `ids[0]` of a
    wid-filtered docker query, and with a slice and a full run sharing one wid
    that is an arbitrary choice between two live supervisors -- so `follow`
    could stream the slice while `status` described the run. Two definitions of
    "this worktree's run" is the disease, not the wid itself.

    The CHOICE runs for real: latest_run -> state.list_runs -> a live poll of
    the scenario daemon, then latest_of. Only the streaming call itself is
    observed rather than performed, because both supervisors `sleep 600` and
    `docker logs -f` on one would never return.
    """
    w = built_worlds["slice-beside-a-full-run"]

    followed: dict[str, object] = {}

    def record(observer, wid, *, container=None):
        followed["wid"] = wid
        followed["container"] = container
        return 0

    monkeypatch.setattr(main.follow_mod, "follow_supervisor", record)

    with pytest.raises(typer.Exit):
        main.follow(id_=w.wid, container=None)

    assert followed["container"], (
        "follow fell through to find_supervisor(wid)[0], which picks arbitrarily "
        "between the full run's supervisor and the slice's (cassini-zn0)"
    )
    chosen = str(followed["container"])
    assert chosen == w.ids["supervisor-run"], (
        f"follow attached to {chosen}, not the full run's supervisor "
        f"{w.ids['supervisor-run']} (the slice's is {w.ids['supervisor-slice']})"
    )
    # Not vacuous: the two supervisors really are distinct containers, so the
    # assertion above could have gone the other way.
    assert w.ids["supervisor-run"] != w.ids["supervisor-slice"]
    # And it is the wid, unchanged, that reaches follow_supervisor -- the
    # fallback path stays available for the wrapper's 127.
    assert followed["wid"] == w.wid


@requires_daemon
def test_a_slice_starting_beside_an_in_flight_full_run_says_so(built_worlds, local_state, capsys) -> None:
    """The reported incident's worst property was SILENCE: the collision
    produced no output at the moment it happened and surfaced half an hour
    later as an unreadable status.

    A warning, not a refusal -- the box admits five concurrent runs and a
    subagent slicing beside a baseline is ordinary work. It must also name what
    still overlaps, because `cassini kill <wid>` is worktree-wide (cassini-gm1).
    """
    w = built_worlds["slice-beside-a-full-run"]

    main.warn_if_a_full_run_is_in_flight(capabilities.observer(), w.wid)
    said = capsys.readouterr().err

    assert "full `cassini run` is in flight" in said, said
    assert w.wid in said
    assert "kill" in said, f"the warning must name the overlap that remains:\n{said}"


@requires_daemon
def test_no_warning_when_the_worktrees_full_run_has_already_finished(built_worlds, local_state, capsys) -> None:
    """A warning that fires when nothing is wrong is one nobody reads when it
    finally means something. `slice-beside-a-finished-run` holds a Kind.RUN
    supervisor that has exited -- there is nothing in flight to disturb."""
    w = built_worlds["slice-beside-a-finished-run"]

    main.warn_if_a_full_run_is_in_flight(capabilities.observer(), w.wid)

    assert capsys.readouterr().err == ""
