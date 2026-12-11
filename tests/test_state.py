"""One definition of "is it running", and it asks Docker.

There are four today, hand-synchronised:

  cassini/top.py:128        run_is_live()   pgrep .sa-run.sh + log mtime < 1800
  salesagent-remote-run:231 _run_is_live()  the same rule, re-written in bash
  cassini/main.py:444       reconcile probe .sa-run.exit / pgrep / ABSENT
  salesagent-remote-run     the ATTACH heuristic

top.py's own comment admits it "mirrors" the bash one. Four copies of a rule
that cannot import each other is why the rule drifted, and the drift is the
epic's founding bug: a run orphaned by a host kernel panic left `.sa-run.sh`
and `sa-run.meta` on disk forever, and the moment any unrelated container
touched the same compose project name, that stale metadata was resurrected and
displayed as "testing" with whatever elapsed time was sitting in the old file —
78 minutes on a 53-minute-old boot.

A container either exists and is running, or it does not. That fact needs no
synchronising.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from cassini import labels, model, runtime
from cassini.model import Phase
from cassini.state import is_live, list_runs
from tests import capabilities, capture


class FakeContainer:
    def __init__(self, name, lbls, running=True, started="2026-08-13T11:00:00.123456789Z", finished=""):
        self.name = name
        self.labels = lbls
        # `finished` is Docker's own State.FinishedAt, empty by default -- which
        # is exactly what the real poll reports for a container that never
        # exited, and what every test predating cassini-98i4 supplies. A run
        # whose supervisor's finish time is unknown attributes containers the
        # way it always did (see state._group's lifetime check), so leaving it
        # empty is not a shortcut: it is the "cannot decide" input.
        self.attrs = {
            "State": {"Running": running, "StartedAt": started, "ExitCode": 0, "FinishedAt": finished},
            "Config": {"Labels": lbls},
        }


def poll_stub(containers):
    """state.py now fetches daemon time and ALL containers in ONE command on
    the box (see _poll). Tests feed that one reply."""

    import json as _json

    def fake(cmd, **kw):
        # Seven columns, matching state.POLL_CMD's own row: the health column
        # (5) is empty here, and FinishedAt (6) carries whatever the container
        # was built with -- the field state._group reads to decide whether a
        # pooled container could have belonged to an exited run at all.
        body = "\n".join(
            f"cid{i:09d}\t{str(c.attrs['State']['Running']).lower()}\t{c.attrs['State']['StartedAt']}\t"
            f"{c.attrs['State']['ExitCode']}\t{_json.dumps(c.labels)}\t\t"
            f"{c.attrs['State'].get('FinishedAt', '')}"
            for i, c in enumerate(containers)
        )
        return type("R", (), {"returncode": 0, "stdout": f"2026-08-13T11:05:00Z\n---\n{body}"})()

    return fake


@pytest.fixture(autouse=True)
def _no_real_docker(monkeypatch):
    """No test in this module may reach a real daemon.

    state.py now shells out for the compose queries, and several tests here
    predate that — so they silently called the REAL docker and picked up
    whatever was running on the box. One of them started failing because a live
    worktree appeared in its result. A test that depends on the state of a
    remote machine is not a test.

    Stubbed to empty by default; tests that need containers install their own.
    """
    monkeypatch.setattr(runtime, "_run_remote", poll_stub([]))


class FakeClient:
    """Kept as the shape tests build their containers with.

    state.py no longer TAKES a client for listing — it issues one command on the
    box and parses the reply (see _poll), because docker-py inspected every
    container over the ssh tunnel: 4.57s against 0.46s for the same work, and a
    connection per request that exhausted the descriptor table.

    `install()` points the poll at this client's containers, so tests keep
    describing state the same way while exercising the real path.
    """

    def install(self, monkeypatch):
        monkeypatch.setattr(runtime, "_run_remote", poll_stub(self._containers))
        return self

    def __init__(self, containers, system_time="2026-08-13T11:05:00Z"):
        self._containers = containers
        self._system_time = system_time
        self.filters_seen = []

    def info(self):
        return {"SystemTime": self._system_time}

    class _Collection:
        def __init__(self, outer):
            self._outer = outer

        def list(self, *, all=False, filters=None, **kw):
            self._outer.filters_seen.append(filters)
            terms = (filters or {}).get("label", [])
            # `all` is the docker-py kwarg name, so it shadows the builtin here.
            return [c for c in self._outer._containers if every_term_matches(terms, c.labels)]

    @property
    def containers(self):
        return FakeClient._Collection(self)


def every_term_matches(terms, lbls):
    for t in terms:
        k, _, v = t.partition("=")
        if lbls.get(k) != v:
            return False
    return True


def _polled(containers, monkeypatch):
    """The poll over these containers. `list_runs()` takes no client
    (cassini-ry7g.3); `install()` is what aims the poll at them."""
    FakeClient(containers).install(monkeypatch)
    return list_runs(capabilities.observer())


def slice_labels(wid="sa-aaa", expires_in=timedelta(hours=1)):
    b = labels.build(
        role=labels.Role.SLICE,
        wid=wid,
        worktree="salesagent-1210",
        branch="main",
        run_id="r1",
        kind=labels.Kind.TEST,
    )
    b[labels.EXPIRES] = (datetime.now(timezone.utc) + expires_in).isoformat()
    b["com.docker.compose.service"] = "tests"
    return b


def sidecar_labels(wid="sa-aaa"):
    """What lifecycle.ensure_sidecar ACTUALLY creates.

    Note there is no `com.docker.compose.service`: our sidecar is a bare
    `docker run`, not a compose service. That absence is load-bearing — it is
    why a warm sidecar alone reads as IDLE rather than PROVISIONING, and so why
    `is_live` does not report a run in flight for a workspace that merely has a
    warm database. A compose-created postgres inside a full run DOES carry the
    service label and correctly counts as the stack coming up.
    """
    return labels.build(role=labels.Role.SIDECAR, wid=wid, worktree="salesagent-1210")


def one(runs, wid="sa-aaa"):
    """The single run of one worktree.

    The map is keyed by RUN since cassini-a5z — a worktree can hold several, and
    keying by worktree is what made a restart indistinguishable from the run it
    replaced. These tests still describe one run each, so they ask for it by wid
    and assert there is exactly one.
    """
    found = [r for r in runs.values() if r.wid == wid]
    assert len(found) == 1, f"expected one run for {wid}, got {[r.run_id for r in found]}"
    return found[0]


class TestLivenessComesFromDocker:
    def test_a_running_labelled_container_is_a_live_run(self, monkeypatch):
        FakeClient([FakeContainer("sa-aaa-tests-run-1", slice_labels())]).install(monkeypatch)
        runs = list_runs(capabilities.observer()).runs
        assert one(runs).phase.value == "testing"

    def test_a_dead_run_leaves_nothing_behind_to_resurrect(self, monkeypatch):
        """The founding bug: `.sa-run.sh` and `sa-run.meta` outlive a panicked
        run forever, and any later container touching the same project name
        resurrected them as 'testing'.

        A container that is gone is simply absent from the daemon's answer.
        There is no artefact for a later run to trip over.
        """
        FakeClient([]).install(monkeypatch)
        assert list_runs(capabilities.observer()).runs == {}

    def test_a_stopped_container_is_not_live(self, monkeypatch):
        FakeClient([FakeContainer("sa-aaa-tests-run-1", slice_labels(), running=False)]).install(monkeypatch)
        runs = list_runs(capabilities.observer()).runs
        assert one(runs).phase.value == "idle"
        assert one(runs).elapsed is None


class TestItOnlyEverSeesWhatCassiniOwns:
    def test_a_foreign_container_is_not_reported_as_a_run(self, monkeypatch):
        foreign = FakeContainer("tools-postgres-1", {"com.docker.compose.project": "argilla"})
        FakeClient([foreign]).install(monkeypatch)
        assert list_runs(capabilities.observer()).runs == {}


class TestOneWorktreeIsOneRun:
    def test_a_sidecar_and_its_slice_are_one_run_not_two(self, monkeypatch):
        """They share a wid. Reporting them separately would show a phantom
        second run for every worktree with a warm database."""
        FakeClient(
            [
                FakeContainer("sa-aaa-pg", sidecar_labels()),
                FakeContainer("sa-aaa-tests-run-1", slice_labels()),
            ]
        ).install(monkeypatch)
        runs = list_runs(capabilities.observer()).runs
        assert len(runs) == 1
        assert one(runs).phase.value == "testing"

    def test_separate_worktrees_are_separate_runs(self, monkeypatch):
        FakeClient(
            [
                FakeContainer("sa-aaa-tests-run-1", slice_labels(wid="sa-aaa")),
                FakeContainer("sa-bbb-tests-run-1", slice_labels(wid="sa-bbb")),
            ]
        ).install(monkeypatch)
        assert {r.wid for r in list_runs(capabilities.observer()).runs.values()} == {"sa-aaa", "sa-bbb"}

    def test_a_warm_sidecar_alone_is_an_idle_workspace(self, monkeypatch):
        """Not a run. It has no clock, and reporting it as one is how a
        3-hour-old database became a 3-hour-old 'run'.

        This also decides what `is_live` answers for the box wrapper's ATTACH
        check: a workspace with a warm database but nothing running must not
        report a run in flight, or the wrapper would refuse to launch.
        """
        FakeClient([FakeContainer("sa-aaa-pg", sidecar_labels())]).install(monkeypatch)
        runs = list_runs(capabilities.observer()).runs
        assert one(runs).phase.value == "idle"
        assert one(runs).elapsed is None


class TestTheClockIsTheDaemons:
    def test_elapsed_uses_the_daemon_system_time(self, monkeypatch):
        """Not this machine's clock. Both operands must come from the box or
        the difference carries the skew between them."""
        FakeClient(
            [FakeContainer("sa-aaa-tests-run-1", slice_labels(), started="2026-08-13T11:00:00Z")],
            system_time="2026-08-13T11:05:00Z",
        ).install(monkeypatch)
        runs = list_runs(capabilities.observer()).runs
        assert one(runs).elapsed == timedelta(minutes=5)


class TestTheAppsContainersCountTowardThePhase:
    """phase said "building" for twenty minutes of testing.

    Measured against a live run with pytest genuinely executing and the app's
    stack healthy, `cassini top --once` reported phase=building. list_runs().runs
    scopes by cassini.owner, and the WORK is done by the app's compose stack,
    which carries compose's labels and none of ours — the same blindness fixed
    for cleanup in cassini-03k.17, surfacing in the display.

    Both classifiers were correct and starved of input: _PROVISIONING_PREFIXES
    already lists adcp-server, proxy and postgres by name and never saw them.
    """

    def _supervisor(self, wid="sa-aaa"):
        return FakeContainer(
            f"{wid}-supervisor-1", {"cassini.owner": "cassini", "cassini.role": "supervisor", "cassini.wid": wid}
        )

    def _app(self, service, wid="sa-aaa"):
        return FakeContainer(
            f"adcp-test-30-{service}-1",
            {
                "com.docker.compose.service": service,
                "com.docker.compose.project": "adcp-test-30",
                "com.docker.compose.project.working_dir": f"/srv/sa-runs/{wid}",
            },
        )

    def test_a_running_test_service_makes_the_phase_testing(self, monkeypatch):
        cs = [self._supervisor(), self._app("tests")]
        monkeypatch.setattr(runtime, "_run_remote", poll_stub(cs))
        assert _polled(cs, monkeypatch).runs["sa-aaa"].phase is Phase.TESTING

    def test_the_apps_stack_makes_the_phase_provisioning(self, monkeypatch):
        cs = [self._supervisor(), self._app("adcp-server"), self._app("postgres")]
        monkeypatch.setattr(runtime, "_run_remote", poll_stub(cs))
        assert _polled(cs, monkeypatch).runs["sa-aaa"].phase is Phase.PROVISIONING

    def test_a_supervisor_with_no_stack_is_still_building(self, monkeypatch):
        """The queue/build window keeps its meaning."""
        cs = [self._supervisor()]
        monkeypatch.setattr(runtime, "_run_remote", poll_stub(cs))
        assert _polled(cs, monkeypatch).runs["sa-aaa"].phase is Phase.BUILDING

    def test_another_worktrees_stack_is_not_attributed_to_this_run(self, monkeypatch):
        """Same blast radius as the cleanup: the working_dir IS the wid's run
        directory, so it cannot pull in a neighbour's containers."""
        cs = [self._supervisor("sa-aaa"), self._app("tests", wid="sa-bbb")]
        monkeypatch.setattr(runtime, "_run_remote", poll_stub(cs))
        runs = _polled(cs, monkeypatch).runs
        assert one(runs).phase is Phase.BUILDING, "adopted another worktree's work container"


