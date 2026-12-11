"""cassini-hi9b: `cassini reap`'s TTL rule and a launch's own leftover-removal
disagree about the SAME exited supervisor, and only one of them ever ran
automatically -- as a side effect of the NEXT launch, silently.

`reaper.plan()` cannot see a corpse that has not yet outlived CORPSE_TTL, and
`reaper.previous_runs()` (the launch path's own rule) has no age dimension at
all -- it fires the instant a launch of the SAME worktree happens, no matter
how many seconds old the leftover is. These tests are about the third
function this bead adds: a preview of what `previous_runs()` would do RIGHT
NOW if asked, without waiting for an actual launch.
"""

from __future__ import annotations

from cassini import labels, reaper


def labelled(name, *, role, wid="sa-aaa", run_id=None, running=False):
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
    return reaper.Candidate(name=name, labels=b, running=running)


class TestAFreshCorpseIsFoundEvenThoughPlanSparesIt:
    def test_an_exited_supervisor_with_no_live_sibling_is_reported(self):
        """The exact repro shape: a supervisor exited minutes ago, nothing else
        of its worktree is running, and reap's own TTL rule (CORPSE_TTL, an
        hour) has nothing to say about it yet."""
        dead = labelled("sa-aaa-supervisor-9e84bb85", role=labels.Role.SUPERVISOR, run_id="run-DEAD", running=False)
        found = reaper.launch_time_leftovers([dead])
        assert [c.name for c in found] == ["sa-aaa-supervisor-9e84bb85"]

    def test_a_stale_slice_of_an_idle_worktree_is_also_reported(self):
        """previous_runs() itself is not supervisor-only -- start_run() hands it
        the WHOLE candidate list. A preview scoped to supervisors alone would
        just move the same silent gap down one level."""
        dead = labelled("sa-aaa-tests-run-1", role=labels.Role.SLICE, run_id="run-DEAD", running=False)
        found = reaper.launch_time_leftovers([dead])
        assert [c.name for c in found] == ["sa-aaa-tests-run-1"]


class TestALiveSiblingIsRespectedExactlyAsPreviousRunsWould:
    def test_a_dead_supervisor_beside_a_live_one_of_the_same_wid_is_still_reported(self):
        live = labelled("sa-aaa-supervisor-live1234", role=labels.Role.SUPERVISOR, run_id="run-LIVE", running=True)
        dead = labelled("sa-aaa-supervisor-dead5678", role=labels.Role.SUPERVISOR, run_id="run-DEAD", running=False)
        found = reaper.launch_time_leftovers([live, dead])
        assert [c.name for c in found] == ["sa-aaa-supervisor-dead5678"]

    def test_the_live_supervisor_itself_is_never_reported(self):
        live = labelled("sa-aaa-supervisor-live1234", role=labels.Role.SUPERVISOR, run_id="run-LIVE", running=True)
        assert reaper.launch_time_leftovers([live]) == []


class TestAnUnattributableOccupiedWorktreeIsRefused:
    """cassini-fmm's shape: a compose stack is up with no supervisor to name
    it. previous_runs() itself refuses to guess there -- reporting "the next
    launch would remove this" when a real launch would not is its own kind of
    dishonest output, so this must refuse too."""

    def test_a_stack_running_with_no_live_supervisor_spares_the_corpse(self):
        dead = labelled("sa-aaa-supervisor-dead5678", role=labels.Role.SUPERVISOR, run_id="run-DEAD", running=False)
        found = reaper.launch_time_leftovers([dead], occupied_wids={"sa-aaa"})
        assert found == [], "reported a leftover the real launch path would have refused to touch"


class TestItNeverTouchesWhatItDoesNotOwn:
    def test_a_foreign_container_is_never_reported(self):
        foreign = reaper.Candidate(name="tools-postgres-1", labels={"com.docker.compose.project": "argilla"})
        assert reaper.launch_time_leftovers([foreign]) == []

    def test_an_unlabelled_container_is_never_reported(self):
        legacy = reaper.Candidate(name="sa-aaa-tests-run-legacy", labels={})
        assert reaper.launch_time_leftovers([legacy]) == []


class TestItReportsNeverRemoves:
    def test_the_return_value_is_data_not_an_action(self):
        """No docker call is reachable from this function at all -- it is
        `Candidate` in, `Candidate` out, same discipline as `plan()` and
        `previous_runs()` before it."""
        dead = labelled("sa-aaa-supervisor-9e84bb85", role=labels.Role.SUPERVISOR, run_id="run-DEAD", running=False)
        found = reaper.launch_time_leftovers([dead])
        assert all(isinstance(c, reaper.Candidate) for c in found)
