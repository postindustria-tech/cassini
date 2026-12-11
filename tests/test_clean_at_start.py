"""Cleanup that runs at the START of a run, not at the end of the last one.

`trap cleanup EXIT` cannot fire on SIGKILL or a host panic — by construction,
not by oversight. So every leak lives on the crash path: the happy path tidies
up, the crash path leaves everything behind forever, and a cron reaper gets
bolted on afterwards to catch what the trap structurally could not.

Clean-at-start inverts that. A new run's first act is to remove what the
PREVIOUS run of this worktree left behind, and it acts on labels — facts that
survive in Docker's own store across a reboot. It runs regardless of how the
previous run died, including a host kernel panic, because it does not depend on
the previous run having run any code at all.

The thing it must never do is remove what the CURRENT run just created, or a
warm sidecar that is deliberately reused.
"""

from __future__ import annotations

from cassini import labels, reaper
from cassini.reaper import previous_runs as _previous_runs


def stale_from_previous_runs(candidates, *, wid, run_id):
    """cassini-fu1: this moved to reaper.previous_runs (a pure decision, in the
    module that owns decisions) and gained a liveness narrowing. These tests
    describe the UNOCCUPIED case, where the two are equivalent by construction;
    the sibling-sparing cases it gained are in test_ownership_is_one_answer.py."""
    return _previous_runs(candidates, wid=wid, run_id=run_id)


def labelled(name, *, role, wid="sa-aaa", run_id=None):
    if role in labels.WORKTREE_SCOPED:
        b = labels.build(role=role, wid=wid, worktree="salesagent-1210")
    else:
        b = labels.build(
            role=role,
            wid=wid,
            worktree="salesagent-1210",
            branch="main",
            run_id=run_id or "old-run",
            kind=labels.Kind.TEST,
        )
    # A real reaper.Candidate, not a stub: it carries exactly these two fields,
    # so the decision under test runs against the type production hands it.
    return reaper.Candidate(name=name, labels=b)


class TestItRemovesWhatThePreviousRunLeft:
    def test_a_slice_from_an_earlier_run_is_stale(self):
        old = labelled("sa-aaa-tests-run-1", role=labels.Role.SLICE, run_id="run-OLD")
        assert [c.name for c in stale_from_previous_runs([old], wid="sa-aaa", run_id="run-NEW")] == [
            "sa-aaa-tests-run-1"
        ]

    def test_it_does_not_depend_on_the_previous_run_having_cleaned_up(self):
        """The crash path. A run killed by SIGKILL or a host panic ran no
        cleanup code at all — its containers are simply still there, labelled,
        and that label is what makes them findable now."""
        wreckage = [
            labelled("sa-aaa-tests-run-1", role=labels.Role.SLICE, run_id="run-PANICKED"),
            labelled("sa-aaa-tests-run-2", role=labels.Role.SLICE, run_id="run-PANICKED"),
        ]
        assert len(stale_from_previous_runs(wreckage, wid="sa-aaa", run_id="run-NEW")) == 2


class TestItNeverRemovesTheCurrentRun:
    def test_the_current_runs_own_containers_survive(self):
        """The obvious catastrophe: a run whose first act is to kill itself."""
        mine = labelled("sa-aaa-tests-run-9", role=labels.Role.SLICE, run_id="run-NEW")
        assert stale_from_previous_runs([mine], wid="sa-aaa", run_id="run-NEW") == []

    def test_another_worktrees_run_is_untouched(self):
        """Concurrency: two worktrees run at once, and neither may clean the
        other's containers. The 2-slot cap means this is the normal case, not
        an edge case."""
        theirs = labelled("sa-bbb-tests-run-1", role=labels.Role.SLICE, wid="sa-bbb", run_id="run-OTHER")
        assert stale_from_previous_runs([theirs], wid="sa-aaa", run_id="run-NEW") == []