class TestAnOrphanedWorkContainerIsNeverGraftedOntoAnUnrelatedRun:
    """cassini-loj, reproduced from a live poll: a row read `elapsed_s: 1591`
    beside `age_s: 512` — architecturally impossible, since age is the
    supervisor's own clock and elapsed cannot outrun the run that owns it.

    The work container (compose's `tests` service; carries none of cassini's
    labels) is really ~1h05m old, and its own run's supervisor has aged out of
    `docker ps -a` entirely — nothing in this poll claims it. Two OTHER run
    ids are live for the same worktree. The old fallback grafted the orphan
    onto whichever of those was most recently started, wearing a stranger's
    age as its own. It must now get a row of its own instead.
    """

    def _supervisor(self, wid, run_id, started):
        return FakeContainer(
            f"{wid}-supervisor-{run_id}",
            labels.build(role=labels.Role.SUPERVISOR, wid=wid, worktree="salesagent-1210", run_id=run_id),
            running=False,
            started=started,
        )

    def _orphan_work(self, wid, started):
        return FakeContainer(
            f"{wid}-tests-1",
            {
                "com.docker.compose.service": "tests",
                "com.docker.compose.project.working_dir": f"/srv/sa-runs/{wid}",
            },
            started=started,
        )

    def test_the_orphan_gets_its_own_row_not_a_borrowed_clock(self, monkeypatch):
        wid = "sa-aaa"
        orphan = self._orphan_work(wid, started="2026-08-13T10:00:00Z")  # ~1h05m before system time
        sup_a = self._supervisor(wid, "run-a", started="2026-08-13T10:50:00Z")
        sup_b = self._supervisor(wid, "run-b", started="2026-08-13T10:52:00Z")  # the "most recent" one
        cs = [orphan, sup_a, sup_b]
        monkeypatch.setattr(runtime, "_run_remote", poll_stub(cs))
        runs = _polled(cs, monkeypatch).runs

        for key, run in runs.items():
            if run.elapsed is not None and run.age is not None:
                assert run.elapsed <= run.age, f"{key}: elapsed {run.elapsed} exceeded age {run.age}"

        orphan_rows = [r for k, r in runs.items() if k.startswith(f"{wid}:orphan-")]
        assert len(orphan_rows) == 1, f"expected exactly one orphan row, got keys: {sorted(runs)}"
        assert orphan_rows[0].elapsed == timedelta(hours=1, minutes=5)
        assert len(orphan_rows[0].containers) == 1, "the orphan's row must hold only itself"

        run_b = runs[f"{wid}:run-b"]
        assert len(run_b.containers) == 1, "orphan container still grafted onto an unrelated run"


