"""cassini-ry7g.2: the code that removes decides from what it was handed.

`lifecycle.py` used to hold an observer beside its mutator, so the kill read the
daemon in the middle of its own removals: the attribution lookup, the networks
and volumes of each project, and two liveness polls. A handle that reaches the
daemon for a write reaches it for a read too, and the reads are what decayed
(docs/architecture/daemon-boundary.md, design step 4).

Now the kill's reads are made by its caller (`kill.py`, through `state.py`) and
handed to lifecycle's removals as values, and "is this worktree still
live" has one answer, `model.PollStatus.is_live()`, instead of a list of live
siblings OR-ed with a poll by hand.

Two kinds of test, per docs/architecture/test-strategy.md: logic tests that
pass values, and replays of the recorded `kill` scenario (tests/engine_scenarios.py).
"""

from __future__ import annotations

import pytest

from cassini import kill, lifecycle, model, state
from cassini import labels as lbl
from tests import capabilities
from tests import engine_replay as er
from tests import engine_scenarios as sc

_NOW = model.DaemonTime(info={"SystemTime": "2026-11-23T09:05:00.000000000Z"})


def _container(cid: str, *, role: lbl.Role, wid: str, running: bool, kind: lbl.Kind = lbl.Kind.RUN, run_id="r1"):
    labels_ = lbl.build(
        role=role,
        wid=wid,
        worktree=wid,
        branch=None if role in lbl.WORKTREE_SCOPED else "main",
        run_id=None if role in lbl.WORKTREE_SCOPED else run_id,
        kind=None if role in lbl.WORKTREE_SCOPED else kind,
    )
    return model.Observation(
        attrs={
            "Id": cid,
            "State": {"Running": running, "StartedAt": "2026-11-23T09:00:00.000000000Z"},
            "Config": {"Labels": labels_},
        }
    )


def _poll(*groups: tuple[model.Observation, ...]) -> model.PollStatus:
    runs = {}
    for i, containers in enumerate(groups):
        runs[f"run{i}"] = model.RunState.observe(containers=containers, observed_at=_NOW)
    return model.PollStatus(
        reachable=model.Reading.YES,
        poll_complete=model.Reading.YES,
        container_census=sum(len(g) for g in groups),
        observed_at=_NOW,
        runs=runs,
    )


class TestLivenessIsOnePredicateOverOnePoll:
    """The question `cassini run`'s guard, `cassini status` and a kill's
    verdict all ask, answered from one snapshot with no daemon in sight."""

    def test_a_running_supervisor_makes_its_worktree_live(self):
        poll = _poll((_container("sup1", role=lbl.Role.SUPERVISOR, wid="sa-a", running=True),))
        assert poll.is_live("sa-a") is True

    def test_a_running_slice_makes_its_worktree_live(self):
        poll = _poll((_container("sl1", role=lbl.Role.SLICE, wid="sa-a", running=True, kind=lbl.Kind.TEST),))
        assert poll.is_live("sa-a") is True

    def test_another_worktrees_run_does_not(self):
        poll = _poll((_container("sup1", role=lbl.Role.SUPERVISOR, wid="sa-b", running=True),))
        assert poll.is_live("sa-a") is False

    def test_an_exited_supervisor_is_not_a_live_run(self):
        poll = _poll((_container("sup1", role=lbl.Role.SUPERVISOR, wid="sa-a", running=False),))
        assert poll.is_live("sa-a") is False

    def test_a_warm_sidecar_is_furniture_not_a_run(self):
        """RunState.is_running: a sidecar runs for hours with nothing using it."""
        poll = _poll((_container("pg", role=lbl.Role.SIDECAR, wid="sa-a", running=True),))
        assert poll.is_live("sa-a") is False

    def test_kind_narrows_to_full_runs(self):
        """cassini-0rz: a `cassini test` slice is not a full run in flight."""
        poll = _poll((_container("sl1", role=lbl.Role.SLICE, wid="sa-a", running=True, kind=lbl.Kind.TEST),))
        assert poll.is_live("sa-a", kind=lbl.Kind.RUN) is False
        assert poll.is_live("sa-a", kind=lbl.Kind.TEST) is True

    def test_state_is_live_asks_the_same_predicate_of_one_poll(self, monkeypatch):
        """The polled form is the predicate over `list_runs()`, not a second rule."""
        poll = _poll((_container("sl1", role=lbl.Role.SLICE, wid="sa-a", running=True, kind=lbl.Kind.TEST),))
        monkeypatch.setattr(state, "list_runs", lambda *a: poll)
        observer = capabilities.observer()
        assert state.is_live(observer, "sa-a") is True
        assert state.is_live(observer, "sa-a", kind=lbl.Kind.RUN) is False