class TestWarmSidecarsAreExempt:
    def test_a_sidecar_is_not_stale_merely_because_the_run_changed(self):
        """Warm sidecars are the point of the sidecar: reused across runs so a
        test slice does not pay postgres startup every time. They carry no
        run-id precisely because they outlive runs, so 'belongs to an older
        run' is not a question that can be asked of them."""
        pg = labelled("sa-aaa-pg", role=labels.Role.SIDECAR)
        net = labelled("sa-aaa-net", role=labels.Role.NET)
        assert stale_from_previous_runs([pg, net], wid="sa-aaa", run_id="run-NEW") == []


class TestItIgnoresWhatIsNotOurs:
    def test_a_foreign_container_is_never_stale(self):
        foreign = reaper.Candidate(name="tools-postgres-1", labels={"com.docker.compose.project": "argilla"})
        assert stale_from_previous_runs([foreign], wid="sa-aaa", run_id="run-NEW") == []

    def test_an_unlabelled_container_is_never_stale(self):
        """Pre-migration leftovers. Genuinely ours, but unprovable from Docker —
        and guessing by name is what the label schema replaced."""
        legacy = reaper.Candidate(name="sa-aaa-tests-run-legacy", labels={})
        assert stale_from_previous_runs([legacy], wid="sa-aaa", run_id="run-NEW") == []


class TestAConcurrentSiblingRunIsSpared:
    """cassini-fu1's second half, and the reason this function sat unwired.

    As written it condemned EVERY cassini-owned container of this wid carrying a
    different run-id, with no liveness check at all. `cassini wid` is a pure
    function of the worktree path, so a slice launched by a subagent while a
    full run is in flight carries the SAME wid (cassini-zn0) -- wiring the old
    version would have made that slice delete the in-flight baseline run's
    containers the moment it started.
    """

    def test_a_live_siblings_containers_are_not_stale(self):
        sibling = labelled("sa-aaa-tests-run-1", role=labels.Role.SLICE, run_id="run-LIVE")
        doomed = reaper.previous_runs(
            [sibling],
            wid="sa-aaa",
            run_id="run-NEW",
            occupied_wids={"sa-aaa"},
            live_run_ids={"run-LIVE"},
        )
        assert doomed == [], "clean-at-start destroyed a concurrently live sibling run of the same worktree"

    def test_a_dead_previous_run_is_still_removed_while_a_sibling_lives(self):
        """The narrowing must not become 'never clean anything': a genuinely
        finished earlier run is still swept even while a sibling is live."""
        dead = labelled("sa-aaa-tests-run-0", role=labels.Role.SLICE, run_id="run-DEAD")
        live = labelled("sa-aaa-tests-run-1", role=labels.Role.SLICE, run_id="run-LIVE")
        doomed = reaper.previous_runs(
            [dead, live],
            wid="sa-aaa",
            run_id="run-NEW",
            occupied_wids={"sa-aaa"},
            live_run_ids={"run-LIVE"},
        )
        assert [c.name for c in doomed] == ["sa-aaa-tests-run-0"]

    def test_it_refuses_to_guess_when_the_worktree_is_busy_but_unattributable(self):
        """Something of this worktree is up and no run-id could be resolved for
        it. Refusing is the only safe answer -- the guess that can be wrong is
        the one that destroys a running baseline."""
        other = labelled("sa-aaa-tests-run-1", role=labels.Role.SLICE, run_id="run-OLD")
        doomed = reaper.previous_runs(
            [other], wid="sa-aaa", run_id="run-NEW", occupied_wids={"sa-aaa"}, live_run_ids=set()
        )
        assert doomed == []

    def test_an_idle_worktree_is_cleaned_normally(self):
        """And the common case is unaffected: nothing running, so the previous
        run's wreckage goes."""
        old = labelled("sa-aaa-tests-run-1", role=labels.Role.SLICE, run_id="run-OLD")
        doomed = reaper.previous_runs([old], wid="sa-aaa", run_id="run-NEW")
        assert [c.name for c in doomed] == ["sa-aaa-tests-run-1"]