class TestLivenessSeesRunsCassiniDidNotStart:
    """The reason this switch was deferred twice.

    ATTACH asks "is a run for this worktree already in flight?". A label query
    could only see runs cassini started, so it answered "not live" for a
    genuinely in-flight OLD-path run — and a wrapper trusting that would launch
    a second run on top of a live one.

    list_runs().runs seeds its wid list from cassini-owned containers only, so a
    worktree whose containers are all compose's is never even queried. is_live()
    takes an explicit wid, so it does not need discovery — it can ask the
    run-directory question directly.
    """

    def _compose(self, wid, service="tests"):
        return FakeContainer(
            f"{wid}-{service}-run-1",
            {
                "com.docker.compose.service": service,
                "com.docker.compose.project": wid,
                "com.docker.compose.project.working_dir": f"/srv/sa-runs/{wid}",
            },
        )

    def test_an_old_path_run_reads_as_live(self, monkeypatch):
        """No cassini labels anywhere — exactly what the old payload produces."""
        cs = [self._compose("sa-old")]
        monkeypatch.setattr(runtime, "_run_remote", poll_stub(cs))
        FakeClient(cs).install(monkeypatch)
        assert is_live(capabilities.observer(), "sa-old"), "a live old-path run read as not live"

    def test_a_finished_old_path_run_does_not(self, monkeypatch):
        FakeClient(
            [
                FakeContainer(
                    "sa-old-tests-run-1",
                    {
                        "com.docker.compose.service": "tests",
                        "com.docker.compose.project.working_dir": "/srv/sa-runs/sa-old",
                    },
                    running=False,
                )
            ]
        ).install(monkeypatch)
        assert not is_live(capabilities.observer(), "sa-old")

    def test_a_worktree_with_nothing_is_not_live(self, monkeypatch):
        FakeClient([]).install(monkeypatch)
        assert not is_live(capabilities.observer(), "sa-none")

    def test_another_worktrees_run_does_not_make_this_one_live(self, monkeypatch):
        FakeClient([self._compose("sa-other")]).install(monkeypatch)
        assert not is_live(capabilities.observer(), "sa-mine"), "attributed a neighbour's run to this worktree"


class TestIsLiveDoesNotEnumerateEveryWorktree:
    """is_live answers a question about ONE wid; it must not cost 1+N queries.

    It called list_runs().runs, which enumerates every worktree and issues a compose
    query per wid. Measured against the real box: 5.4s for three worktrees, on a
    box that has had seventeen. The wrapper calls `cassini is-live` on every
    launch, so that sat on the critical path of starting a run.
    """