def _config(tmp_path):
    config = tmp_path / "docker-config"
    config.mkdir(exist_ok=True)
    return str(config)


def _asked(served) -> list[str]:
    """What reached the daemon, without the CLI's own version handshake."""
    return [f"{x.method} {x.path}" for x in served if not x.path.endswith("/_ping")]


class TestTheRemovalIsHandedItsObservations:
    @pytest.mark.parametrize("case", ["sole", "exited", "no-workdir-label", "slice-root"])
    def test_the_removal_asks_the_daemon_nothing_but_to_remove(self, monkeypatch, tmp_path, case):
        """Reads first, by the caller; then the removal, which only removes.

        The networks and volumes the kill earns are read afterwards, by the
        caller again, so this replay leaves them unasked; the end-to-end kill
        in tests/test_lifecycle.py replays the whole recording strictly.
        """
        with er.replayed(monkeypatch, "kill", case, config_dir=_config(tmp_path), allow_unused=True) as replay:
            found, refs = state.attributed(capabilities.observer(), sc.KILL_WID)
            read = len(replay.served)
            removal = lifecycle.remove_for_kill(capabilities.mutator(), found, refs, wid=sc.KILL_WID, force=False)
            removals = _asked(replay.served[read:])
        assert removal.supervisors or removal.removed, f"the {case} kill removed nothing: {removal}"
        assert removals, "the removal sent nothing to the daemon"
        assert all(line.startswith("DELETE ") for line in removals), (
            f"the removal read the daemon itself instead of deciding from what it was handed: {removals}"
        )
        assert removal.earned_projects, f"the {case} kill earned no project to clear: {removal}"


class TestAKillsLivenessComesFromThePoll:
    """`still_live` used to be `bool(found.conflicts) or state.is_live(...)`:
    two liveness checks combined by hand (docs/architecture/runtime-state.md).
    It is now the poll's answer alone, asked after the removal."""

    def test_a_live_sibling_reads_live_because_the_poll_says_so(self, monkeypatch, tmp_path):
        ids = er.Scenario.load("kill").cases["stale-scope"].facts["ids"]
        sibling = _container(ids["sup-live"], role=lbl.Role.SUPERVISOR, wid=sc.KILL_WID, running=True, run_id="r-live")
        monkeypatch.setattr(state, "list_runs", lambda *a: _poll((sibling,)))
        with er.replayed(monkeypatch, "kill", "stale-scope", config_dir=_config(tmp_path)):
            killed = kill.kill_supervisor(
                capabilities.observer(), capabilities.mutator(), **sc.kill_kwargs("stale-scope")
            )
        assert killed.supervisors == ()
        assert [c.id for c in killed.conflicts] == [ids["sup-live"]]
        assert killed.still_live is True

    def test_a_sibling_that_stopped_before_the_poll_does_not(self, monkeypatch, tmp_path):
        """The newer fact wins: the attribution saw a live sibling, the poll
        taken after the removal sees nothing running. A list of siblings is
        not a second definition of liveness."""
        monkeypatch.setattr(state, "list_runs", lambda *a: _poll())
        with er.replayed(monkeypatch, "kill", "stale-scope", config_dir=_config(tmp_path)):
            killed = kill.kill_supervisor(
                capabilities.observer(), capabilities.mutator(), **sc.kill_kwargs("stale-scope")
            )
        assert killed.conflicts, "the world has a live sibling; the attribution must still report it"
        assert killed.still_live is False


class TestLifecycleHoldsNoReaderForTheKill:
    def test_the_removal_needs_no_observer_to_run(self):
        """Handed a mutator and values, nothing else: with an empty attribution
        the removal removes nothing and asks nothing, so it runs with no
        daemon and no observer at all."""
        removal = lifecycle.remove_for_kill(
            capabilities.mutator(), model.Attribution(wid="sa-none"), {}, wid="sa-none", force=False
        )
        assert (removal.supervisors, removal.removed, removal.spared, removal.earned_projects) == ((), (), (), ())