class TestLivenessDoesNotFetchDeadContainers:
    """Liveness counts only RUNNING containers, so fetching exited ones is pure
    waste — docker-py inspects each, and a long-lived worktree accumulates
    dozens of finished slices. Measured with all=True: 15.2s for one wid."""


class TestOldPathRunsAreVisibleInTheDisplay:
    """A run with no cassini-labelled containers was invisible in `cassini top`.

    Reported from real use: an integration suite was executing and did not
    appear. list_runs seeded its worktree list only from containers cassini
    owns, and an old-path run owns none — its containers are all compose's.

    Now the single poll returns every container on the box, and the run
    directory decides attribution. The bound is enforced rather than avoided:
    anything outside /srv/sa-runs is dropped before it reaches a caller.
    """

    def _compose(self, wid, service="tests", workdir=None):
        return FakeContainer(
            f"{wid}-{service}-1",
            {
                "com.docker.compose.service": service,
                "com.docker.compose.project.working_dir": workdir or f"/srv/sa-runs/{wid}",
            },
        )

    def test_a_run_with_no_cassini_containers_is_discovered(self, monkeypatch):
        FakeClient([self._compose("sa-oldpath")]).install(monkeypatch)
        runs = list_runs(capabilities.observer()).runs
        assert "sa-oldpath" in runs, "an old-path run stayed invisible"
        assert runs["sa-oldpath"].phase is Phase.TESTING

    def test_another_tenants_workload_is_dropped(self, monkeypatch):
        """agent-stark and friends live outside /srv/sa-runs. The poll sees the
        whole box; never RETURNING them is the enforced invariant."""
        FakeClient([self._compose("agent-stark", workdir="/home/someone/agent-stark")]).install(monkeypatch)
        assert list_runs(capabilities.observer()).runs == {}, "leaked a non-cassini workload into the display"

    def test_the_run_root_is_what_bounds_it(self, monkeypatch):
        FakeClient([self._compose("sa-a"), self._compose("evil", workdir="/srv/sa-runs-other/evil")]).install(
            monkeypatch
        )
        assert set(list_runs(capabilities.observer()).runs) == {"sa-a"}


class TestTheBoxIsPolledOnce:
    """One call site. The epic collapsed four DEFINITIONS of liveness into one;
    it did not, until now, collapse the QUERIES.

    list_runs used docker-py — containers.list() then a full inspect per
    container over the ssh tunnel — plus one compose query per discovered wid,
    and is_live issued two more of its own. Measured against a raw `ssh docker
    ps` doing the same work: 4.57s vs 0.46s. docker-py's ssh adapter also opens
    a connection per request, which exhausted the descriptor table and killed
    the monitor outright with OSError(24, 'Too many open files') in real use.

    The old sa-top piped a probe to the box and let it aggregate there, in one
    round trip. That shape was right and was lost, not improved on.
    """

    def test_a_snapshot_is_one_command(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            runtime,
            "_run_remote",
            lambda cmd, **kw: calls.append(cmd) or type("R", (), {"returncode": 0, "stdout": "t\n---\n"})(),
        )
        list_runs(capabilities.observer())
        assert len(calls) == 1, f"{len(calls)} round trips for one snapshot"

    def test_liveness_is_a_property_of_that_snapshot(self, monkeypatch):
        """is_live issued its own queries — a second call site for a question
        the snapshot already answers."""
        calls = []
        monkeypatch.setattr(
            runtime,
            "_run_remote",
            lambda cmd, **kw: calls.append(cmd) or type("R", (), {"returncode": 0, "stdout": "t\n---\n"})(),
        )
        is_live(capabilities.observer(), "sa-aaa")
        assert len(calls) == 1, f"{len(calls)} round trips to answer one question"

    def test_it_asks_the_box_to_aggregate(self, monkeypatch):
        """The work happens THERE. Pulling every container across the wire to
        inspect it here is what cost ten times the latency."""
        seen = {}
        monkeypatch.setattr(
            runtime,
            "_run_remote",
            lambda cmd, **kw: seen.update(cmd=cmd) or type("R", (), {"returncode": 0, "stdout": "t\n---\n"})(),
        )
        list_runs(capabilities.observer())
        assert "docker ps" in seen["cmd"] and "--format" in seen["cmd"]


class TestAnUnreachableBoxIsNotAGenuinelyEmptyOne:
    """cassini-k5f: _poll()'s own run_remote() call is check=False, so a
    transport-level failure (unreachable host, ssh can't even connect)
    comes back as a plain empty string, not an exception. Before this,
    list_runs().runs silently returned {} either way -- indistinguishable from
    "genuinely zero runs on this box right now". Same disease family as
    cassini-qay.33 (identity.docker_socket()) and cassini-7at (top.py's
    host probe), confirmed here for the run-listing path too.
    """

    def test_an_empty_poll_reply_raises_rather_than_returning_an_empty_map(self, monkeypatch):
        monkeypatch.setattr(
            runtime, "_run_remote", lambda cmd, **kw: type("R", (), {"returncode": 255, "stdout": ""})()
        )
        with pytest.raises(RuntimeError, match="unreachable|could not"):
            list_runs(capabilities.observer())

    def test_a_genuinely_idle_box_still_returns_an_empty_map(self, monkeypatch):
        """The other half: a real poll of a box with zero containers must
        not be mistaken for the failure case."""
        FakeClient([]).install(monkeypatch)
        assert list_runs(capabilities.observer()).runs == {}


class TestThePollNoticesWhenItLosesContainers:
    """A `--format` field that errors for SOME containers does not fail the poll.

    `{{if .State.Health}}` errors on a container with no healthcheck — the
    template runs over a map and the key is absent — so `docker inspect` printed
    17 of 33 containers to stderr and carried on. Every row that survived looked
    perfectly correct, the supervisors were all gone, and nothing anywhere said
    a word. It was found by asking a different question of the same data.

    So the box now reports how many containers it HAD, and the parse compares.
    A monitor cannot validate its own completeness from the rows it received —
    it needs the count from the source.
    """

    def test_a_short_reply_is_reported(self, capsys):
        from cassini import state

        # Two containers claimed, one delivered — the exact shape of the bug.
        payload = "count=2\n2026-08-13T11:05:00Z\n---\ncid1\ttrue\t2026-08-13T11:00:00Z\t0\t{}\n---STATS---\n"
        state.runs_from(payload)
        assert "1 of 2" in capsys.readouterr().err

    def test_a_complete_reply_says_nothing(self, capsys):
        from cassini import state

        payload = "count=1\n2026-08-13T11:05:00Z\n---\ncid1\ttrue\t2026-08-13T11:00:00Z\t0\t{}\n---STATS---\n"
        state.runs_from(payload)
        assert capsys.readouterr().err == ""

    def test_the_command_asks_for_the_count(self):
        assert "count=" in capture.poll_script(), "the box no longer reports how many containers it had"

    def test_the_count_is_stripped_when_the_reply_arrives_with_leading_space(self):
        """poll_with splits this section off a larger reply, so it carries the
        newline the split left behind. Unrecognised meant unremoved, and the
        count line ended up glued to the daemon's SystemTime — an error at
        RENDER time, two layers from the cause."""
        from cassini import state

        runs = state.runs_from(
            "\ncount=1\n2026-08-13T11:05:00Z\n---\ncid1\ttrue\t2026-08-13T11:00:00Z\t0\t"
            '{"cassini.owner":"cassini","cassini.wid":"sa-a","cassini.role":"supervisor","cassini.run-id":"r"}\n'
            "---STATS---\n"
        ).runs
        assert next(iter(runs.values())).observed_at.value.year == 2026


class TestAnUnparseableExitCodeStaysUnknown:
    """cassini-muhx. `docker inspect --format`'s ExitCode column comes back
    empty on a template error (the same class of partial reply cassini-63e
    already documented for other `--format` fields) -- and the OLD parse
    recorded that as the literal 0, the exact value Docker itself uses for a
    genuinely clean exit. A non-observation became indistinguishable from a
    pass.

    `code.strip().lstrip("-").isdigit()` is False for the empty string, so
    the empty-field row below IS the reproduction, not a contrived one: it is
    exactly what a template-error/partial reply leaves in this column.
    """

    def test_an_empty_exit_code_field_is_recorded_as_unknown_not_zero(self):
        from cassini import state

        # cid1 is not running and its ExitCode column (4th field) is empty --
        # the parse failure this bug is about, not a crafted invalid value.
        payload = "count=1\n2026-08-13T11:05:00Z\n---\ncid1\tfalse\t2026-08-13T11:00:00Z\t\t{}\n---STATS---\n"
        reading = state._parse(payload)
        assert len(reading.observations) == 1
        obs = reading.observations[0]
        assert obs.exit_code is None, (
            f"an unparseable ExitCode column was recorded as {obs.exit_code!r} -- a non-observation "
            "must not read as a successful exit"
        )

    def test_a_genuinely_clean_exit_still_reads_zero(self):
        """Guards the guard above: a fix that always returned None regardless
        of the field would pass the previous test too."""
        from cassini import state

        payload = "count=1\n2026-08-13T11:05:00Z\n---\ncid1\tfalse\t2026-08-13T11:00:00Z\t0\t{}\n---STATS---\n"
        reading = state._parse(payload)
        assert reading.observations[0].exit_code == 0


class TestTheLogTailIsWideEnoughToFindASuite:
    """RunState.suite (model.py) scans this SAME tail backwards for a
    `tests/<suite>/` path line — a 6-line tail landed live inside a single
    pytest file's 13-line block of pure dots (bdd's own
    test_uc026_package_media_buy.py) with no path line anywhere in it,
    which model.py's `suite` property then reported as None, rendered by
    top.py as the literal word "testing" standing in for a suite name.
    Widened, not made unbounded: a colossal single file could still starve
    it, this is a real improvement to the common case, not a proof.
    """

    def test_the_tail_is_wide_enough_for_a_busy_single_file(self):
        assert "--tail 40" in capture.poll_script(), (
            "the per-container log tail shrank back toward the width that let a single "
            "busy pytest file starve suite detection — see cassini-e4q's investigation"
        )


class TestAFullRunAndASliceOfOneWorktreeDoNotOrphanEachOther:
    """cassini-12bx, the mechanism behind cassini-co7c's measured mis-orphaning.

    A full run and an ad-hoc slice of the SAME worktree are meant to coexist —
    that is what `Kind.RUN` and `Kind.TEST` and two mirror roots are FOR. But
    `_group`'s arbitration keyed `pool` and `mine` on `wid` alone, so those two
    legitimately-concurrent supervisors landed in one bucket sharing one key.
    `len(live) == 1` is then false by construction whenever both are up, and
    both work containers fell through to the orphan branch — a healthy full
    run's `tests` container reading as unattributed because a slice happened to
    be running beside it.

    Nothing here is ambiguous: each work container's own `compose_workdir` sits
    under exactly one root, and the root IS the kind (model.kind_from_workdir).
    The owner was derivable the whole time; the key threw the deciding fact away
    before the arbitration ran.
    """

    WID = "sa-aaa"

    def _supervisor(self, run_id, kind, *, root=None, running=True, started="2026-08-13T11:00:00Z"):
        """A supervisor as lifecycle.start_run actually creates one.

        `workdir` is stamped because real supervisors carry `cassini.workdir` --
        it is where the run's own directory is recorded, and it is the ONLY
        signal that says which mirror root this run lives under (a supervisor is
        a bare `docker run`, so it has no compose `working_dir` at all).

        `root` defaults to matching the kind, which is the only combination
        cassini can actually produce; the two are separable ONLY so the
        disagreement test below can build the pathological case on purpose.
        """
        root = root or (model.RUN_ROOT if kind is labels.Kind.RUN else model.SLICE_ROOT)
        return FakeContainer(
            f"{self.WID}-supervisor-{run_id}",
            labels.build(
                role=labels.Role.SUPERVISOR,
                wid=self.WID,
                worktree="salesagent-1210",
                run_id=run_id,
                kind=kind,
                workdir=f"{root}/{self.WID}",
            ),
            running=running,
            started=started,
        )

    def _work(self, root, started="2026-08-13T11:01:00Z"):
        """Compose's `tests` service: it carries NONE of cassini's labels, so
        the run directory is the only thing that says whose work it is."""
        return FakeContainer(
            f"{self.WID}-tests-run-1",
            {
                "com.docker.compose.service": "tests",
                "com.docker.compose.project.working_dir": f"{root}/{self.WID}",
            },
            started=started,
        )

    def _runs(self, monkeypatch, containers):
        monkeypatch.setattr(runtime, "_run_remote", poll_stub(containers))
        return _polled(containers, monkeypatch).runs

    def _workdirs_at(self, runs, key):
        """The poll payload carries no container NAME column, so a container is
        identified here the same way `_group` itself identifies it: by the run
        directory compose recorded on it."""
        return {c.compose_workdir for c in runs[key].containers if c.compose_workdir}

    def test_each_live_supervisor_keeps_its_own_work_container(self, monkeypatch):
        """The exact cassini-co7c shape: both kinds live, one wid, two work
        containers, and every one of them has an unambiguous owner."""
        cs = [
            self._supervisor("run-full", labels.Kind.RUN),
            self._supervisor("run-slice", labels.Kind.TEST),
            self._work(model.RUN_ROOT),
            self._work(model.SLICE_ROOT),
        ]
        runs = self._runs(monkeypatch, cs)

        orphans = sorted(k for k in runs if ":orphan-" in k)
        assert not orphans, (
            f"a full run and a slice of one worktree are two LIVE runs sharing a wid — the design's own "
            f"intent — and the arbitration declared their work containers unowned: {orphans}. "
            f"Each container's working_dir names exactly one root, and the root is the kind."
        )

        full_dir = f"{model.RUN_ROOT}/{self.WID}"
        slice_dir = f"{model.SLICE_ROOT}/{self.WID}"
        on_full = self._workdirs_at(runs, f"{self.WID}:run-full")
        on_slice = self._workdirs_at(runs, f"{self.WID}:run-slice")

        assert on_full == {full_dir}, f"the full run holds {sorted(on_full)}, expected only its own run directory"
        assert on_slice == {slice_dir}, f"the slice holds {sorted(on_slice)}, expected only its own slice directory"

    def test_the_full_runs_phase_is_not_hidden_by_a_slice_beside_it(self, monkeypatch):
        """Why the mis-attribution mattered rather than merely looked untidy.

        An orphan row is skipped by `main.latest_of`, so the full run kept
        reading BUILDING for its entire life while its tests container was
        plainly running — the same downstream consequence cassini-1fv had.
        """
        cs = [
            self._supervisor("run-full", labels.Kind.RUN),
            self._supervisor("run-slice", labels.Kind.TEST),
            self._work(model.RUN_ROOT),
        ]
        runs = self._runs(monkeypatch, cs)

        assert runs[f"{self.WID}:run-full"].phase is Phase.TESTING, (
            f"the full run reports {runs[f'{self.WID}:run-full'].phase} while its own tests container runs; "
            f"a concurrent slice is not a reason to lose sight of it"
        )

    def test_two_live_runs_of_the_SAME_kind_stay_ambiguous(self, monkeypatch):
        """The control that must not move (cassini-loj / AMBIGUOUS_OWNER).

        Splitting the bucket by kind resolves the case where the kinds DIFFER,
        because there the owner was never in doubt. Two live full runs of one
        worktree with unlabelled work is a genuine ambiguity, and resolving it
        by guessing is the fabrication that orphan rows exist to refuse.
        """
        cs = [
            self._supervisor("run-a", labels.Kind.RUN),
            self._supervisor("run-b", labels.Kind.RUN, started="2026-08-13T11:02:00Z"),
            self._work(model.RUN_ROOT),
        ]
        runs = self._runs(monkeypatch, cs)

        orphans = [k for k in runs if ":orphan-" in k]
        assert len(orphans) == 1, (
            f"two live runs of the same kind cannot both own one unlabelled work container; the "
            f"ambiguity was resolved by guessing. keys: {sorted(runs)}"
        )

    def test_a_worktrees_sidecar_is_still_counted_against_exactly_one_run(self, monkeypatch):
        """Furniture is WORKTREE-scoped and carries no kind at all (lifecycle
        builds it with no `kind=`), so it must not be stranded in a kind bucket
        of its own — that would show a phantom idle worktree beside two live
        runs, and counting it against both would double its CPU in the one
        column whose point is which run is eating the box.
        """
        sidecar = FakeContainer(
            f"{self.WID}-pg",
            labels.build(role=labels.Role.SIDECAR, wid=self.WID, worktree="salesagent-1210"),
        )
        cs = [
            self._supervisor("run-full", labels.Kind.RUN),
            self._supervisor("run-slice", labels.Kind.TEST),
            sidecar,
        ]
        runs = self._runs(monkeypatch, cs)

        assert self.WID not in runs, "the worktree's sidecar became a phantom idle-worktree row beside two live runs"
        holders = [k for k, r in runs.items() if any(c.cassini.role is labels.Role.SIDECAR for c in r.containers)]
        assert len(holders) == 1, f"the sidecar is counted against {len(holders)} runs, not exactly one: {holders}"

    def test_a_run_whose_kind_label_contradicts_its_own_root_keeps_its_work(self, monkeypatch):
        """The fragility the first version of this fix walked straight into.

        A compose container carries none of our labels, so it can only ever be
        placed by its DIRECTORY. If the run it is compared against is placed by
        its `cassini.kind` LABEL instead, the comparison spans two independent
        signals -- and a run whose signals disagree loses its own work container
        to an orphan row. That is the two-sources-of-truth failure this module
        keeps rediscovering, rebuilt inside the fix for it.

        Cassini cannot currently produce a run like this (lifecycle derives the
        project name from the same workdir it stamps), which is exactly why it
        must be pinned HERE rather than left to be discovered: nothing else in
        the fast suite would notice the day it starts mattering. It is not
        hypothetical either -- the capture harness builds this shape by default
        in a dozen worlds, because `Res.label_kind` defaults to TEST while
        `Res.root` defaults to the RUN root, and the label-based version of this
        grouping failed four of them.

        Both sides are derived from a path now, so the label can say whatever it
        likes and the work still lands on its own run.
        """
        cs = [
            self._supervisor("run-mislabelled", labels.Kind.TEST, root=model.RUN_ROOT),
            self._work(model.RUN_ROOT),
        ]
        runs = self._runs(monkeypatch, cs)

        assert self.WID not in runs, (
            f"the run's work was split into a phantom idle-worktree row because the run's KIND LABEL "
            f"was compared against a container's DIRECTORY. keys: {sorted(runs)}"
        )
        orphans = [k for k in runs if ":orphan-" in k]
        assert not orphans, f"the only live run's own work container was orphaned: {orphans}"
        assert runs[f"{self.WID}:run-mislabelled"].phase is Phase.TESTING


class TestACorpseNeverWearsAContainerItCouldNotHaveOwned:
    """cassini-98i4 AC3, and the mechanism behind the reported symptom.

    Two runs read `phase: failed` with a nine-service `provisioning:` string
    in which every service, postgres included, had exited 255 -- which is what
    a torn-down stack looks like, not what a stack that failed to come up
    looks like. Those containers were not the corpse's own: compose containers
    carry none of cassini's labels, so `_group` pools them by workdir and, with
    no live supervisor to own them, grafts them onto the worktree's most
    recently started run key. A container that STARTED AFTER a supervisor
    FINISHED cannot be that run's, and nothing checked it.

    The check is one comparison, and its failure mode is chosen deliberately:
    an unparseable or absent timestamp attributes exactly as before, because
    dropping a genuine orphan is a worse error than displaying a doubtful one
    (cassini-loj's own row is the thing that must not regress).
    """

    def _supervisor(self, wid, run_id, *, started, finished, running=False):
        return FakeContainer(
            f"{wid}-supervisor-{run_id}",
            labels.build(
                role=labels.Role.SUPERVISOR,
                wid=wid,
                worktree="salesagent-1210",
                run_id=run_id,
                workdir=f"/srv/sa-runs/{wid}",
                kind=labels.Kind.RUN,
            ),
            running=running,
            started=started,
            finished=finished,
        )

    def _stack(self, wid, service, *, started, running=False):
        return FakeContainer(
            f"{wid}-{service}-1",
            {
                "com.docker.compose.service": service,
                "com.docker.compose.project.working_dir": f"/srv/sa-runs/{wid}",
            },
            running=running,
            started=started,
            finished="2026-08-13T11:00:00Z",
        )

    def _runs(self, monkeypatch, containers):
        monkeypatch.setattr(runtime, "_run_remote", poll_stub(containers))
        return _polled(containers, monkeypatch).runs

    def test_a_stack_that_started_after_the_supervisor_died_is_not_this_runs(self, monkeypatch):
        """The reported shape: the corpse and the run that displaced it are
        BOTH in the poll, and the stack belongs to the one whose life it
        overlapped."""
        wid = "sa-98i4"
        corpse = self._supervisor(wid, "run-OLD", started="2026-08-13T09:00:00Z", finished="2026-08-13T09:30:00Z")
        displacer = self._supervisor(wid, "run-NEW", started="2026-08-13T09:40:00Z", finished="2026-08-13T10:30:00Z")
        later_stack = self._stack(wid, "postgres", started="2026-08-13T10:00:00Z")

        runs = self._runs(monkeypatch, [corpse, displacer, later_stack])

        old = runs[f"{wid}:run-OLD"]
        assert [c.compose_service for c in old.containers if c.compose_service] == [], (
            "an exited supervisor is wearing a stack that started after it finished -- its "
            "`provisioning:` string describes another run's containers (cassini-98i4 AC3)"
        )
        assert [c.compose_service for c in runs[f"{wid}:run-NEW"].containers if c.compose_service] == ["postgres"], (
            "the stack did not land on the run whose lifetime it actually overlapped"
        )

    def test_a_stack_no_visible_run_could_own_is_left_where_the_arbitration_puts_it(self, monkeypatch):
        """The fallback, pinned as a decision rather than left implicit.

        With no candidate whose lifetime overlaps, the true owner's supervisor
        has been reaped out of the poll and NOTHING here knows whose these
        containers are. The arbitration runs exactly as it did before -- moving
        them somewhere new on the strength of that ignorance replaces one guess
        with another, and it would take cassini-loj's orphan row with it. The
        durable displacement answer does not depend on this poll: it lives in
        `cassini status`, backed by the preserved manifest.
        """
        wid = "sa-reaped"
        corpse = self._supervisor(wid, "run-OLD", started="2026-08-13T09:00:00Z", finished="2026-08-13T09:30:00Z")
        later_stack = self._stack(wid, "postgres", started="2026-08-13T10:00:00Z")

        runs = self._runs(monkeypatch, [corpse, later_stack])

        assert [c.compose_service for c in runs[f"{wid}:run-OLD"].containers if c.compose_service] == ["postgres"]

    def test_a_stack_whose_life_overlapped_the_supervisors_still_belongs_to_it(self, monkeypatch):
        """The other half, and the reason this is a lifetime check rather than
        a blanket refusal: the reboot incident's own exited(255) stack really
        WAS its run's -- it started while the supervisor was alive and died
        with it. That string was truthful and must stay attached."""
        wid = "sa-3jj6"
        corpse = self._supervisor(wid, "run-DEAD", started="2026-08-13T09:00:00Z", finished="2026-08-13T09:30:00Z")
        own_stack = self._stack(wid, "postgres", started="2026-08-13T09:10:00Z")

        runs = self._runs(monkeypatch, [corpse, own_stack])

        assert [c.compose_service for c in runs[f"{wid}:run-DEAD"].containers if c.compose_service] == ["postgres"]

    def test_a_live_supervisor_still_owns_a_container_started_after_it(self, monkeypatch):
        """A running supervisor has not finished, so there is no finish time to
        compare against and nothing to refuse -- the ordinary case, unchanged."""
        wid = "sa-live"
        sup = self._supervisor(
            wid, "run-LIVE", started="2026-08-13T09:00:00Z", finished="0001-01-01T00:00:00Z", running=True
        )
        stack = self._stack(wid, "postgres", started="2026-08-13T10:00:00Z", running=True)

        runs = self._runs(monkeypatch, [sup, stack])

        assert [c.compose_service for c in runs[f"{wid}:run-LIVE"].containers if c.compose_service] == ["postgres"]

    def test_an_unknown_finish_time_attributes_exactly_as_before(self, monkeypatch):
        """The degrade direction, pinned: a supervisor whose FinishedAt this
        poll could not read must not start shedding containers. Silently
        dropping a genuine orphan is the worse error (cassini-loj)."""
        wid = "sa-unknown"
        corpse = self._supervisor(wid, "run-OLD", started="2026-08-13T09:00:00Z", finished="")
        stack = self._stack(wid, "postgres", started="2026-08-13T10:00:00Z")

        runs = self._runs(monkeypatch, [corpse, stack])

        assert [c.compose_service for c in runs[f"{wid}:run-OLD"].containers if c.compose_service] == ["postgres"]


class TestARunNamesTheOneThatTookItsPlace:
    """cassini-98i4 AC1 at the poll surface. Displacement is provable from a
    single poll while the displacer is still visible: same worktree, same
    kind, this supervisor exited, and another run's supervisor for the same
    worktree started AFTER this one finished.

    Computed during GROUPING because it needs sibling-run visibility, which a
    RunState -- one poll of one run -- structurally does not have. It is
    window-limited by design: once the displacer's own container is reaped,
    this poll cannot say it, and the durable answer lives in `cassini status`
    (backed by the preserved manifest), not here.
    """

    def _supervisor(self, wid, run_id, *, started, finished, running=False, kind=labels.Kind.RUN):
        root = "/srv/sa-runs" if kind is labels.Kind.RUN else "/srv/sa-tests"
        return FakeContainer(
            f"{wid}-supervisor-{run_id}",
            labels.build(
                role=labels.Role.SUPERVISOR,
                wid=wid,
                worktree="salesagent-1210",
                run_id=run_id,
                workdir=f"{root}/{wid}",
                kind=kind,
            ),
            running=running,
            started=started,
            finished=finished,
        )

    def _runs(self, monkeypatch, containers):
        monkeypatch.setattr(runtime, "_run_remote", poll_stub(containers))
        return _polled(containers, monkeypatch).runs

    def test_the_displacer_is_named_on_the_run_it_displaced(self, monkeypatch):
        wid = "sa-98i4"
        first = self._supervisor(wid, "run-OLD", started="2026-08-13T09:00:00Z", finished="2026-08-13T09:30:00Z")
        second = self._supervisor(
            wid, "run-NEW", started="2026-08-13T09:40:00Z", finished="0001-01-01T00:00:00Z", running=True
        )

        runs = self._runs(monkeypatch, [first, second])

        assert runs[f"{wid}:run-OLD"].superseded_by == "run-NEW"
        assert runs[f"{wid}:run-NEW"].superseded_by is None, "the displacer wrongly reads as displaced itself"

    def test_a_corpse_with_no_successor_claims_nothing(self, monkeypatch):
        wid = "sa-alone"
        only = self._supervisor(wid, "run-ONE", started="2026-08-13T09:00:00Z", finished="2026-08-13T09:30:00Z")

        runs = self._runs(monkeypatch, [only])

        assert runs[f"{wid}:run-ONE"].superseded_by is None

    def test_a_run_that_started_before_this_one_finished_did_not_displace_it(self, monkeypatch):
        """Two runs overlapping in time are two runs, not a displacement --
        the second cannot have reused a directory the first was still using."""
        wid = "sa-overlap"
        first = self._supervisor(wid, "run-OLD", started="2026-08-13T09:00:00Z", finished="2026-08-13T09:30:00Z")
        second = self._supervisor(wid, "run-CONC", started="2026-08-13T09:20:00Z", finished="2026-08-13T09:50:00Z")

        runs = self._runs(monkeypatch, [first, second])

        assert runs[f"{wid}:run-OLD"].superseded_by is None

    def test_a_slice_does_not_displace_a_full_run(self, monkeypatch):
        """The two kinds live under DIFFERENT box roots (cassini-zn0), so a
        slice cannot take a full run's directory -- claiming otherwise would
        re-report the exact false conflict that ticket closed."""
        wid = "sa-kinds"
        full = self._supervisor(wid, "run-FULL", started="2026-08-13T09:00:00Z", finished="2026-08-13T09:30:00Z")
        slice_ = self._supervisor(
            wid, "run-SLICE", started="2026-08-13T09:40:00Z", finished="2026-08-13T09:50:00Z", kind=labels.Kind.TEST
        )

        runs = self._runs(monkeypatch, [full, slice_])

        assert runs[f"{wid}:run-FULL"].superseded_by is None

    def test_another_worktrees_run_is_not_a_displacer(self, monkeypatch):
        first = self._supervisor("sa-one", "run-OLD", started="2026-08-13T09:00:00Z", finished="2026-08-13T09:30:00Z")
        other = self._supervisor("sa-two", "run-NEW", started="2026-08-13T09:40:00Z", finished="2026-08-13T09:50:00Z")

        runs = self._runs(monkeypatch, [first, other])

        assert runs["sa-one:run-OLD"].superseded_by is None
