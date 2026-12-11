"""RunState projects; it does not record.

The bug: a monitor showed `phase=testing` beside an `elapsed` copied from a
file belonging to a run that had already died. Two derived values, two sources,
free to disagree.

Two previous designs claimed to make that unrepresentable and did not. The
first left `phase`/`started_at` on the generated `__init__`. The second pushed
them behind a named constructor but left `started_at` a parameter of
`Observation`, and a reviewer broke it by hand — `Observation(running=True,
started_at=<a dead run's value>)` produced `phase testing / elapsed 3:13:49`.

So these tests attack the claim rather than confirm it: they try to build the
lie, and assert that there is no argument to build it with.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from cassini import labels, model
from cassini.model import DaemonTime, Observation, Phase, Reading, RunState, parse_docker_time
from tests import capabilities


def _poll_status(runs, *, when="2026-08-13T10:55:00.000000000Z"):
    """A PollStatus wrapping an already-built run map.

    `top.as_json` takes the poll's own verdict now, not a bare run map: a
    payload that cannot say whether the daemon answered is byte-identical
    between an unreachable box and an idle one, which is the defect
    cassini-n782 closes. These tests predate that and care about the RUNS, so
    they wrap rather than each inventing a different default.
    """
    return model.PollStatus(
        reachable=model.Reading.YES,
        poll_complete=model.Reading.YES,
        container_census=len(runs),
        observed_at=model.DaemonTime(info={"SystemTime": when}),
        runs=runs,
    )


def inspect_payload(
    *, service="tests", running=True, started="2026-08-13T10:00:00.123456789Z", exit_code=0, label_overrides=None
):
    """A container inspect payload shaped like the real thing."""
    lbl = {"com.docker.compose.service": service}
    if label_overrides is not None:
        lbl.update(label_overrides)
    return {
        "State": {"Running": running, "StartedAt": started, "ExitCode": exit_code},
        "Config": {"Labels": lbl},
    }


def daemon_at(iso: str) -> DaemonTime:
    return DaemonTime(info={"SystemTime": iso})


class TestTheLieCannotBeConstructed:
    """The claim, attacked from both levels that previously failed."""

    def test_runstate_takes_no_phase(self):
        with pytest.raises(TypeError):
            RunState(observed_at=daemon_at("2026-08-13T10:00:00Z"), containers=(), phase=Phase.TESTING)

    def test_runstate_takes_no_elapsed_or_started_at(self):
        for bad in ({"elapsed": timedelta(hours=3)}, {"started_at": datetime.now(timezone.utc)}):
            with pytest.raises(TypeError):
                RunState(observed_at=daemon_at("2026-08-13T10:00:00Z"), containers=(), **bad)

    def test_observation_takes_no_started_at(self):
        """The exact call that broke the previous design in review.

        It produced `phase testing / elapsed 3:13:49` from a value belonging to
        a run that had already died.
        """
        with pytest.raises(TypeError):
            Observation(running=True, started_at=datetime.now(timezone.utc), compose_service="tests")

    def test_daemontime_takes_no_datetime(self):
        """`DaemonTime(value=datetime.now())` was constructible and mypy-clean
        in the previous design, so `from_info` was never the only door."""
        with pytest.raises(TypeError):
            DaemonTime(value=datetime.now(timezone.utc))

    def test_a_fact_can_only_arrive_inside_a_daemon_payload(self):
        """The positive form of the same rule: the only way in is a mapping."""
        obs = Observation(attrs=inspect_payload())
        assert obs.started_at is not None
        assert obs.running is True


class TestPhaseAndElapsedCannotDisagree:
    def test_an_idle_workspace_has_no_clock(self):
        """A warm sidecar with nothing using it is IDLE, and IDLE has no
        elapsed — not zero, None. Zero would be a measurement."""
        sidecar = Observation(attrs=inspect_payload(service="postgres", running=True, started="2026-08-13T07:00:00Z"))
        # A sidecar alone is provisioning-shaped, so use one with no matching service.
        other = Observation(attrs=inspect_payload(service="unrelated", running=False))
        state = RunState.observe(containers=(other,), observed_at=daemon_at("2026-08-13T10:00:00Z"))
        assert state.phase is Phase.IDLE
        assert state.elapsed is None
        assert sidecar.running  # fixture sanity

    def test_elapsed_follows_the_work_container_not_the_oldest(self):
        """The stale-elapsed bug, named.

        A sidecar started three hours ago sits beside a slice started one minute
        ago. Reporting the sidecar's clock is exactly the wrong answer that
        started all of this.
        """
        sidecar = Observation(attrs=inspect_payload(service="postgres", started="2026-08-13T07:00:00Z"))
        slice_ = Observation(attrs=inspect_payload(service="tests", started="2026-08-13T09:59:00Z"))
        state = RunState.observe(containers=(sidecar, slice_), observed_at=daemon_at("2026-08-13T10:00:00Z"))

        assert state.phase is Phase.TESTING
        assert state.elapsed == timedelta(minutes=1), f"followed the wrong clock: {state.elapsed}"

    def test_a_booting_full_run_is_provisioning_not_idle(self):
        """server-gw0..gw7 are real services on the box. An exact-match service
        set drops them, and a booting run projects IDLE — 'nothing is
        happening' while a full run comes up."""
        for service in ("server", "server-gw3", "adcp-server", "proxy", "creative-agent"):
            obs = Observation(attrs=inspect_payload(service=service))
            state = RunState.observe(containers=(obs,), observed_at=daemon_at("2026-08-13T10:00:00Z"))
            assert state.phase is Phase.PROVISIONING, f"{service} projected {state.phase}"

    def test_work_beats_provisioning(self):
        boot = Observation(attrs=inspect_payload(service="server-gw1"))
        work = Observation(attrs=inspect_payload(service="tests"))
        state = RunState.observe(containers=(boot, work), observed_at=daemon_at("2026-08-13T10:00:00Z"))
        assert state.phase is Phase.TESTING

    def test_a_stopped_container_does_not_make_a_run_look_live(self):
        dead = Observation(attrs=inspect_payload(service="tests", running=False))
        state = RunState.observe(containers=(dead,), observed_at=daemon_at("2026-08-13T10:00:00Z"))
        assert state.phase is Phase.IDLE
        assert state.elapsed is None


class TestIdentityIsReadNotInferred:
    def test_kind_comes_off_the_label(self):
        """sa-top infers run-vs-test from a stale-prone meta file today."""
        built = labels.build(
            role=labels.Role.SLICE,
            wid="sa-dead",
            worktree="salesagent-1210",
            branch="main",
            run_id="r1",
            kind=labels.Kind.RUN,
        )
        obs = Observation(attrs=inspect_payload(label_overrides=built))
        state = RunState.observe(containers=(obs,), observed_at=daemon_at("2026-08-13T10:00:00Z"))

        assert state.kind is labels.Kind.RUN
        assert state.worktree == "salesagent-1210"
        assert state.wid == "sa-dead"
        assert state.branch == "main"

    def test_a_sidecar_contributes_no_branch(self):
        """It carries none by construction, so it cannot report the branch it
        was first created under."""
        sc = labels.build(role=labels.Role.SIDECAR, wid="sa-dead", worktree="salesagent-1210")
        obs = Observation(attrs=inspect_payload(service="postgres", label_overrides=sc))
        state = RunState.observe(containers=(obs,), observed_at=daemon_at("2026-08-13T10:00:00Z"))
        assert state.branch is None
        assert state.worktree == "salesagent-1210"


class TestDockerTimestamps:
    @pytest.mark.parametrize(
        "raw",
        [
            "2026-08-13T10:00:00.123456789Z",  # 9 digits, RFC3339Nano
            "2026-08-13T10:00:00.12345678Z",  # 8 — what the box actually emits
            "2026-08-13T10:00:00.7Z",  # 1 — Go strips trailing zeros
            "2026-08-13T10:00:00Z",  # none at all
            "2026-08-13T10:00:00.123456+02:00",  # explicit offset
        ],
    )
    def test_every_shape_docker_emits_parses(self, raw):
        """CPython 3.10's fromisoformat accepts exactly 3 or 6 fractional
        digits and rejects every shape above. requires-python is >=3.10, so
        normalisation must PAD as well as truncate."""
        got = parse_docker_time(raw)
        assert got is not None, f"failed to parse {raw!r}"
        assert got.tzinfo is not None

    def test_the_never_started_sentinel_is_not_a_time(self):
        assert parse_docker_time("0001-01-01T00:00:00Z") is None

    def test_exit_code_is_none_while_running(self):
        """Docker reports ExitCode 0 for a running container AND for one that
        never started — reading it without checking Running turns 'in progress'
        into 'succeeded'."""
        assert Observation(attrs=inspect_payload(running=True, exit_code=0)).exit_code is None
        assert Observation(attrs=inspect_payload(running=False, exit_code=0)).exit_code == 0
        assert Observation(attrs=inspect_payload(running=False, exit_code=137)).exit_code == 137


class TestElapsedCarriesNoClockSkew:
    def test_both_operands_come_from_the_daemon(self):
        """If 'now' came from this machine, the difference would carry the skew
        between the Mac and the box — and clamping a negative to zero would
        render that skew as a confident 0m00s."""
        work = Observation(attrs=inspect_payload(started="2026-08-13T09:30:00Z"))
        state = RunState.observe(containers=(work,), observed_at=daemon_at("2026-08-13T10:00:00Z"))
        assert state.elapsed == timedelta(minutes=30)

    def test_a_daemon_with_no_clock_raises_rather_than_guessing(self):
        with pytest.raises(ValueError, match="SystemTime"):
            _ = DaemonTime(info={}).value


class TestASupervisorIsARun:
    """model.py was written for the OLD run shape and never learned the new one.

    Observation.is_work recognised only slices and the compose work service, so
    a supervisor-path run had no principal, no started_at, and elapsed=None —
    and is_live(), defined as `elapsed is not None`, called a running suite
    dead. Measured against a genuinely executing run:

        sa-ad2adaae: phase=IDLE elapsed=None ; is_live = False

    labels.Role.SUPERVISOR is annotated "the first resource whose life EQUALS a
    run". That is the fact the model was missing.
    """

    def _obs(self, *, role, running=True, service=""):
        return Observation(
            {
                "State": {"Running": running, "StartedAt": "2026-08-13T12:00:00.000000000Z", "ExitCode": 0},
                "Config": {
                    "Labels": {
                        "cassini.owner": "cassini",
                        "cassini.role": role,
                        "cassini.wid": "sa-aaa",
                        **({"com.docker.compose.service": service} if service else {}),
                    }
                },
            }
        )

    def _state(self, *obs):
        return RunState(observed_at=daemon_at("2026-08-13T12:05:00.000000000Z"), containers=tuple(obs))

    def test_a_running_supervisor_means_the_run_is_running(self):
        assert self._state(self._obs(role="supervisor")).is_running

    def test_an_exited_supervisor_does_not(self):
        assert not self._state(self._obs(role="supervisor", running=False)).is_running

    def test_a_supervisor_with_no_work_yet_reports_building(self):
        """The window this enum documented as unobservable: the supervisor is up
        but may be queued for a slot or building an image. From outside those
        are indistinguishable without reading logs, and BUILDING is honest for
        both — the run exists and work has not begun."""
        assert self._state(self._obs(role="supervisor")).phase is Phase.BUILDING

    def test_work_still_wins_over_the_supervisor(self):
        """Once tests are running that is the phase, regardless of the
        supervisor that launched them."""
        st = self._state(self._obs(role="supervisor"), self._obs(role="slice"))
        assert st.phase is Phase.TESTING

    def test_provisioning_still_wins_over_the_supervisor(self):
        st = self._state(self._obs(role="supervisor"), self._obs(role="sidecar", service="postgres"))
        assert st.phase is Phase.PROVISIONING

    def test_the_supervisors_clock_is_NOT_the_runs_elapsed(self):
        """The stale-elapsed bug, kept closed. A supervisor's clock includes the
        queue wait and the image build; the run's clock starts when work does.
        Adopting the supervisor's start time here is exactly what made the old
        reaper sweep live runs mid-suite."""
        assert self._state(self._obs(role="supervisor")).elapsed is None

    def test_a_warm_sidecar_alone_is_not_a_run(self):
        """The SAME bug in the opposite direction, found by this test failing.

        A warm sidecar is a long-lived postgres container: it runs for hours
        with nothing using it. It is a provisioning container, so it becomes the
        principal when no work exists, so `elapsed` is non-None — and the old
        is_live(), defined as `elapsed is not None`, therefore called an IDLE
        WORKSPACE a live run.

        So liveness derived from the work clock was wrong in both directions at
        once: it missed real supervisor runs and invented runs out of warm
        databases. That is the argument for liveness being its own question
        rather than a corollary of elapsed, and it is why is_running counts only
        work and supervisor containers.
        """
        # A REAL cassini sidecar carries no compose_service: it is created by
        # `docker run` with role=sidecar, not by compose. Verified on the box —
        # sa-0a76f566-pg reports role=SIDECAR, svc='', is_provisioning=False.
        # An earlier version of this test gave it service="postgres", which made
        # is_provisioning fire and proved the point through a path production
        # never takes.
        st = self._state(self._obs(role="sidecar"))
        assert not st.is_running, "a warm database is not a run"
        assert st.phase is Phase.IDLE, "a workspace with only a warm sidecar is IDLE"
        assert st.elapsed is None, "no work, no clock"

    def test_the_apps_provisioning_containers_do_carry_a_service(self):
        """The prefix classifier is for COMPOSE containers, which is where those
        names (adcp-server, proxy, postgres) actually come from — attributed to
        the wid by working_dir since cassini-03k.5.15."""
        st = self._state(self._obs(role="", service="adcp-server"))
        assert st.phase is Phase.PROVISIONING


class TestAnAdHocSliceIsDistinguishedFromAFullRun:
    """`cassini test unit` and a full run must not look alike in the display.

    The old sa-top inferred this from the presence of a `start=` in
    sa-run.meta — and its own comment admitted the failure: a worktree carrying
    a stale meta from an old crash, with no live wrapper behind it, got
    misclassified as a real run.

    It reads the `cassini.kind` label now. A container either exists with that
    label or it does not; there is no stale-file case to guard.

    Untested until an agent noticed the display fix had been rewritten and asked
    whether it survived. It did — but nothing would have caught it being lost,
    which is the same gap that let a silently-dead env-forwarding path ship.
    """

    def _obs(self, kind, role="slice"):
        return Observation(
            {
                "State": {"Running": True, "StartedAt": "2026-08-13T12:00:00.000000000Z", "ExitCode": 0},
                "Config": {
                    "Labels": {
                        "cassini.owner": "cassini",
                        "cassini.role": role,
                        "cassini.wid": "sa-aaa",
                        "cassini.kind": kind,
                        "com.docker.compose.service": "tests",
                    }
                },
            }
        )

    def _state(self, *obs):
        return RunState(observed_at=daemon_at("2026-08-13T12:05:00.000000000Z"), containers=tuple(obs))

    def test_an_ad_hoc_slice_reports_kind_test(self):
        assert self._state(self._obs("test")).kind is labels.Kind.TEST

    def test_a_full_run_reports_kind_run(self):
        assert self._state(self._obs("run")).kind is labels.Kind.RUN

    def test_the_display_shows_which_it_is(self):
        """The user-visible half. The words changed with cassini-03k.30 — the
        enum's own `run`/`test` read as internal jargon for what is really "the
        whole suite" against "one slice of it" — but the DISTINCTION is what
        this test guards, and it is still made."""
        from cassini.top import _phase_cell as state_cell

        slice_cell = state_cell(self._state(self._obs("test"))).plain
        full_cell = state_cell(self._state(self._obs("run"))).plain
        assert "SLICE" in slice_cell, slice_cell
        assert "FULL" in full_cell, full_cell
        assert slice_cell != full_cell

    def test_an_unlabelled_container_does_not_claim_a_kind(self):
        """Better an honest `?` than a guess — guessing is what the meta-file
        heuristic did, and what it got wrong."""
        st = self._state(
            Observation(
                {
                    "State": {"Running": True, "StartedAt": "2026-08-13T12:00:00.000000000Z", "ExitCode": 0},
                    "Config": {"Labels": {"com.docker.compose.service": "tests"}},
                }
            )
        )
        assert st.kind is None


class TestTheSupervisorIsVisibleInTheDisplay:
    """A run whose supervisor died looks identical to a healthy one.

    labels.Role.SUPERVISOR is "the first resource whose life EQUALS a run", so
    its absence while work is running is not cosmetic: nobody holds the slot,
    nothing enforces the expiry, and no one will write the manifest or record
    the exit code. That is the leak the reaper exists for, and the display gave
    no hint of it.
    """

    def _c(self, role, running=True, service=""):
        return Observation(
            {
                "State": {"Running": running, "StartedAt": "2026-08-13T12:00:00.000000000Z", "ExitCode": 0},
                "Config": {
                    "Labels": {
                        "cassini.owner": "cassini",
                        "cassini.role": role,
                        "cassini.wid": "sa-aaa",
                        "cassini.kind": "run",
                        **({"com.docker.compose.service": service} if service else {}),
                    }
                },
            }
        )

    def _state(self, *obs):
        return RunState(observed_at=daemon_at("2026-08-13T12:05:00.000000000Z"), containers=tuple(obs))

    def test_a_healthy_run_reports_its_supervisor(self):
        st = self._state(self._c("supervisor"), self._c("slice"))
        assert st.supervisor is not None and st.supervisor.running
        assert not st.orphaned

    def test_work_with_a_dead_supervisor_is_orphaned(self):
        st = self._state(self._c("supervisor", running=False), self._c("slice"))
        assert st.orphaned, "work running with no live owner read as healthy"

    def test_work_with_no_supervisor_at_all_is_orphaned(self):
        assert self._state(self._c("slice")).orphaned

    def test_a_supervisor_with_no_work_yet_is_not_orphaned(self):
        """Queued or building. Nothing is running unowned."""
        assert not self._state(self._c("supervisor")).orphaned

    def test_the_display_says_so_loudly(self):
        from cassini.top import _phase_cell

        cell = _phase_cell(self._state(self._c("supervisor", running=False), self._c("slice")))
        assert "NO SUPERVISOR" in cell.plain
        assert "red" in str(cell.style)


class TestTheSupervisorColumn:
    """Requested after a display that showed a run's STATE but never whether
    anyone owned it.

    Four answers, and the last two are the point: a workspace with only a warm
    sidecar has nothing to own (—), while work running with no supervisor is
    UNOWNED (NONE) — a leak, not a resting state. An earlier version flagged
    only the anomaly, so a healthy run showed nothing at all and the question
    "is the supervisor working?" still had no answer on screen.
    """

    def _c(self, role, running=True, service=""):
        return Observation(
            {
                "State": {"Running": running, "StartedAt": "2026-08-13T12:00:00.000000000Z", "ExitCode": 0},
                "Config": {
                    "Labels": {
                        "cassini.owner": "cassini",
                        "cassini.role": role,
                        "cassini.wid": "sa-aaa",
                        "cassini.kind": "run",
                        **({"com.docker.compose.service": service} if service else {}),
                    }
                },
            }
        )

    def _cell(self, *obs):
        from cassini.top import _supervisor_cell

        return _supervisor_cell(
            RunState(observed_at=daemon_at("2026-08-13T12:05:00.000000000Z"), containers=tuple(obs))
        ).plain

    def test_a_live_supervisor_reads_up(self):
        assert self._cell(self._c("supervisor"), self._c("slice")) == "up"

    def test_unowned_work_reads_NONE(self):
        assert self._cell(self._c("slice")) == "ORPHAN"

    def test_a_finished_supervisor_reads_exited(self):
        assert self._cell(self._c("supervisor", running=False)) == "exited"

    def test_a_warm_sidecar_alone_has_nothing_to_own(self):
        """Not a leak — there is no work to be unowned."""
        assert self._cell(self._c("sidecar")) == "-"


class TestADeadRunIsNotIdle:
    """cassini-kloa. Reported live: a supervisor exited 255 with every
    container of the stack also exited 255 (a total provisioning failure),
    and separately a run that provisioned cleanly and then died mid-suite.
    Both read `phase: idle, orphaned: false` — the unconditional fall-through
    default IDLE was never written to be, per its own docstring, and the two
    live facts (phase, orphaned) free to disagree about the same dead run
    (E2: both read simultaneously on the box).

    Mutation-verify subject: reverting RunState.phase's FAILED branch (or
    RunState.orphaned's leftover-containers branch) alone must reproduce the
    exact reported shape on `test_the_reported_shape_is_no_longer_idle` /
    `test_the_reported_shape_is_orphaned` below.
    """

    def _sup(self, *, exit_code=255, running=False, run_id="r1", missing_exit_code=False, log=()):
        payload = {
            "State": {"Running": running, "StartedAt": "2026-08-21T10:45:00.000000000Z"},
            "Config": {
                "Labels": labels.build(
                    role=labels.Role.SUPERVISOR, wid="sa-dead", worktree="salesagent-1210", run_id=run_id
                )
            },
            "cassini.log": log,
        }
        if not missing_exit_code:
            payload["State"]["ExitCode"] = exit_code
        return Observation(payload)

    def _stack(self, service, *, exit_code=255, running=False):
        return Observation(inspect_payload(service=service, running=running, exit_code=exit_code))

    def _state(self, *obs):
        return RunState(observed_at=daemon_at("2026-08-21T10:50:00.000000000Z"), containers=tuple(obs))

    def test_the_reported_shape_is_no_longer_idle(self):
        """The total-provisioning-failure report, verbatim: adcp-server and
        proxy both exit 255 beside a supervisor that also exited 255."""
        st = self._state(self._sup(), self._stack("adcp-server"), self._stack("proxy"))
        assert st.phase is Phase.FAILED, f"a dead run with real evidence of failure read {st.phase}"

    def test_the_reported_shape_is_orphaned(self):
        """E2: `orphaned` must not independently disagree with `phase` about
        the same dead run."""
        st = self._state(self._sup(), self._stack("adcp-server"), self._stack("proxy"))
        assert st.orphaned, "dead run's own containers still occupy the box and nobody was told"

    def test_a_supervisor_that_exited_zero_stays_idle(self):
        """A run that finished SUCCESSFULLY must not become a fabricated
        failure — top._phase_cell already tells this apart from a genuine
        idle workspace by name ('finished (residue)'), which this must not
        break."""
        st = self._state(self._sup(exit_code=0))
        assert st.phase is Phase.IDLE

    def test_an_unreadable_exit_code_stays_idle_rather_than_guessing_failed(self):
        """No evidence of failure is not evidence of success either — this
        model's own rule everywhere else applies here too: refuse rather than
        fabricate."""
        st = self._state(self._sup(missing_exit_code=True))
        assert st.phase is Phase.IDLE

    def test_a_lone_exited_supervisor_is_not_orphaned(self):
        """Nothing beside it ever existed to have lost its owner — the
        companion case to test_a_finished_supervisor_reads_exited
        (TestTheSupervisorColumn), asserted directly on the model this time."""
        st = self._state(self._sup())
        assert st.phase is Phase.FAILED, "sanity: this run really did fail"
        assert not st.orphaned, "a lone exited supervisor has nothing left to orphan"

    def test_an_unreadable_exit_code_with_leftover_containers_is_orphaned(self):
        """cassini-muhx. The companion to
        test_an_unreadable_exit_code_stays_idle_rather_than_guessing_failed:
        that test proves an unknown exit code must not FABRICATE a failure.
        This one proves the opposite mistake -- an unknown exit code must
        also not FABRICATE a clean pass by exempting the run from the same
        leftover-containers leak check a genuine failure gets.

        Before this fix, `orphaned`'s guard read `not sup.exit_code`, which
        is True for BOTH a real exit-0 (deliberately exempted -- ordinary
        residue, see test_an_ordinary_successful_finish_is_not_orphaned) AND
        an unparseable exit code (which must NOT be exempted, because nobody
        actually knows this run finished cleanly). Only a KNOWN-clean exit
        may excuse a run from the leak check.
        """
        st = self._state(self._sup(missing_exit_code=True), self._stack("adcp-server"))
        assert st.phase is Phase.IDLE, "sanity: no evidence of failure, so no fabricated FAILED"
        assert st.orphaned, (
            "an unparseable exit code silently exonerated a leaked run -- its own containers "
            "still occupy the box and nobody was told"
        )

    def test_a_genuine_idle_workspace_stays_unorphaned(self):
        """Not touched by any of the above: no supervisor was ever observed
        for this identity at all."""
        sidecar = Observation(inspect_payload(service="", running=True))
        st = self._state(sidecar)
        assert st.phase is Phase.IDLE
        assert not st.orphaned

    def test_an_ordinary_successful_finish_is_not_orphaned(self):
        """A passed run whose stack has already stopped is residue, not a
        leak -- caught for real by test_a_finished_run_is_counted_not_shown
        (a first draft of the E2 fix flagged EVERY exited supervisor with
        company, which turned this exact shape into `SUP: ORPHAN` and
        reintroduced the disease cassini-qay.3 closed: a passing run reading
        as a finding)."""
        st = self._state(self._sup(exit_code=0), self._stack("tests", running=False))
        assert st.phase is Phase.IDLE, "sanity: this run really did finish, not fail"
        assert not st.orphaned, "ordinary post-run residue is not a leak"

    def test_reached_work_is_true_once_a_work_container_was_ever_seen(self):
        """D3's second shape: provisioned fine, then died during/before the
        suite. The work container itself may already be exited — presence,
        not liveness, is the signal."""
        st = self._state(self._sup(), self._stack("tests", running=False))
        assert st.reached_work is Reading.YES

    def test_reached_work_is_no_when_only_the_stack_ever_existed(self):
        """D3's first shape: never got past bringing the stack up. A
        supervisor was observed (the anchor NO requires), so this is a
        confident negative, not UNKNOWN."""
        st = self._state(self._sup(), self._stack("adcp-server"), self._stack("proxy"))
        assert st.reached_work is Reading.NO

    def test_reached_work_is_unknown_with_no_supervisor_observed_at_all(self):
        """No persisting principal container exists to trust an absence
        reading from -- the "old" run shape (RunState.is_supervisor's own
        docstring). Silence here is honestly unknown, never a guessed NO."""
        st = self._state(self._stack("adcp-server"), self._stack("proxy"))
        assert st.reached_work is Reading.UNKNOWN

    def test_reached_work_reads_yes_for_a_finished_run_whose_work_containers_are_already_gone(self):
        """cassini-rm9s, reported live (sa-abd78d70): seven suites ran for
        twenty minutes and wrote reports, the work containers were torn down
        as part of the run's OWN cleanup, and the poll that followed this saw
        zero work containers -- the exact false-negative shape `reached_work`
        exists to prevent, inverted. Docker's `docker ps -a` no longer has the
        WORK container, but the SUPERVISOR container -- whose life EQUALS the
        run's (`RunState.supervisor`'s own docstring) -- is still there, and
        its own persisted log carries the very suite lines the bug report
        quoted verbatim to prove work happened."""
        log = (
            "2026-08-25T17:08:00.0Z bdd_inprocess: commands[0]> pytest tests/bdd_inprocess",
            "2026-08-25T17:13:12.0Z bdd_inprocess: OK (312.05 seconds)",
            "2026-08-25T17:20:17.0Z e2e: commands[0]> pytest tests/e2e",
            "2026-08-25T17:23:18.0Z e2e: exit 1 (180.94 seconds)",
            "2026-08-25T17:28:23.0Z [supervisor] run r1 finished exit=1",
        )
        st = self._state(self._sup(exit_code=1, log=log))
        assert st.phase is Phase.FAILED, "sanity: this is the reported FAILED shape"
        assert st.reached_work is Reading.YES, (
            "the work containers are gone, but the supervisor's own persisted log still proves a "
            "suite ran and finished -- reading this as anything but YES is the reported bug"
        )

    def test_reached_work_stays_no_for_a_slice_that_died_before_any_suite_ever_ran(self):
        """cassini-1ufy, the contrast case this fix must not disturb: an
        image build failure kills the run before compose can even bring up a
        work container, so neither a container nor a suite announcement is
        ever logged -- unlike the finished-run shape above, there is no
        evidence to find here, and this must stay a confident NO rather than
        soften into YES (over-correcting) or UNKNOWN (losing the distinction
        the bead exists to preserve)."""
        log = (
            "2026-08-25T17:00:00.0Z [sa] building test image sa-0c74d963-slice-tests "
            "(source changed; deps cached after)...",
            "2026-08-25T17:00:01.0Z unknown flag: --provenance",
            "2026-08-25T17:00:01.0Z [supervisor] run r1 failed before completion -- exited 16",
        )
        st = self._state(self._sup(exit_code=1, log=log))
        assert st.phase is Phase.FAILED, "sanity: this is the reported FAILED shape"
        assert st.reached_work is Reading.NO, (
            "no suite was ever announced and no work container ever existed for this run -- "
            "must not read as YES or UNKNOWN just because the fix above exists"
        )


class TestTheDeadRunSaysWhatItKnows:
    """cassini-kloa C1/C2, the original report's exact complaint: every OTHER
    column on this row is null/"-" (elapsed, suite, quiet, cpu, mem), so the
    one field with real content must reach the live view instead of a row
    that reads as structurally empty. And D3: the two death shapes must stay
    distinguishable where the evidence allows it, said plainly when it does
    not.
    """

    def _sup(self, *, exit_code=255, output_read=False):
        payload = {
            "State": {"Running": False, "StartedAt": "2026-08-21T10:45:00.000000000Z", "ExitCode": exit_code},
            "Config": {
                "Labels": labels.build(
                    role=labels.Role.SUPERVISOR, wid="sa-dead", worktree="salesagent-1210", run_id="r1"
                )
            },
        }
        if output_read:
            # The poll visited this container's output and it named nothing --
            # distinct from the default, where the poll never read it at all
            # (an exited supervisor is outside POLL_CMD's output loops).
            payload["cassini.log"] = ()
            payload["cassini.banner"] = ()
        return Observation(payload)

    def _stack(self, service, *, exit_code=255, running=False):
        return Observation(inspect_payload(service=service, running=running, exit_code=exit_code))

    def _state(self, *obs):
        return RunState(observed_at=daemon_at("2026-08-21T10:50:00.000000000Z"), containers=tuple(obs))

    def test_a_total_provisioning_failure_names_the_containers(self):
        """The reported shape, rendered. The old row had nothing but "idle"
        and a column of dashes; this is the fix visible."""
        from cassini.top import _phase_cell

        st = self._state(self._sup(), self._stack("adcp-server"), self._stack("proxy"))
        cell = _phase_cell(st)
        assert cell.style == "bold red"
        assert cell.plain.startswith("✗ FAILED (exit 255) —"), cell.plain
        assert "adcp-server" in cell.plain, cell.plain
        assert "proxy" in cell.plain, cell.plain

    def test_never_provisioned_says_so_when_no_stack_detail_survives(self):
        """Only where the supervisor's output was READ and named no suite --
        that absence is evidence. (Before cassini-n1g1 this used a supervisor
        whose output nobody had read, which is exactly the reported shape of a
        finished run reading "never provisioned"; that case is the next test.)"""
        from cassini.top import _phase_cell

        cell = _phase_cell(self._state(self._sup(output_read=True)))
        assert "never provisioned" in cell.plain, cell.plain

    def test_an_unread_lone_supervisor_does_not_claim_never_provisioned(self):
        """cassini-n1g1: a lone exited supervisor whose output the poll never
        read -- da2009f4 after its work containers were removed, having run
        6513 tests. Nothing here says the run never got going, so the cell
        must not say so either; it says the question is open."""
        from cassini.top import _phase_cell

        cell = _phase_cell(self._state(self._sup()))
        assert "never provisioned" not in cell.plain, cell.plain
        assert "died mid-suite" not in cell.plain, cell.plain
        assert "unknown" in cell.plain, cell.plain

    def test_reached_work_is_distinguished_from_never_provisioned(self):
        """D3: a work container was observed for this run, so it is not the
        same shape as a run that never got past the stack coming up.

        It used to say "died mid-suite", and cassini-i8uj found that claim
        printed for runs that had completed with failures. With no record of how the run
        ended, the cell says only what was seen; a run whose record the poll
        read says "finished" or "broke" instead
        (tests/test_a_finished_run_says_how_it_ended.py)."""
        from cassini.top import _phase_cell

        cell = _phase_cell(self._state(self._sup(), self._stack("tests", running=False)))
        assert "reached work, ending unknown" in cell.plain, cell.plain
        assert "died mid-suite" not in cell.plain, cell.plain
        assert "never provisioned" not in cell.plain, cell.plain


class TestBusyMeansGenuinelyActive:
    """cassini-kloa: `phase is not Phase.IDLE` used to stand in for "busy",
    which was fine while IDLE was the only inactive phase. Phase.FAILED is a
    SECOND inactive phase, and a dead run counting toward `slots busy` would
    be the exact defect this ticket closes, one field over.
    """

    def _sup(self, *, exit_code=255, output_read=False):
        payload = {
            "State": {"Running": False, "StartedAt": "2026-08-21T10:45:00.000000000Z", "ExitCode": exit_code},
            "Config": {
                "Labels": labels.build(
                    role=labels.Role.SUPERVISOR, wid="sa-dead", worktree="salesagent-1210", run_id="r1"
                )
            },
        }
        if output_read:
            # The poll visited this container's output and it named nothing --
            # distinct from the default, where the poll never read it at all
            # (an exited supervisor is outside POLL_CMD's output loops).
            payload["cassini.log"] = ()
            payload["cassini.banner"] = ()
        return Observation(payload)

    def test_a_failed_run_does_not_count_as_a_busy_slot(self):
        import json

        from cassini.top import HostStats, as_json

        runs = {"sa-dead": RunState(observed_at=daemon_at("2026-08-21T10:50:00.000000000Z"), containers=(self._sup(),))}
        host = HostStats(cores=16, load1=0.0, load5=0.0, mem_total_gb=1.0, mem_used_gb=0.0, psi_cpu=0.0)
        payload = json.loads(as_json(host, _poll_status(runs)))
        assert payload["runs"][0]["phase"] == "failed", payload["runs"]
        assert payload["slots"] == {"busy": 0}, payload["slots"]


class TestTheContainerCensusIsJudgedAgainstWhatTheBoxCanActuallyRun:
    """cassini-akxs. This class REPLACES TestClaimedCannotExceedTheBoxsOwnCores,
    whose assertions pinned the defect rather than the requirement, and the
    replacement is deliberate -- so the reasoning lives where the change is.

    ## Why the old rule went

    It fired whenever `docker ps -aq`'s count exceeded the host's core count and
    called that "a physically impossible reading". Two things are wrong with it,
    and only the second is the one cassini-akxs was filed about:

    1. The census counts EXITED containers -- the `-a` in `docker ps -aq` is
       load-bearing elsewhere in state.py ("a container that has exited is still
       visible -- it is what distinguishes finished from never existed"). A
       stopped container occupies no core. So the two numbers are not
       commensurable at all, and no threshold could have made that sentence
       true; the WORDING had to go regardless of the number.
    2. It assumed ~1 container per core. One salesagent full-run compose stack is
       ~16 containers (8 server-gw + proxy + tls-proxy + creative-agent +
       adcp-server + creative-pg + postgres + supervisor + tests-run) and the box
       is provisioned for 5 concurrent runs, so ~80 live containers is FULL
       normal load. Observed live firing at 78 (busy) and at 55 (unremarkable,
       an hour later) on 40-core worker-a-vm.

    ## cassini-kloa's own numbers are re-diagnosed as ordinary

    kloa E2 reported the census climbing 15 -> 27 -> 28 on a 16-core box over ~40
    minutes and treated the silence as the bug. Under the corrected density that
    is under two full-run stacks: an unremarkable reading, and the alarm was the
    bug. So `test_the_founding_observation_is_now_recognised_as_ordinary` below
    asserts the exact opposite of what the old
    `test_fires_when_claimed_exceeds_cores` did. That inversion is the fix, not a
    weakening -- and kloa's real finding (residue accumulating unreclaimed) is
    preserved as the CAUSE the message now points at, rather than as a claim
    about physics.
    """

    def _host(self, cores):
        from cassini.top import HostStats

        return HostStats(cores=cores, load1=0.0, load5=0.0, mem_total_gb=1.0, mem_used_gb=0.0, psi_cpu=0.0)

    def _status(self, container_census):
        return model.PollStatus(
            reachable=model.Reading.YES,
            poll_complete=model.Reading.YES,
            container_census=container_census,
            observed_at=daemon_at("2026-08-21T10:50:00.000000000Z"),
            runs={},
        )

    def test_the_founding_observation_is_now_recognised_as_ordinary(self):
        """28 containers on a 16-core box: under two full-run stacks."""
        from cassini.top import capacity_error

        assert capacity_error(self._host(16), self._status(28)) is None

    def test_a_fully_loaded_box_is_silent(self):
        """5 concurrent full runs of ~16 containers each on a 40-core box -- the
        exact load the box is provisioned for. An alarm here would fire on every
        good day, which is what made the old rule useless."""
        from cassini.top import capacity_error

        assert capacity_error(self._host(40), self._status(80)) is None

    def test_the_reported_live_readings_are_silent(self):
        """The two numbers cassini-akxs was filed over: 78 on a heavily loaded
        40-core box, and 55 an hour later under unremarkable load."""
        from cassini.top import capacity_error

        assert capacity_error(self._host(40), self._status(78)) is None
        assert capacity_error(self._host(40), self._status(55)) is None

    def test_a_genuine_runaway_still_fires(self):
        from cassini.top import MAX_CONTAINERS_PER_CORE, capacity_error

        runaway = 16 * MAX_CONTAINERS_PER_CORE + 1
        msg = capacity_error(self._host(16), self._status(runaway))
        assert msg is not None
        assert str(runaway) in msg, msg

    def test_the_ceiling_itself_is_not_over_it(self):
        from cassini.top import MAX_CONTAINERS_PER_CORE, capacity_error

        ceiling = 16 * MAX_CONTAINERS_PER_CORE
        assert capacity_error(self._host(16), self._status(ceiling)) is None, "equal to the ceiling is not OVER it"

    def test_the_message_no_longer_claims_the_reading_is_impossible(self):
        """The census counts exited containers, which occupy no core -- so
        'physically impossible' was never a supportable claim about this number,
        at any threshold. What the message may say is that the count is far
        above what a box this size is provisioned to run."""
        from cassini.top import MAX_CONTAINERS_PER_CORE, capacity_error

        msg = capacity_error(self._host(16), self._status(16 * MAX_CONTAINERS_PER_CORE + 50))
        assert msg is not None
        assert "impossible" not in msg.lower(), msg

    def test_the_ceiling_scales_with_the_box(self):
        """Cores stay the SCALING variable -- not a bound, but how cassini knows
        how big the box is. A fixed absolute ceiling would be wrong on a 4-core
        box and on a 40-core one in opposite directions."""
        from cassini.top import capacity_error

        census = 100
        assert capacity_error(self._host(4), self._status(census)) is not None, "too many for a small box"
        assert capacity_error(self._host(40), self._status(census)) is None, "ordinary for a large one"

    def test_as_json_stays_silent_on_an_already_reported_unreachable_box(self):
        """`capacity_error` itself is a pure comparison and does not ask
        whether the box is reachable — cassini-n782's own guard caps top.py
        at exactly the one sanctioned place that decides reachability from a
        core count, so a second one may not live inside this function (see
        its docstring). `as_json` (its one caller today; `build_table` used
        to be the other, deleted as dead-by-routing code by cassini-d7tx)
        gates the CALL instead, on the same `host.cores == 0` sentinel it
        already computes for `error` — proven here over the real shape: an
        unreachable poll's own `container_census` sentinel is -1 (state.py's
        `_parse`), which this constructs directly rather than relying on
        that coincidence."""
        import json

        from cassini.top import HostStats, as_json

        host = HostStats(cores=0, load1=0.0, load5=0.0, mem_total_gb=0.0, mem_used_gb=0.0, psi_cpu=None)
        payload = json.loads(as_json(host, self._status(-1)))
        assert payload["error"] == "could not reach the box"
        assert payload["capacity_error"] is None, "a second message stacked on top of `error` is not a second finding"


class TestTheRunColumnAlwaysIdentifiesSomething:
    """ "?" cannot be acted on.

    The worktree name comes from a label. When it is absent the row used to read
    "?", which names nothing — while the wid is always present and is exactly
    what `cassini status`, `kill` and `follow` take as an argument.

    Not a hypothetical: it is how every container that predates the label, or
    that something else created, renders.
    """

    def _run(self, labels_):
        return {
            "sa-fallback": RunState(
                observed_at=daemon_at("2026-08-13T12:05:00.000000000Z"),
                containers=(
                    Observation(
                        {
                            "State": {"Running": True, "StartedAt": "2026-08-13T12:00:00.000000000Z", "ExitCode": 0},
                            "Config": {"Labels": labels_},
                        }
                    ),
                ),
            )
        }

    def _row(self, runs):
        # rows() rather than the old build_table()-rendered text (cassini-d7tx
        # deleted the Rich renderer, dead by routing) -- this is the decision
        # this class actually pins, per rows()'s own docstring: separated from
        # rendering specifically so a display-framework swap (or removal)
        # cannot touch it.
        from cassini.top import rows

        ordered, _hidden = rows(runs)
        return ordered[0]

    def test_a_missing_worktree_label_falls_back_to_the_wid(self):
        row = self._row(self._run({"cassini.owner": "cassini", "cassini.wid": "sa-fallback"}))
        assert row["WORKTREE"] == "sa-fallback", "no worktree label and no wid fallback: the row named nothing"

    def test_a_worktree_label_is_preferred_when_present(self):
        row = self._row(
            self._run({"cassini.owner": "cassini", "cassini.wid": "sa-fallback", "cassini.worktree": "salesagent-1900"})
        )
        assert row["WORKTREE"] == "salesagent-1900"


class TestExactlyOneSupervisorPerRun:
    """A supervisor is an INVARIANT, not a status.

    This class previously asserted the OPPOSITE: that an ad-hoc slice with no
    supervisor was normal, and the column should say "n/a". That was true before
    cassini-zp4 unified the entry point — slices were launched directly and owned
    by the local process. It became a lie the moment every run went through
    lifecycle.launch, and it hid exactly the state the column exists to report.

    Two checks, as the user framed them: the supervisor is RUNNING, and there is
    only ONE. The second was never made anywhere — find_supervisor returns a list
    and callers take [0], so two supervisors for one wid would be tolerated in
    silence.
    """

    def _c(self, role, kind, running=True):
        return Observation(
            {
                "State": {"Running": running, "StartedAt": "2026-08-13T12:00:00.000000000Z", "ExitCode": 0},
                "Config": {
                    "Labels": {
                        "cassini.owner": "cassini",
                        "cassini.role": role,
                        "cassini.wid": "sa-aaa",
                        "cassini.kind": kind,
                    }
                },
            }
        )

    def _state(self, *obs):
        return RunState(observed_at=daemon_at("2026-08-13T12:05:00.000000000Z"), containers=tuple(obs))

    def test_a_slice_with_no_supervisor_is_now_an_orphan(self):
        """The exemption is gone. Since the unification a slice HAS a
        supervisor, so its absence means the same thing it means for a run."""
        assert self._state(self._c("slice", "test")).orphaned

    def test_a_run_with_no_supervisor_is_still_an_orphan(self):
        assert self._state(self._c("slice", "run")).orphaned

    def test_one_running_supervisor_is_the_healthy_case(self):
        st = self._state(self._c("supervisor", "test"), self._c("slice", "test"))
        assert len(st.supervisors) == 1
        assert not st.orphaned

    def test_two_supervisors_are_counted(self):
        """Never checked before: find_supervisor returns a list and callers take
        [0], so a duplicate owner was tolerated in silence."""
        st = self._state(self._c("supervisor", "run"), self._c("supervisor", "run"), self._c("slice", "run"))
        assert len(st.supervisors) == 2

    def test_the_column_shouts_when_there_is_more_than_one(self):
        from cassini.top import _supervisor_cell

        st = self._state(self._c("supervisor", "run"), self._c("supervisor", "run"))
        assert _supervisor_cell(st).plain == "2!"

    def test_the_column_says_up_for_a_slice_with_a_supervisor(self):
        """The regression this fixes: a slice reported n/a even when its
        supervisor was running, because the column short-circuited on kind."""
        from cassini.top import _supervisor_cell

        st = self._state(self._c("supervisor", "test"), self._c("slice", "test"))
        assert _supervisor_cell(st).plain == "up"


class TestNamesAreNotSilentlyShortened:
    """`ix/uc004-delivery-breakdowns` and `salesagent-a3-signin`.

    The RUN column cut at 20 chars and BRANCH kept the LAST 28, so a leading
    `f` disappeared — the exact character distinguishing `fix/` from `feat/`,
    on the one field most useful for telling two runs apart.

    A wrapped name is readable. A silently shortened one is a different name.
    """

    def _run(self, worktree, branch):
        return {
            "sa-x": RunState(
                observed_at=daemon_at("2026-08-13T12:05:00.000000000Z"),
                containers=(
                    Observation(
                        {
                            "State": {"Running": True, "StartedAt": "2026-08-13T12:00:00.000000000Z", "ExitCode": 0},
                            "Config": {
                                "Labels": {
                                    "cassini.owner": "cassini",
                                    "cassini.wid": "sa-x",
                                    "cassini.worktree": worktree,
                                    "cassini.branch": branch,
                                    "cassini.role": "supervisor",
                                }
                            },
                        }
                    ),
                ),
            )
        }

    def _row(self, runs):
        # rows() rather than the old build_table()-rendered text (cassini-d7tx
        # deleted the Rich renderer, dead by routing). BRANCH/WORKTREE are
        # carried through verbatim by rows() itself -- `run.branch or "-"`,
        # `run.worktree or run.wid or key`, no slicing -- which is exactly the
        # decision this class pins: nothing upstream of rendering may shorten
        # a name.
        from cassini.top import rows

        ordered, _hidden = rows(runs)
        return ordered[0]

    def test_a_long_branch_is_not_truncated(self):
        row = self._row(self._run("salesagent-a1-uc004", "fix/uc004-delivery-breakdowns"))
        assert row["BRANCH"] == "fix/uc004-delivery-breakdowns"

    def test_a_long_worktree_is_not_truncated(self):
        row = self._row(self._run("salesagent-a3-signing", "feat/rfc9421-request-signing"))
        assert row["WORKTREE"] == "salesagent-a3-signing"

    def test_feat_and_fix_stay_distinguishable(self):
        """The specific loss: keeping the LAST 28 chars ate the leading f."""
        row = self._row(self._run("w", "feat/secure-outbound-fetch"))
        assert row["BRANCH"].startswith("feat/")


class TestTheCpuColumnCarriesANumber:
    """cassini-5f6 / cassini-03k.28: CPU read "-" for every run, always.

    Not a formatting bug — nothing collected it. The cell was a literal `"-"`
    with a comment deferring to a ticket that had already been closed as
    unrelated, so the column had been decorative since the rich rewrite and
    would have stayed decorative indefinitely.

    Tested from the RAW POLL REPLY through to the rendered table, because the
    part that can break is the JOIN: `docker stats` and `docker inspect` return
    two separate tables on one round trip, matched by short container id. A test
    that hand-built an Observation with stats already attached would prove the
    formatting and skip the only interesting step.
    """

    def _payload(self, rows: str, stats: str) -> str:
        return f"2026-08-13T11:05:00Z\n---\n{rows}\n---STATS---\n{stats}"

    def _labels(self, role: str) -> str:
        import json

        return json.dumps(
            {
                "cassini.owner": "cassini",
                "cassini.wid": "salesagent-a1",
                "cassini.worktree": "salesagent-a1",
                "cassini.role": role,
                "cassini.kind": "test",
            }
        )

    def _runs(self):
        from cassini import state

        rows = "\n".join(
            [
                f"aaaaaaaaaaaa\ttrue\t2026-08-13T11:00:00Z\t0\t{self._labels('supervisor')}",
                f"bbbbbbbbbbbb\ttrue\t2026-08-13T11:00:10Z\t0\t{self._labels('slice')}",
            ]
        )
        stats = f"{'a' * 64}\t0.50%\t12MiB / 15.6GiB\n{'b' * 64}\t180.25%\t2.5GiB / 15.6GiB"
        return state.runs_from(self._payload(rows, stats)).runs

    def test_the_numbers_reach_the_containers(self):
        run = self._runs()["salesagent-a1"]
        by_role = {c.cassini.role: c for c in run.containers}
        assert by_role["slice"].cpu == "180.25%"
        assert by_role["slice"].mem == "2.5GiB / 15.6GiB"

    def test_a_run_reports_the_cpu_of_everything_it_owns(self):
        """One row per run, but a run is several containers. The number the
        reader wants is what the RUN is costing the box, so the running
        containers' percentages add up — 0.50 + 180.25."""
        run = self._runs()["salesagent-a1"]
        assert run.cpu == "180.8%", run.cpu

    def test_the_run_reports_its_total_memory(self):
        run = self._runs()["salesagent-a1"]
        assert run.mem == "2.5GiB", run.mem

    def test_the_row_carries_it(self):
        """rows() -- not the old build_table()-rendered text (cassini-d7tx
        deleted the Rich renderer, dead by routing) -- is where CPU/MEM cross
        from RunState into a display row; this proves the wiring, not just
        that RunState itself computed the right number (the two tests above
        already pin that)."""
        from cassini.top import rows

        ordered, _hidden = rows(self._runs())
        row = ordered[0]
        assert row["CPU"] == "180.8%", row
        assert row["MEM"] == "2.5GiB", row

    def test_a_missing_sample_does_not_break_the_poll(self):
        """`docker stats` races container exit. A monitor must lose the NUMBER,
        never the row — the old failure mode was worse than a dash."""
        from cassini import state
        from cassini.top import rows

        sup = f"{'s' * 12}\ttrue\t2026-08-13T11:00:00Z\t0\t{self._labels('supervisor')}"
        row_lines = f"cccccccccccc\ttrue\t2026-08-13T11:00:00Z\t0\t{self._labels('slice')}\n{sup}"
        runs = state.runs_from(self._payload(row_lines, "")).runs
        assert runs["salesagent-a1"].cpu == "-"
        ordered, _hidden = rows(runs)
        assert len(ordered) == 1, "one run collapsed to more than one row"
        assert ordered[0]["WORKTREE"] == "salesagent-a1"


class TestTwoRunsInOneWorktreeAreTwoRows:
    """cassini-a5z: the run map was keyed by WORKTREE, so it could not name a run.

    Restarting in the same worktree produced the same key, the same row and the
    same identity on screen — there was nothing to tell the new run from the one
    it replaced. The run-id was already stamped on every supervisor; only the
    grouping and the display ignored it.

    Driven through the raw poll reply for the same reason as the CPU tests: the
    interesting part is the GROUPING of a real box's containers, and a fixture
    of hand-built RunStates would assert the display over a structure the parser
    might never produce.
    """

    def _row(self, cid: str, *, role: str, run: str | None, running: bool = True, started: str = "11:00:00") -> str:
        import json

        lbls = {
            "cassini.owner": "cassini",
            "cassini.wid": "salesagent-a1",
            "cassini.worktree": "salesagent-a1",
            "cassini.role": role,
            "cassini.branch": "feat/x",
        }
        if run:
            lbls["cassini.run-id"] = run
        return f"{cid}\t{str(running).lower()}\t2026-08-13T{started}Z\t0\t{json.dumps(lbls)}"

    def _runs(self, *rows: str):
        from cassini import state

        return state.runs_from("2026-08-13T11:30:00Z\n---\n" + "\n".join(rows) + "\n---STATS---\n").runs

    def test_a_restart_in_the_same_worktree_is_a_second_row(self):
        runs = self._runs(
            self._row("a" * 12, role="supervisor", run="1111aaaa2222", running=False, started="10:00:00"),
            self._row("b" * 12, role="supervisor", run="3333bbbb4444", started="11:00:00"),
        )
        assert len(runs) == 2, runs
        assert {r.run_id for r in runs.values()} == {"1111aaaa2222", "3333bbbb4444"}

    def test_each_row_keeps_its_own_clock(self):
        """The point of the split: the finished run's elapsed must not be the
        live one's. Sharing a key was how one run's numbers were shown as the
        other's."""
        runs = self._runs(
            self._row("a" * 12, role="supervisor", run="1111aaaa2222", running=False, started="10:00:00"),
            self._row("b" * 12, role="supervisor", run="3333bbbb4444", started="11:00:00"),
        )
        by_run = {r.run_id: r for r in runs.values()}
        # `age`, not `elapsed`: elapsed is the WORK clock and these two runs
        # have no work container, which is the whole reason they need separate
        # rows rather than separate clocks on one row.
        assert by_run["3333bbbb4444"].age.total_seconds() == 30 * 60
        assert by_run["1111aaaa2222"].age.total_seconds() == 90 * 60

    def test_a_worktree_scoped_sidecar_joins_the_current_run(self):
        """Sidecars and networks carry no run-id BY DESIGN — labels.py refuses
        to stamp one, because they outlive any single run. They still have to
        appear somewhere, and the somewhere is the run using them now."""
        runs = self._runs(
            self._row("a" * 12, role="supervisor", run="3333bbbb4444", started="11:00:00"),
            self._row("c" * 12, role="sidecar", run=None, started="09:00:00"),
        )
        assert len(runs) == 1
        roles = {c.cassini.role.value for c in next(iter(runs.values())).containers}
        assert roles == {"supervisor", "sidecar"}

    def test_a_warm_sidecar_with_no_run_is_still_an_idle_worktree(self):
        runs = self._runs(self._row("c" * 12, role="sidecar", run=None))
        assert list(runs) == ["salesagent-a1"]
        assert runs["salesagent-a1"].run_id is None

    def test_the_run_id_is_on_screen(self):
        """rows() -- not the old build_table()-rendered text (cassini-d7tx
        deleted the Rich renderer, dead by routing) -- is what carries the
        run-id and the wid into a display row."""
        from cassini.top import rows

        runs = self._runs(self._row("b" * 12, role="supervisor", run="3333bbbb4444"))
        ordered, _hidden = rows(runs)
        row = ordered[0]
        assert "3333bbbb" in row["RUN"], row
        assert "salesagent-a1" in row["RUN"], "the wid is what every command takes; it cannot leave the row"


class TestLivenessIsAboutTheWorktreeNotTheKey:
    """is_live(wid) was a dict lookup on a wid-keyed map. Once a worktree can
    hold several runs, the question 'is this worktree busy' is a search, and the
    answer must be yes while ANY of its runs is running."""

    def _payload(self, *rows: str) -> str:
        return "2026-08-13T11:30:00Z\n---\n" + "\n".join(rows) + "\n---STATS---\n"

    def test_a_finished_run_beside_a_live_one_still_reads_live(self, monkeypatch):
        import json

        from cassini import runtime, state

        def row(cid, run, running):
            lbls = {
                "cassini.owner": "cassini",
                "cassini.wid": "salesagent-a1",
                "cassini.worktree": "salesagent-a1",
                "cassini.role": "supervisor",
                "cassini.run-id": run,
            }
            return f"{cid}\t{str(running).lower()}\t2026-08-13T11:00:00Z\t0\t{json.dumps(lbls)}"

        payload = self._payload(row("a" * 12, "old1", False), row("b" * 12, "new2", True))
        monkeypatch.setattr(
            runtime, "_run_remote", lambda *a, **k: type("R", (), {"returncode": 0, "stdout": payload})()
        )
        assert state.is_live(capabilities.observer(), "salesagent-a1") is True


class TestOneWorktreeGetsOneRow:
    """cassini-03k.31: nine rows for one worktree, and which one you saw was
    Docker's listing order.

    Recorded honestly: written AFTER the change, not red-first — the defect
    surfaced from a LIVE render while implementing cassini-a5z (per-run keying
    turned every historical exited supervisor into its own row) and was fixed in
    the same sitting. Mutation-checked instead: restoring the worktree-name-only
    sort key makes `test_two_polls_of_an_unchanged_box_render_the_same` fail.

    The reported symptom was not a wrong number. It was a row reading
    `testing (test)` on one poll and `idle (sidecar)` on the next with nothing
    on the box having changed — the table switching which unrelated historical
    entry occupied the visible position. That is worse than missing data,
    because it is indistinguishable from a real transition.
    """

    def _row(self, cid: str, *, run: str, running: bool, started: str, role: str = "supervisor") -> str:
        import json

        return "\t".join(
            [
                cid,
                str(running).lower(),
                f"2026-08-13T{started}Z",
                "0",
                json.dumps(
                    {
                        "cassini.owner": "cassini",
                        "cassini.wid": "sa-a2",
                        "cassini.worktree": "salesagent-a2-fetch",
                        "cassini.branch": "feat/secure-outbound-fetch",
                        "cassini.role": role,
                        "cassini.run-id": run,
                    }
                ),
            ]
        )

    def _rows(self):
        """Eight finished runs and one live one — the live box, in miniature."""
        old = [self._row(f"{i:012d}", run=f"old{i}", running=False, started=f"1{i}:00:00") for i in range(8)]
        live = self._row("f" * 12, run="livework", running=True, started="19:00:00")
        return old + [live]

    def _result(self, payload, **kw):
        # top.rows() rather than the old build_table()-rendered text
        # (cassini-d7tx deleted the Rich renderer, dead by routing) -- the
        # collapse-to-one-row and the stable-ordering guarantee this class
        # pins both live in rows(), per its own docstring.
        from cassini import state
        from cassini.top import rows

        runs = state.runs_from(payload).runs
        return rows(runs, **kw)

    def _payload(self, rows):
        return "2026-08-13T19:30:00Z\n---\n" + "\n".join(rows) + "\n---STATS---\n"

    # KEPT — and cassini-qay.3's disposition table was wrong to list this class
    # as migratable. Mutation-checked against the scenario suite: zeroing
    # `top._rank` and deleting `_visible`'s per-worktree collapse outright both
    # leave ALL ELEVEN tests in tests/test_scenario_top.py green, because
    # `_worth_a_row` filters a finished run out BEFORE the collapse runs and no
    # world ever presents two SURVIVING runs for one worktree. The defect this
    # class exists for — cassini-03k.31, nine entries for one worktree and which
    # one you saw was Docker's listing order — is reachable only from a poll a
    # test fabricates. A real daemon cannot be made to hold that shape without
    # two live runs in one worktree, which cassini itself will not create.
    #
    # `test_all_shows_every_run` DID migrate (top.rows(show_all=True), covered by
    # test_scenario_top.py::test_a_finished_run_is_counted_not_shown_and_shown_under_all)
    # and is gone.
    def test_nine_entries_for_one_worktree_render_as_one_row(self):
        ordered, _hidden = self._result(self._payload(self._rows()))
        worktrees = [r["WORKTREE"] for r in ordered]
        assert worktrees.count("salesagent-a2-fetch") == 1, worktrees

    def test_the_row_shown_is_the_live_one(self):
        ordered, _hidden = self._result(self._payload(self._rows()))
        assert any("livework" in r["RUN"] for r in ordered), ordered

    def test_two_polls_of_an_unchanged_box_render_the_same(self):
        """`docker ps -aq` does not promise an order. Reversing it stands in for
        the poll-to-poll reordering that produced the flicker."""
        rows = self._rows()
        forward, _ = self._result(self._payload(rows))
        backward, _ = self._result(self._payload(list(reversed(rows))))
        # Identity fields only, not the whole row: STATE/SUP/QUIET carry
        # rich.Text cells, and the flicker bug this class exists for was about
        # WHICH entry occupies the visible position, not the cells' exact style.
        identity = lambda ordered: [(r["_key"], r["RUN"], r["WORKTREE"]) for r in ordered]  # noqa: E731
        assert identity(forward) == identity(backward)

    def test_the_hidden_ones_are_counted_not_silently_dropped(self):
        _ordered, hidden = self._result(self._payload(self._rows()))
        assert hidden == 8, hidden


class TestTheDisplaySaysWhatTheRunIsDoingNow:
    """cassini-03k.30 and cassini-1g7, which are one mechanism.

    STATE read `testing (run)` from the first suite to the last — for a run that
    goes unit -> integration -> bdd_inprocess -> bdd_e2e, each of them minutes
    long, the column stopped carrying information exactly when it started
    mattering. And ELAPSED counts identically for a run that is working and one
    that is wedged, so 35m told the reader nothing either way.

    Both are answered by the run's own OUTPUT, which the poll now carries on the
    same round trip. Driven through the raw poll reply, because the parse (the
    `==<id>` framing, the daemon timestamps, the suite banner) is the part that
    can break.
    """

    def _payload(self, log_lines: list[str], *, started: str = "19:00:00") -> str:
        import json

        lbls = {
            "cassini.owner": "cassini",
            "cassini.wid": "sa-a1",
            "cassini.worktree": "salesagent-a1",
            "cassini.role": "supervisor",
            "cassini.run-id": "run1",
            "cassini.kind": "run",
        }
        row = f"{'a' * 12}\ttrue\t2026-08-13T{started}Z\t0\t{json.dumps(lbls)}"
        logs = "==" + "a" * 12 + "\n" + "\n".join(log_lines)
        return f"2026-08-13T19:30:00Z\n---\n{row}\n---STATS---\n\n---LOGS---\n{logs}"

    def _run(self, lines, **kw):
        from cassini import state

        return next(iter(state.runs_from(self._payload(lines, **kw)).runs.values()))

    def test_the_live_suite_comes_from_the_runs_own_output(self):
        run = self._run(
            [
                "2026-08-13T19:05:00.1Z unit: commands[0]> pytest tests/unit",
                "2026-08-13T19:20:00.1Z bdd_inprocess: commands[0]> pytest -p no:randomly",
            ]
        )
        assert run.suite == "bdd_inprocess"

    def test_a_direct_pytest_slice_still_names_its_suite(self):
        """`cassini test integration` runs pytest, not tox — no env banner."""
        run = self._run(["2026-08-13T19:29:00.0Z tests/integration/test_egress.py::test_one PASSED"])
        assert run.suite == "integration"

    def test_under_tox_dash_p_a_finished_suites_output_does_not_outrank_the_one_still_running(self):
        """cassini-kka: `tox -p` buffers each env's captured output and
        flushes it as one contiguous block when THAT env completes, rather
        than truly interleaving lines in real time. A FAST suite (unit)
        that finishes first has its block land in the log AFTER a SLOWER
        suite's (integration) most recent real-time line, even though
        integration is the one still actually running. Reading "most
        recent matching line" as "the suite running now" is not merely
        imprecise here — unit's own completion line ("unit: OK") sits
        between the two, so the run is DEFINITELY not still in unit by the
        time this poll happens, yet _SUITE_RE's most-recent-match still
        names it."""
        run = self._run(
            [
                "2026-08-13T19:00:00.0Z unit: commands[0]> pytest tests/unit",
                "2026-08-13T19:00:00.1Z integration: commands[0]> pytest tests/integration",
                "2026-08-13T19:05:00.0Z tests/integration/test_a.py::test_1 PASSED",
                "2026-08-13T19:05:30.0Z tests/unit/test_b.py::test_9 PASSED",
                "2026-08-13T19:05:31.0Z unit: OK (5.31 seconds)",
            ]
        )
        assert run.suite != "unit", (
            "unit's own completion line ('unit: OK') is the most recent output — the suite it just "
            "finished must not be reported as the one still running"
        )

    def test_a_fail_completion_line_disqualifies_its_suite_too(self):
        """Live-verified (tox 4.49.1, real `tox -p -o` run): a failed env's
        completion line reads 'X: exit N (...)' / 'X: FAIL ...', not 'X: OK'
        — the disqualification must not be OK-only."""
        run = self._run(
            [
                "2026-08-13T19:00:00.0Z fail: commands[0]> pytest tests/fail",
                "2026-08-13T19:00:00.1Z slow: commands[0]> pytest tests/slow",
                "2026-08-13T19:05:00.0Z tests/slow/test_a.py::test_1 PASSED",
                "2026-08-13T19:05:20.0Z tests/fail/test_b.py::test_9 FAILED",
                "2026-08-13T19:05:21.0Z fail: exit 1 (0.01 seconds)",
            ]
        )
        assert run.suite != "fail", (
            "fail's own completion line ('fail: exit 1') is the most recent output — a FAILED suite "
            "must be disqualified exactly like an OK one, not just the OK wording"
        )

    def test_when_every_matching_line_belongs_to_an_already_completed_suite_the_suite_is_honestly_unknown(self):
        """The still-running suite has printed nothing recent enough to be in
        this tail — every candidate the regex CAN match has since finished.
        Reporting None (unknown) here is strictly better than confidently
        naming a suite that is provably no longer running."""
        run = self._run(
            [
                "2026-08-13T19:00:00.0Z unit: commands[0]> pytest tests/unit",
                "2026-08-13T19:05:00.0Z tests/unit/test_a.py::test_1 PASSED",
                "2026-08-13T19:05:01.0Z unit: OK (5.01 seconds)",
            ]
        )
        assert run.suite is None, "every suite the tail could name has already completed — must not guess"

    def test_the_suites_table_names_every_suite_and_its_own_state(self):
        """cassini-v1l: `suite` answers "which ONE is running right now" and
        discards everything else -- correct for that question, but `tox -p`
        genuinely runs several suites at once and no field says so. `suites`
        is the table `suite` throws away: every suite the tail has named, in
        the order it FIRST announced itself, each carrying its own state --
        not one name standing in for all of them."""
        run = self._run(
            [
                "2026-08-13T19:00:00.0Z unit: commands[0]> pytest tests/unit",
                "2026-08-13T19:00:00.1Z integration: commands[0]> pytest tests/integration",
                "2026-08-13T19:05:00.0Z tests/integration/test_a.py::test_1 PASSED",
                "2026-08-13T19:05:30.0Z tests/unit/test_b.py::test_9 PASSED",
                "2026-08-13T19:05:31.0Z unit: OK (5.31 seconds)",
            ]
        )
        names = [s.name for s in run.suites]
        assert names == ["unit", "integration"], (
            f"expected both suites in first-seen order, got {names} -- a table that drops the still-running "
            "suite is the exact cardinality bug this bead exists to fix"
        )
        by_name = {s.name: s.status for s in run.suites}
        assert by_name["unit"] is model.SuiteStatus.PASSED, by_name
        assert by_name["integration"] is model.SuiteStatus.RUNNING, (
            "integration never printed a completion line in this tail and must not be reported as finished"
        )

    def test_a_failed_suite_is_named_failed_not_merely_finished(self):
        """A table that could only say running/finished would discard the
        single most useful fact in the log -- design point 3."""
        run = self._run(
            [
                "2026-08-13T19:00:00.0Z fail: commands[0]> pytest tests/fail",
                "2026-08-13T19:05:20.0Z tests/fail/test_b.py::test_9 FAILED",
                "2026-08-13T19:05:21.0Z fail: exit 1 (0.01 seconds)",
            ]
        )
        assert run.suites == (model.SuiteProgress(name="fail", status=model.SuiteStatus.FAILED),), run.suites

    def test_a_slice_names_its_one_suite_in_the_table_too(self):
        """A slice runs pytest directly and announces itself with `[cassini]
        suite=<name>` -- no tox banner exists at all. The table must show
        that single suite rather than rendering empty."""
        run = self._run(["2026-08-13T19:29:00.0Z [cassini] suite=integration"])
        assert run.suites == (model.SuiteProgress(name="integration", status=model.SuiteStatus.RUNNING),), run.suites

    def test_a_run_that_just_printed_is_not_quiet(self):
        run = self._run(["2026-08-13T19:29:30.0Z tests/unit/test_a.py .... [ 42%]"])
        assert run.quiet_for.total_seconds() == 30

    def test_a_run_that_has_printed_nothing_for_ten_minutes_says_so(self):
        run = self._run(["2026-08-13T19:20:00.0Z tests/unit/test_a.py .... [ 42%]"])
        assert run.quiet_for.total_seconds() == 600

    def test_a_run_with_no_output_at_all_has_no_quiet_time(self):
        """None, not zero. A supervisor that has not printed yet is a different
        thing from one that printed a moment ago, and rendering both as 0s is
        the sort of confident wrong number this module exists to prevent."""
        assert self._run([]).quiet_for is None

    def test_the_table_shows_the_suite_and_the_quiet_time(self):
        # rows() rather than the old build_table()-rendered text (cassini-d7tx
        # deleted the Rich renderer, dead by routing) -- STATE/QUIET are
        # exactly _phase_cell(run)/_quiet_cell(run), the same cells
        # build_table only ever formatted into a table.
        from cassini import state
        from cassini.top import rows

        runs = state.runs_from(
            self._payload(["2026-08-13T19:20:00.0Z bdd_e2e: commands[0]> pytest tests/bdd_e2e"])
        ).runs
        ordered, _hidden = rows(runs)
        row = ordered[0]
        assert "bdd_e2e" in row["STATE"].plain, row["STATE"].plain
        assert "10m" in row["QUIET"].plain, row["QUIET"].plain

    def test_an_unidentifiable_suite_is_named_honestly_not_as_the_word_testing(self):
        """A tail with no `tests/<suite>/` line and no tox banner in it —
        the exact shape a busy single pytest file produces between two of
        its own file-path lines. `run.suite` is legitimately None here; the
        DISPLAY must not paper over that by printing the literal word
        "testing" where a suite name goes — that word is this row's PHASE,
        and printing it as if it were a suite answers a question nobody
        asked while looking exactly as confident as a real answer."""
        # rows() rather than the old build_table()-rendered text (cassini-d7tx
        # deleted the Rich renderer, dead by routing) -- STATE is exactly
        # _phase_cell(run), the same cell build_table only ever formatted
        # into a table.
        from cassini import state
        from cassini.top import rows

        runs = state.runs_from(self._payload(["2026-08-13T19:29:55.0Z ................................. [ 42%]"])).runs
        run = next(iter(runs.values()))
        assert run.suite is None, "the fixture must actually exercise the no-suite-found path"

        ordered, _hidden = rows(runs)
        state_text = ordered[0]["STATE"].plain
        assert "suite unknown" in state_text, state_text
        assert " testing" not in state_text, f"the phase word leaked in as a fake suite name:\n{state_text}"

    def test_a_healthy_multi_suite_run_shows_the_suite_table_not_suite_unknown(self):
        """cassini-tw1t: `run.suite` legitimately goes None once every suite the
        tail can still name has already completed (`RunState.suite`'s own
        disqualification rule) — but `run.suites` still has the real, richer
        picture the whole time. Falling back to '(suite unknown)' here was the
        same disguise `test_an_unidentifiable_suite_...` above fixed for the
        genuinely-empty case, wearing it again for a case that is NOT empty:
        a real, healthy `tox -p` run with two suites both already reported.
        The STATE cell must show the suite table instead of pretending
        nothing is known."""
        run = self._run(
            [
                "2026-08-13T19:00:00.0Z unit: commands[0]> pytest tests/unit",
                "2026-08-13T19:00:00.1Z integration: commands[0]> pytest tests/integration",
                "2026-08-13T19:05:00.0Z unit: OK (5.00 seconds)",
                "2026-08-13T19:05:01.0Z integration: OK (5.01 seconds)",
            ]
        )
        assert run.suite is None, "fixture must exercise the genuinely-unknown-singular-suite path"
        assert [s.name for s in run.suites] == ["unit", "integration"], (
            f"fixture must exercise the non-empty `suites` table too, got {run.suites}"
        )

        from cassini import top

        cell = top._phase_cell(run)
        assert "(suite unknown)" not in cell.plain, cell.plain
        assert cell.plain == f"FULL {top.suites_text(run)}", cell.plain
        assert cell.style == "green", cell.style

    def test_a_still_running_suite_no_longer_hides_the_ones_already_decided(self):
        """cassini-xms9, live-observed: a run mid `bdd_inprocess` showed only
        'FULL bdd_inprocess' in STATE, hiding that `unit` had already FAILED
        and `integration` had already PASSED for that same run — even though
        `run.suites`/`suites_text` already had the richer picture the whole
        time. Unlike `test_a_healthy_multi_suite_run_shows_the_suite_table_
        not_suite_unknown` above (where `run.suite` was ALREADY None because
        every suite had finished), this fixture keeps one suite genuinely
        RUNNING -- so `run.suite` resolves to a single name ('bdd_inprocess')
        and the STATE cell must still show every suite, not just that one."""
        run = self._run(
            [
                "2026-08-13T19:00:00.0Z unit: commands[0]> pytest tests/unit",
                "2026-08-13T19:00:00.1Z integration: commands[0]> pytest tests/integration",
                "2026-08-13T19:05:00.0Z unit: FAIL (5.00 seconds)",
                "2026-08-13T19:05:01.0Z integration: OK (5.01 seconds)",
                "2026-08-13T19:10:00.0Z bdd_inprocess: commands[0]> pytest tests/bdd_inprocess",
            ]
        )
        assert run.suite == "bdd_inprocess", (
            f"fixture must exercise the genuinely-one-suite-still-running path, got {run.suite}"
        )
        names = [s.name for s in run.suites]
        assert names == ["unit", "integration", "bdd_inprocess"], (
            f"fixture must exercise all three suites in first-seen order, got {names}"
        )

        from cassini import top

        cell = top._phase_cell(run)
        assert cell.plain == f"FULL {top.suites_text(run)}", cell.plain
        assert "unit failed" in cell.plain, cell.plain
        assert "integration passed" in cell.plain, cell.plain
        assert "bdd_inprocess running" in cell.plain, cell.plain
        assert cell.plain != "FULL bdd_inprocess", (
            "the STATE cell must not collapse back to only the currently-running suite name"
        )
        assert cell.style == "green", cell.style

    def test_quiet_time_is_never_negative_even_when_output_lands_after_the_poll_stamp(self):
        """state.POLL_CMD samples `docker info`'s SystemTime EARLY in one ssh
        round trip and reads each container's own `docker logs --timestamps`
        — stamped by that SAME daemon clock — moments LATER in the same
        script. A container that prints in that gap gets a last_output_at
        newer than the "now" this run was measured against, and the raw
        subtraction goes negative — reported live as a QUIET column reading
        `-1h59m`, and still coloured GREEN since `quiet > TOO_QUIET` is
        False for any negative number, the one case worth an alarm reading
        as the calmest possible value."""
        run = self._run(["2026-08-13T19:30:05.0Z tests/unit/test_a.py .... [ 42%]"])  # 5s AFTER _payload's "now"
        assert run.quiet_for == timedelta(0), f"quiet_for went negative instead of clamping: {run.quiet_for}"

    def test_quiet_time_reads_unknown_rather_than_calm_when_the_clocks_disagree_by_hours(self):
        """cassini-s7tw: a box whose daemon clock reads ~2 hours ahead of true
        UTC (the CEST/UTC delta a box-side session hit live) printed
        `quiet: -1h59m` — off by almost exactly that offset, not by the
        few-hundred-millisecond poll-ordering gap `_since` legitimately
        floors to zero.

        Before this fix, the SAME floor caught both shapes: a genuine
        two-read race AND a two-hour clock disagreement both clamped to
        `timedelta(0)`, so a run silenced for two real hours displayed as the
        calmest, freshest-looking value the column has — `quiet > TOO_QUIET`
        can never be True for zero, so the one signal `status` has for
        "nobody has heard from this run in a long time" was structurally
        unable to fire. A disagreement this large must not be floored into
        looking fresh; it must read as unknown.
        """
        # 2 hours AFTER _payload's "now" (19:30:00) — far past _CLOCK_SKEW_TOLERANCE.
        run = self._run(["2026-08-13T21:29:00.0Z tests/unit/test_a.py .... [ 42%]"])
        assert run.quiet_for is None, (
            f"a two-hour clock disagreement was floored into looking calm instead of unknown: {run.quiet_for}"
        )


class TestTheStartedAtRaceDoesNotBlankTheClock:
    """cassini-03k.29: ELAPSED showed `-` beside STATE=testing for one poll.

    Docker reports `0001-01-01T00:00:00Z` for a container that has been created
    but not yet started, and a poll can land in that window. The work container
    became the principal by role and then had no clock to offer, so a run that
    had been going for minutes rendered as having no duration at all.

    A container with no clock cannot be the container whose clock the run
    follows. That is the fix, and it is a definition rather than a special case.
    """

    def _obs(self, *, role: str, started: str, service: str = ""):
        lbls = {
            "cassini.owner": "cassini",
            "cassini.wid": "sa-a1",
            "cassini.worktree": "salesagent-a1",
            "cassini.role": role,
            "cassini.run-id": "r1",
        }
        if service:
            lbls["com.docker.compose.service"] = service
        return Observation({"State": {"Running": True, "StartedAt": started}, "Config": {"Labels": lbls}})

    def _state(self, *obs):
        return RunState(observed_at=daemon_at("2026-08-13T12:05:00.000000000Z"), containers=tuple(obs))

    def test_a_work_container_mid_creation_does_not_blank_elapsed(self):
        st = self._state(
            self._obs(role="sidecar", started="2026-08-13T12:00:00Z", service="postgres"),
            self._obs(role="slice", started="0001-01-01T00:00:00Z", service="tests"),
        )
        assert st.elapsed == timedelta(minutes=5)

    def test_once_it_has_a_clock_the_work_container_wins_again(self):
        """The skip must be about the missing clock, not a demotion of work."""
        st = self._state(
            self._obs(role="sidecar", started="2026-08-13T11:00:00Z", service="postgres"),
            self._obs(role="slice", started="2026-08-13T12:04:00Z", service="tests"),
        )
        assert st.elapsed == timedelta(minutes=1)


class TestAnUnhealthyStackIsNotAHealthyRun:
    """cassini-03k.33, split out of the audit.log crash.

    That bug's mechanism is fixed; this is the part that recurs whenever the
    stack fails to come up for ANY other reason. Observed: ten containers up,
    proxy and tls-proxy unhealthy downstream of a server that died at import,
    the supervisor healthy, and cassini top reading `testing`. The reporter
    found it by reading container logs.

    Docker already knows — compose declares healthchecks and .State.Health is on
    the same inspect the poll runs. It was simply not asked for.
    """

    def _payload(self, health: str) -> str:
        import json

        def row(cid, service, hp):
            lbls = {
                "com.docker.compose.project.working_dir": "/srv/sa-runs/sa-a1",
                "com.docker.compose.service": service,
            }
            return f"{cid}\ttrue\t2026-08-13T19:00:00Z\t0\t{json.dumps(lbls)}\t{hp}"

        # A live supervisor, because the live table now shows what is HAPPENING
        # and a stack with no owner is residue. These tests are about the
        # unhealthy CELL, not about the filter.
        sup = (
            f"{'s' * 12}\ttrue\t2026-08-13T19:00:00Z\t0\t"
            '{"cassini.owner":"cassini","cassini.wid":"sa-a1","cassini.worktree":"sa-a1",'
            '"cassini.role":"supervisor","cassini.run-id":"r1"}\t\t0001-01-01T00:00:00Z'
        )
        rows = "\n".join([sup, row("a" * 12, "tests", "healthy"), row("b" * 12, "adcp-server", health)])
        return f"2026-08-13T19:30:00Z\n---\n{rows}\n---STATS---\n\n---LOGS---\n"

    def _run(self, health):
        from cassini import state

        return next(iter(state.runs_from(self._payload(health)).runs.values()))

    # cassini-qay.3. The healthy / unhealthy / no-healthcheck / rendered-cell
    # cases migrated to tests/test_scenario_top.py, which asks a real daemon:
    #   healthy stack reports nothing  -> test_the_live_run_says_which_run…
    #   an unhealthy container is named-> test_an_unhealthy_stack_names_one_service…
    #   no healthcheck is not a failure-> test_the_live_run_says_which_run… (every
    #                                     world container declares none)
    #   the display says so            -> the same test, on the STATE cell itself
    # All four verified red under mutation (`unhealthy` forced to (), and
    # `health == "unhealthy"` widened to `!= "healthy"`).
    #
    # `starting` STAYS. It is docker's healthcheck grace period, and
    # worlds._settle deliberately waits until every world container has been
    # JUDGED — a world caught mid-`starting` would be a flake generator, so no
    # scenario test can ever hold this state.
    def test_a_container_still_starting_is_not_yet_a_failure(self):
        """`starting` is the healthcheck's grace period. Calling it a failure
        would make every run red for its first minute, and an alarm that is
        always on is the same as no alarm."""
        assert self._run("starting").unhealthy == ()


class TestOnlyADeclaredServiceSpeaksForTheRun:
    """cassini-qay.6. Which failing services are the RUN's state, and which are noise.

    Owner, verbatim: "unhealthy SCP server or something, it actually means that
    it is actively consuming the resources and maybe the health check of the
    container is a little bit too aggressive. but it says nothing about what
    state is the run in." Twice in one day a PASSING run was displayed as an
    alarm because of one such container, and the second time the owner had
    already told an agent to use it again.

    The remedy is not to stop reporting health — the class above is the case
    where reporting it is the single most useful thing on the screen. It is
    that the REPO declares which services carry its runs, and that declaration
    rides the supervisor's own labels.

    The scenario suite covers the two ends of this from real containers: an
    undeclared run stays loud (worlds.UNHEALTHY_BUT_WORKING) and an ancillary
    failure is demoted (worlds.UNHEALTHY_SIDECAR_ON_A_WORKING_RUN). The middle
    — DECLARED and genuinely failing — has no world, because building one means
    a fourth healthcheck to wait out for a fact this decides on its own.
    """

    def _run(self, *, declared: tuple[str, ...], failing: tuple[str, ...]) -> RunState:
        import json

        from cassini import state

        # Through labels.build(), never a hand-typed label dict: the encoding of
        # a multi-valued label is the production builder's business, and a
        # fixture that spelled it out would go on passing the day it changed.
        sup = labels.build(
            role=labels.Role.SUPERVISOR,
            wid="sa-a1",
            worktree="sa-a1",
            run_id="r1",
            required_services=declared,
        )
        rows = [f"{'s' * 12}\ttrue\t2026-08-13T19:00:00Z\t0\t{json.dumps(sup)}\t\t0001-01-01T00:00:00Z"]
        for i, service in enumerate(("adcp-server", "server-gw0", "creative-agent")):
            lbl = {
                "com.docker.compose.project.working_dir": "/srv/sa-runs/sa-a1",
                "com.docker.compose.service": service,
            }
            health = "unhealthy" if service in failing else "healthy"
            rows.append(f"{str(i) * 12}\ttrue\t2026-08-13T19:00:00Z\t0\t{json.dumps(lbl)}\t{health}")
        payload = "2026-08-13T19:30:00Z\n---\n" + "\n".join(rows) + "\n---STATS---\n\n---LOGS---\n"
        return next(r for r in state.runs_from(payload).runs.values() if r.wid == "sa-a1")

    def test_a_declared_service_failing_is_the_runs_state(self):
        """The 50-minute diagnosis: a server dead at import while 2,086 tests
        were graded against it, and nothing in cassini named the container."""
        run = self._run(declared=("adcp-server", "server"), failing=("adcp-server",))
        assert tuple(u.service for u in run.unhealthy_required) == ("adcp-server",)

    def test_an_undeclared_service_failing_is_not(self):
        """The reported defect. `creative-agent` is running, busy, and nobody
        said the run depends on it."""
        run = self._run(declared=("adcp-server", "server"), failing=("creative-agent",))
        assert run.unhealthy_required == ()

    def test_the_declaration_is_prefix_matched(self):
        """The box runs `server-gw0` … `server-gw7` beside `server`, which is
        why _PROVISIONING_PREFIXES matches by prefix too. An exact-match set
        would quietly call every fast-bdd-path instance ancillary."""
        run = self._run(declared=("server",), failing=("server-gw0",))
        assert tuple(u.service for u in run.unhealthy_required) == ("server-gw0",)

    def test_a_run_that_declared_nothing_keeps_every_failure_loud(self):
        """Absence of a declaration is not a statement that nothing matters.
        Every run that predates this label is in that state, and so is every
        repo whose profile declares none — they must behave exactly as before."""
        run = self._run(declared=(), failing=("adcp-server", "creative-agent"))
        assert tuple(u.service for u in run.unhealthy_required) == run.unhealthy == ("adcp-server", "creative-agent")

    def test_the_data_keeps_every_failing_service_either_way(self):
        """`unhealthy` is unchanged, because removing a fact from the VIEW is a
        display decision and not a data one. `--once` carries the full list."""
        run = self._run(declared=("adcp-server",), failing=("adcp-server", "creative-agent"))
        assert run.unhealthy == ("adcp-server", "creative-agent")
        assert run.required_services == ("adcp-server",)

    def test_the_state_cell_names_the_phase_when_only_a_sidecar_is_failing(self):
        """The whole point, at the cell the owner was looking at."""
        from cassini.top import _phase_cell

        loud = _phase_cell(self._run(declared=("adcp-server",), failing=("adcp-server",)))
        assert loud.plain == "⚠ UNHEALTHY adcp-server"

        # The PHASE, which is what the cell is for. This stack has no `tests`
        # service up yet, so `provisioning…` is the honest answer — the same
        # word the reported case showed while its server was actually dead.
        # The difference is that here the declared services are passing, so it
        # is true AND the most that can be said.
        quiet = _phase_cell(self._run(declared=("adcp-server",), failing=("creative-agent",)))
        assert "UNHEALTHY" not in quiet.plain, quiet.plain
        assert (quiet.plain, quiet.style) == ("provisioning…", "dim")


class TestNoDisplayDeciderReadsTheRawHealthVerdict:
    """The structural pin for cassini-qay.6, so the fix cannot be undone by hand.

    Behaviour tests catch the deciders that exist. This catches the next one:
    `run.unhealthy` is the DATA — every failing container, kept for `--once` —
    and a display decider that reaches for it is the reported defect returning
    under a different name. There is exactly one legitimate reader of the raw
    tuple in the view layer, and it is the machine-readable form.

    Named rather than counted: an allowlist that says WHICH function and WHY is
    the difference between a guard and a number nobody may change.
    """

    # The functions that decide what a human sees. as_json is deliberately not
    # here: it is a serialiser, and the bead's own words are that removing the
    # field from the view is a display decision, not a data one. build_table
    # is gone too (cassini-d7tx): dead by routing, deleted along with its own
    # Rich Live loop -- rows() is the one decider left that a renderer reads.
    DECIDERS = ("_phase_cell", "_worth_a_row", "_visible", "rows")

    @pytest.mark.parametrize("name", DECIDERS)
    def test_it_asks_which_services_were_declared(self, name):
        import inspect
        import re

        from cassini import top

        src = inspect.getsource(getattr(top, name))
        # `.unhealthy` NOT followed by `_required`. The negative lookahead is
        # the whole assertion: the split is invisible to a substring check,
        # which is how a "fix" that changed one call site and left another
        # would read as green.
        bare = re.findall(r"\.unhealthy\b(?!_required)", src)
        assert not bare, (
            f"top.{name} reads the raw health verdict {bare}. Docker's healthcheck answers "
            f"'is this process responsive', not 'what is this run doing' — a busy sidecar "
            f"failing an aggressive probe turned a PASSING run into an alarm twice in one day "
            f"(cassini-qay.6). Ask run.unhealthy_required, which is the same value for a run "
            f"whose repo declared nothing."
        )


class TestWhichServicesMeanTheStackIsComingUp:
    """cassini-os0. `_PROVISIONING_PREFIXES` was salesagent's roster, for everyone.

    Seven service names — adcp-server, server, proxy, tls-proxy, creative-agent,
    creative-pg, postgres — compiled into model.py and prefix-matched against
    every container cassini sees. For salesagent it does what it says. For any
    other repo it matches nothing, so a stack that is coming up produces no
    PROVISIONING phase and no clock: the run reads as an idle workspace while it
    boots, which is the exact disappearance the tuple exists to prevent.

    One of the nine salesagent facts `cassini/profile.py`'s docstring exists to
    end, and it moves onto the channel cassini-qay.6 built for
    `required-services`: declared in the profile, stamped on the supervisor,
    read back off the run. A SECOND roster rather than a second reading of that
    one, because the two have opposite failure modes — over-declaring
    `required_services` fires a false alarm, under-declaring this one hides a
    run — and salesagent's own two answers differ.

    The scenario suite covers this from real containers at the display
    (worlds.A_SECOND_REPOS_STACK, an exited supervisor over a live foreign
    stack, which is the only shape that reaches Phase.IDLE with containers
    running). What has no world is the LIVE-supervisor half — where the phase
    moves from BUILDING rather than IDLE — and the negative cases, so they are
    here.
    """

    def _run(self, *, declared: tuple[str, ...], services: tuple[str, ...]) -> RunState:
        import json

        from cassini import state

        # Through labels.build() and state.runs_from().runs, never a hand-typed
        # label dict: the encoding of a multi-valued label is the production
        # builder's business, and a fixture that spelled it out would go on
        # passing the day it changed.
        sup = labels.build(
            role=labels.Role.SUPERVISOR,
            wid="sa-b2",
            worktree="sa-b2",
            run_id="r1",
            provisioning_services=declared,
        )
        rows = [f"{'s' * 12}\ttrue\t2026-08-13T19:00:00Z\t0\t{json.dumps(sup)}\t\t0001-01-01T00:00:00Z"]
        for i, service in enumerate(services):
            lbl = {
                "com.docker.compose.project.working_dir": "/srv/sa-runs/sa-b2",
                "com.docker.compose.service": service,
            }
            rows.append(f"{chr(ord('a') + i) * 12}\ttrue\t2026-08-13T19:00:00Z\t0\t{json.dumps(lbl)}\thealthy")
        payload = "2026-08-13T19:30:00Z\n---\n" + "\n".join(rows) + "\n---LOGS---\n"
        return next(r for r in state.runs_from(payload).runs.values() if r.wid == "sa-b2")

    def test_a_second_repos_declared_stack_is_coming_up(self):
        """The defect. `api` is in no tuple cassini ships, and the run that is
        bringing it up read as a supervisor with nothing under it."""
        run = self._run(declared=("api", "redis", "worker"), services=("api",))
        assert run.provisioning_services == ("api", "redis", "worker")
        assert run.phase is Phase.PROVISIONING

    def test_without_the_declaration_the_same_stack_is_invisible(self):
        """The SAME containers, the only difference being that nobody said.
        This is what every repo but salesagent got, and what the fallback
        cannot fix for them — it can only be honest about not knowing."""
        run = self._run(declared=(), services=("api",))
        assert run.phase is not Phase.PROVISIONING

    def test_the_declaration_is_prefix_matched(self):
        """For the reason the tuple always was: the box runs `server-gw0` …
        `server-gw7` beside `server`, and a repo that scales a service the same
        way must not have every instance dropped."""
        run = self._run(declared=("api",), services=("api-2",))
        assert run.phase is Phase.PROVISIONING

    def test_a_run_that_declared_nothing_keeps_the_shipped_roster(self):
        """Absence of a declaration is not a statement that no service means
        anything. Every run created before this label exists in that state, as
        does every repo with no profile, and they must read exactly as before."""
        run = self._run(declared=(), services=("adcp-server",))
        assert run.phase is Phase.PROVISIONING

    def test_a_declaration_REPLACES_the_shipped_roster(self):
        """A repo that has spoken is judged by its own words alone. Falling back
        as well would mean another repo's `postgres` is read through
        salesagent's list — the very confusion of one repo's facts for another's
        that this bead is about."""
        run = self._run(declared=("api",), services=("postgres",))
        assert run.phase is not Phase.PROVISIONING

    def test_the_declared_stack_gives_the_run_its_clock(self):
        """`_principal` reads the same predicate, so an unnameable stack left
        the run with no ELAPSED at all — a second symptom of one cause."""
        run = self._run(declared=("api",), services=("api",))
        assert run.elapsed == timedelta(minutes=30)

    def test_the_move_took_nothing_away_from_salesagent(self):
        """The tuple stays as the fallback AND salesagent now declares it, so
        the repo it was written for is unaffected by the move. Containment
        rather than equality: the profile may grow a service without the
        fallback having to, but it may not silently lose one."""
        import cassini.model as model_mod
        from cassini import profile

        shipped = next(p for p in profile.shipped() if p.name == "salesagent")
        missing = [s for s in model_mod._PROVISIONING_PREFIXES if s not in shipped.provisioning_services]
        assert not missing, (
            f"salesagent's profile no longer declares {missing}, which model._PROVISIONING_PREFIXES "
            f"still names. Moving the roster to the profile must not narrow it for the one repo it "
            f"was written for (cassini-os0)."
        )


class TestTheRunHistoryIsTheBoxsOwnRecord:
    """cassini-fy6: who, what, when, how long.

    No new store. A supervisor's life EQUALS a run and Docker keeps its labels,
    StartedAt, FinishedAt and ExitCode after it exits — so history is the same
    poll, read for finished runs instead of live ones. A separate ledger would
    be a second source of truth about runs, which is the disease this epic is
    named after.
    """

    def _payload(self, *, running: bool, exit_code: str = "1") -> str:
        import json

        lbls = {
            "cassini.owner": "cassini",
            "cassini.wid": "sa-a1",
            "cassini.worktree": "salesagent-a1",
            "cassini.branch": "feat/x",
            "cassini.role": "supervisor",
            "cassini.run-id": "abc123def456",
            "cassini.kind": "run",
            "cassini.by": "maintainer",
        }
        row = "\t".join(
            [
                "a" * 12,
                str(running).lower(),
                "2026-08-13T19:00:00Z",
                exit_code,
                json.dumps(lbls),
                "",
                "2026-08-13T19:24:00Z" if not running else "0001-01-01T00:00:00Z",
            ]
        )
        return f"2026-08-13T19:30:00Z\n---\n{row}\n---STATS---\n\n---LOGS---\n"

    def _run(self, **kw):
        from cassini import state

        return next(iter(state.runs_from(self._payload(**kw)).runs.values()))

    def test_who_launched_it(self):
        assert self._run(running=False).by == "maintainer"

    def test_how_long_it_took(self):
        assert self._run(running=False).duration == timedelta(minutes=24)

    def test_what_it_exited_with(self):
        assert self._run(running=False).exit_code == 1

    def test_a_running_run_has_no_duration_yet(self):
        """None, not a number counted to now. `elapsed` answers that question
        and this one is about a finished run."""
        assert self._run(running=True).duration is None
        assert self._run(running=True).exit_code is None

    def test_the_history_table_shows_a_finished_run(self):
        from rich.console import Console

        from cassini import state
        from cassini.top import history_table

        c = Console(width=200, record=True)
        c.print(history_table(state.runs_from(self._payload(running=False)).runs))
        out = c.export_text()
        for expected in ("abc123de", "salesagent-a1", "feat/x", "maintainer", "24m", "1"):
            assert expected in out, f"{expected!r} missing from\n{out}"

    def test_a_running_run_is_not_history(self):
        from rich.console import Console

        from cassini import state
        from cassini.top import history_table

        c = Console(width=200, record=True)
        c.print(history_table(state.runs_from(self._payload(running=True)).runs))
        assert "abc123de" not in c.export_text()


class TestASliceNamesItsSuiteWithoutBeingGuessedAt:
    """The live slice rendered `SLICE testing`, not `SLICE unit`.

    The suite is read from the run's output, and that works for a full run
    because tox announces every env it enters. A slice runs pytest directly:
    there is no banner, and until the first test path is printed there is
    nothing to read. So the display fell back to the generic word for the whole
    startup window — which for an 8-second slice is most of its life.

    The supervisor knows the suite; it was passed one. So it SAYS so, in a line
    of our own rather than one borrowed from tox's output format. A fact we
    print is not a fact we parse out of someone else's prose.
    """

    def _run(self, log_line: str):
        import json

        from cassini import state

        lbls = {
            "cassini.owner": "cassini",
            "cassini.wid": "sa-a1",
            "cassini.worktree": "salesagent-a1",
            "cassini.role": "supervisor",
            "cassini.run-id": "r1",
            "cassini.kind": "test",
        }
        row = f"{'a' * 12}\ttrue\t2026-08-13T19:00:00Z\t0\t{json.dumps(lbls)}\t\t"
        payload = (
            f"2026-08-13T19:30:00Z\n---\n{row}\n---STATS---\n\n---LOGS---\n"
            + "=="
            + "a" * 12
            + f"\n2026-08-13T19:00:01.0Z {log_line}"
        )
        return next(iter(state.runs_from(payload).runs.values()))

    def test_the_supervisors_own_announcement_names_the_suite(self):
        assert self._run("[cassini] suite=unit").suite == "unit"

    def test_it_wins_over_nothing_at_all(self):
        assert self._run("[supervisor] slot 0 acquired for sa-a1").suite is None

    def test_the_supervisor_prints_it(self):
        """Wired, not merely parseable. The regression this whole session keeps
        finding is a producer with no consumer or a consumer with no producer."""
        import inspect

        from cassini import slices

        assert "[cassini] suite=" in inspect.getsource(slices.run_slice_supervised)


class TestTheAnswerSurvivesANarrowTerminal:
    """`cassini top --history` in a real 120-column terminal rendered RUN, KIND,
    BY, TOOK and EXIT as empty columns — every value that answers the question
    squeezed out by a long branch name.

    Every column was no_wrap, so rich had to steal width from somewhere, and it
    took it from the short columns. The branch was made untruncatable
    deliberately (cassini-6r9: the 28-char cut removed exactly the character
    that distinguishes fix/ from feat/), and that stays true — a WRAPPED branch
    is still the whole branch. It is the one column that can afford to wrap,
    because it is the only one long enough to have somewhere to wrap to.
    """

    def _live_rows(self):
        """A RUNNING run. The live table now shows what is HAPPENING rather than
        what merely exists, so a finished row is counted in the caption instead
        of listed — and this test's property is about column widths, which needs
        a row to assert on."""
        import json

        from cassini import state

        lbls = {
            "cassini.owner": "cassini",
            "cassini.wid": "sa-a1",
            "cassini.worktree": "salesagent-a1-uc004",
            "cassini.branch": "fix/1900-grade-adcp-envelope-status-requiredness",
            "cassini.role": "supervisor",
            "cassini.run-id": "abc123def456",
            "cassini.kind": "test",
            "cassini.by": "maintainer",
        }
        row = "\t".join(["a" * 12, "true", "2026-08-13T19:00:00Z", "0", json.dumps(lbls), "", "0001-01-01T00:00:00Z"])
        return state.runs_from(f"2026-08-13T19:30:00Z\n---\n{row}\n---STATS---\n\n---LOGS---\n").runs

    def _rows(self):
        import json

        from cassini import state

        lbls = {
            "cassini.owner": "cassini",
            "cassini.wid": "sa-a1",
            "cassini.worktree": "salesagent-a1-uc004",
            "cassini.branch": "fix/1900-grade-adcp-envelope-status-requiredness-for-real-transports",
            "cassini.role": "supervisor",
            "cassini.run-id": "abc123def456",
            "cassini.kind": "test",
            "cassini.by": "maintainer",
        }
        row = "\t".join(["a" * 12, "false", "2026-08-13T19:00:00Z", "3", json.dumps(lbls), "", "2026-08-13T19:24:00Z"])
        return state.runs_from(f"2026-08-13T19:30:00Z\n---\n{row}\n---STATS---\n\n---LOGS---\n").runs

    def _render(self, table, width):
        from rich.console import Console

        c = Console(width=width, record=True)
        c.print(table)
        return c.export_text()

    def test_history_keeps_who_and_what_it_exited_with(self):
        from cassini.top import history_table

        out = self._render(history_table(self._rows()), 120)
        assert "maintainer" in out, out
        assert "24m" in out, out
        assert "abc123de" in out, out

    def test_the_whole_branch_is_still_there(self):
        """Wrapped, not cut. Every character survives — which is what
        cassini-6r9 actually asked for."""
        from cassini.top import history_table

        out = self._render(history_table(self._rows()), 120)
        # Rejoined COLUMN-wise, not row-wise. A folded cell continues on the next
        # terminal line, where the other columns are blank, so the row's own text
        # sits between the two halves and no flattening of the whole row puts
        # them back together. Two earlier versions of this assertion failed
        # against correct output for exactly that reason, and a third asserted on
        # the trailing token whole, which held only while the fold happened to
        # fall outside it: widening RUN to the shown run key (cassini-c7vj) moved
        # the fold into "transports". Reading the BRANCH column's own segment of
        # every body line, in order, is independent of where the fold falls.
        assert "…" not in out, out
        body = [line.split("│") for line in out.splitlines() if line.startswith("│")]
        branch = "".join(cells[3].strip() for cells in body)
        assert branch == "fix/1900-grade-adcp-envelope-status-requiredness-for-real-transports", out

    def test_the_live_table_keeps_its_numbers_too(self):
        """Fixture updated to a RUNNING supervisor: the live table now shows
        what is happening rather than what merely exists, so a finished run is
        counted in the caption instead of listed.

        rows() rather than the old build_table()-rendered text (cassini-d7tx
        deleted the Rich renderer, dead by routing): unlike history_table
        above, the live columns are no_wrap and never squeezed by `_fit`, so
        there was never a narrow-terminal property here beyond rows() itself
        carrying the run-id and worktree through untouched."""
        from cassini.top import rows

        ordered, _hidden = rows(self._live_rows())
        row = ordered[0]
        assert "abc123de" in row["RUN"], row
        assert row["WORKTREE"] == "salesagent-a1-uc004", row


class TestStatusAsksTheRunWhereItRan:
    """cassini-03k.37, the reader half.

    `cassini test` writes its manifest to /srv/sa-tests/<wid>; `cassini status`
    read /srv/sa-runs/<wid> and reported a full run from hours earlier as the
    current answer. Observed live: a slice finished at 17:55 and status printed
    a 12:01 run's suite totals and exit code, with nothing marking the
    difference.

    The run itself knows. Asking it beats reconstructing the path from the kind,
    which would put the same fact in a third place.
    """

    def _runs(self, workdir: str, *, started: str):
        import json

        from cassini import state

        lbls = {
            "cassini.owner": "cassini",
            "cassini.wid": "sa-a1",
            "cassini.worktree": "salesagent-a1",
            "cassini.role": "supervisor",
            "cassini.run-id": "r" + started[:2],
            "cassini.kind": "test",
            "cassini.workdir": workdir,
        }
        cid = "a" + started[:2] + "b" * 9
        row = f"{cid}\tfalse\t2026-08-13T{started}Z\t0\t{json.dumps(lbls)}\t\t2026-08-13T19:20:00Z"
        return state.runs_from(f"2026-08-13T19:30:00Z\n---\n{row}\n---STATS---\n\n---LOGS---\n").runs

    def test_a_run_reports_its_own_directory(self):
        run = next(iter(self._runs("/srv/sa-tests/sa-a1", started="17:55:00").values()))
        assert run.workdir == "/srv/sa-tests/sa-a1"

    def test_a_run_without_the_label_reports_nothing_rather_than_guessing(self):
        """Runs that predate the label exist on the box right now. A guessed
        path is what produced the wrong answer in the first place."""
        import json

        from cassini import state

        lbls = {
            "cassini.owner": "cassini",
            "cassini.wid": "sa-a1",
            "cassini.worktree": "salesagent-a1",
            "cassini.role": "supervisor",
            "cassini.run-id": "old",
        }
        row = f"{'c' * 12}\tfalse\t2026-08-13T12:01:00Z\t1\t{json.dumps(lbls)}\t\t2026-08-13T12:40:00Z"
        runs = state.runs_from(f"2026-08-13T19:30:00Z\n---\n{row}\n---STATS---\n\n---LOGS---\n").runs
        assert next(iter(runs.values())).workdir is None

    # cassini-qay.3: the WHICH-RUN half migrated. `latest_of` picking the recent
    # run is now tests/test_scenario_status.py::
    # test_status_reports_this_run_and_not_the_previous_one, over two real
    # supervisors in one worktree — verified red by inverting latest_of's max to
    # a min. The workdir half stays: `capture._ours` builds worlds through
    # labels.build() without a `cassini.workdir`, so no world carries the label
    # whose presence and ABSENCE these two assert on.
    def test_an_unknown_worktree_has_no_directory(self):
        from cassini import main

        assert main.latest_of(self._runs("/srv/sa-tests/sa-a1", started="17:55:00"), "sa-other") is None


class TestTotalsThatPredateTheRunSaySo:
    """cassini-03k.38: status reports THIS run in its header and then prints
    per-suite totals from whatever report JSON is in the directory.

    A slice runs pytest directly and writes no test-results/innet_* directory at
    all, so the totals underneath belong to some earlier run in the same tree.
    The numbers are real; they are simply not this run's. The header says
    exit=5 and the table below it says 6199 passed, and nothing connects or
    separates them.

    Not solved by hiding them — an older report is often exactly what someone
    wants after a slice. Solved by saying which run they came from, which means
    comparing when they were written against when this run started.
    """

    def test_a_report_older_than_the_run_is_stale(self):
        from datetime import datetime, timezone

        from cassini import results

        started = datetime(2026, 8, 13, 17, 55, tzinfo=timezone.utc)
        assert results.stamp_time("test-results/innet_130826_1201") < started

    def test_a_report_written_during_the_run_is_not(self):
        from datetime import datetime, timezone

        from cassini import results

        started = datetime(2026, 8, 13, 12, 0, tzinfo=timezone.utc)
        assert results.stamp_time("test-results/innet_130826_1201") > started

    def test_an_unparseable_name_has_no_time(self):
        """Reports from before the convention, and anything hand-made. None,
        so the caller stays quiet rather than calling them stale on a guess."""
        from cassini import results

        assert results.stamp_time("test-results/whatever") is None

    def test_the_day_first_name_is_read_in_the_right_order(self):
        """innet_DDMMYY_HHMM — day first, because that reads well in a listing.
        Parsing it as YYMMDD is how a year-old result set once got served as the
        newest (cassini-03k.9)."""
        from cassini import results

        assert results.stamp_time("innet_310126_0900").month == 1
        assert results.stamp_time("innet_310126_0900").day == 31


class TestANarrowTerminalDropsColumnsItChooses:
    """cassini-03k.35: below about 100 columns BRANCH went to zero width and
    vanished, because it was the only flexible column and rich takes all the
    shrinkage from those.

    The previous fix stopped short deliberately and said so: a min_width rich
    ignores is a guarantee the code does not provide. The actual fix is that the
    table has to know how wide the terminal is and DECIDE what to drop, in a
    stated order, rather than hoping the allocator is kind.

    What must never be dropped is the identity and the verdict — which run, and
    what it exited with. A row you cannot act on is worse than a narrow one.
    """

    def _rows(self):
        import json

        from cassini import state

        lbls = {
            "cassini.owner": "cassini",
            "cassini.wid": "sa-a1",
            "cassini.worktree": "salesagent-a1-uc004",
            "cassini.branch": "fix/1900-grade-adcp-envelope-status-requiredness",
            "cassini.role": "supervisor",
            "cassini.run-id": "abc123def456",
            "cassini.kind": "test",
            "cassini.by": "maintainer",
        }
        row = "\t".join(["a" * 12, "false", "2026-08-13T19:00:00Z", "3", json.dumps(lbls), "", "2026-08-13T19:24:00Z"])
        return state.runs_from(f"2026-08-13T19:30:00Z\n---\n{row}\n---STATS---\n\n---LOGS---\n").runs

    def _render(self, width):
        from rich.console import Console

        from cassini.top import history_table

        c = Console(width=width, record=True)
        c.print(history_table(self._rows(), width=width))
        return c.export_text()

    def test_at_eighty_columns_the_branch_is_still_readable(self):
        out = self._render(80)
        assert "fix/1900" in out, out

    def test_at_eighty_columns_the_exit_code_survives(self):
        """The verdict. Dropping this to keep a name would be the wrong trade."""
        out = self._render(80)
        assert "EXIT" in out, out

    def test_at_eighty_columns_the_run_is_still_identifiable(self):
        assert "abc123de" in self._render(80)

    def test_a_wide_terminal_still_shows_everything(self):
        out = self._render(200)
        for header in ("RUN", "WORKTREE", "BRANCH", "KIND", "BY", "FINISHED", "TOOK", "EXIT"):
            assert header in out, f"{header} missing at 200 columns"

    def test_nothing_is_dropped_silently(self):
        """A monitor that quietly omits a column teaches the reader that the
        column does not exist. Same reason the live table counts the runs it
        hides."""
        out = self._render(80)
        assert "fewer columns" in out, out


class TestTheDisplayDecidesBeforeItRenders:
    """cassini-03k.41 wanted the rendering harness replaced with textual, and
    said state.py/model.py stay untouched. Between those two sat the part the
    ticket did not mention: the DECISIONS.

    Which run wins a worktree's row, what its state cell says, whether the
    supervisor invariant holds — used to happen inside build_table, interleaved
    with rich.Table calls, and every test of it asserted rendered TEXT. Swap
    the framework and all of those break at once, which is precisely where the
    six things this display was rebuilt for today would quietly regress.

    So the decision is a pure function over RunStates (rows()) that returns
    DATA, and rendering is what consumes it. stats_app.py's textual renderer is
    now the one live consumer -- build_table, the rich.Table one, is deleted
    (cassini-d7tx: dead by routing, main.py never reaches it except via
    --once/--history, neither of which called it) -- and these assertions
    survive either renderer because they never depended on one.
    """

    def _payload(self, *rows: str) -> str:
        return "2026-08-13T19:30:00Z\n---\n" + "\n".join(rows) + "\n---STATS---\n\n---LOGS---\n"

    def _row(self, cid: str, *, run: str, running: bool = True, started: str = "19:00:00") -> str:
        import json

        return "\t".join(
            [
                cid,
                str(running).lower(),
                f"2026-08-13T{started}Z",
                "0",
                json.dumps(
                    {
                        "cassini.owner": "cassini",
                        "cassini.wid": "sa-a1",
                        "cassini.worktree": "salesagent-a1",
                        "cassini.branch": "feat/x",
                        "cassini.role": "supervisor",
                        "cassini.run-id": run,
                        "cassini.kind": "test",
                        "cassini.by": "maintainer",
                    }
                ),
                "",
                "0001-01-01T00:00:00Z",
            ]
        )

    def _rows(self, *raw):
        from cassini import state, top

        return top.rows(state.runs_from(self._payload(*raw)).runs)

    # cassini-qay.3. `test_a_row_is_data_a_renderer_can_consume` and
    # `test_the_cells_carry_their_own_styling_decision` migrated to
    # tests/test_scenario_top.py::test_the_live_run_says_which_run_in_which_worktree_on_which_branch,
    # which asserts the same four cells plus their styles over a real container —
    # verified red by un-shortening RUN and by stripping the SUP cell's style.
    #
    # `test_one_worktree_still_gets_one_row` stays: the per-worktree COLLAPSE,
    # and deleting `_visible`'s collapse outright leaves every scenario test
    # green (see TestOneWorktreeGetsOneRow for why no world can reach it).
    #
    # `test_the_renderer_consumes_exactly_this` (a wiring assertion --
    # "rows(" appears in build_table's own source) is gone along with
    # build_table itself (cassini-d7tx: dead by routing). Its concern --
    # "wired, not merely available" -- is now the widened
    # test_every_constant_has_a_reader.py's job: a `rows` that stopped having
    # any real caller anywhere in cassini/ would show up there as a
    # zero-reader function, the same way this ticket's own four target
    # symbols did.
    def test_one_worktree_still_gets_one_row(self):
        """The flicker fix (cassini-03k.31), asserted on the decision rather
        than on rendered characters."""
        shown, hidden = self._rows(
            self._row("a" * 12, run="old1", running=False, started="10:00:00"),
            self._row("b" * 12, run="new2", started="19:00:00"),
        )
        assert len(shown) == 1
        assert shown[0]["RUN"] == f"sa-a1:{'new2'[:8]}", "RUN is wid:run_id (cassini-qf6)"
        assert hidden == 1


class TestTheMachineReadableFormIsAContract:
    """`cassini top --once` is consumed by scripts and agents, and NOTHING
    pinned its shape — as_json had zero tests.

    That matters now rather than in general: cassini-03k.41's acceptance is
    "the live view is a textual app; --once's JSON output is unchanged — machine
    consumers see no difference". A rewrite is about to be made against a
    contract with no test behind it, and the failure mode of breaking it is
    silent: a consumer reads None where a value used to be, or KeyErrors in
    somebody else's script.

    Pinned as KEYS and TYPES rather than a golden blob. The values move every
    poll — ts, elapsed, load — so a byte-comparison would be rewritten on every
    change and stop meaning anything; the shape is what consumers depend on.
    """

    def _json(self):
        import json

        from cassini import state
        from cassini.top import HostStats, as_json

        lbls = {
            "cassini.owner": "cassini",
            "cassini.wid": "sa-a1",
            "cassini.worktree": "salesagent-a1",
            "cassini.branch": "feat/x",
            "cassini.role": "supervisor",
            "cassini.run-id": "abc123def456",
            "cassini.kind": "test",
        }
        row = f"{'a' * 12}\ttrue\t2026-08-13T19:00:00Z\t0\t{json.dumps(lbls)}\t\t0001-01-01T00:00:00Z"
        runs = state.runs_from(f"2026-08-13T19:30:00Z\n---\n{row}\n---STATS---\n\n---LOGS---\n").runs
        host = HostStats(cores=16, load1=1.5, load5=1.0, mem_total_gb=86.0, mem_used_gb=7.0, psi_cpu=0.0)
        return json.loads(as_json(host, _poll_status(runs)))

    def test_the_top_level_keys(self):
        # "error" added cassini-7at: None on a genuine poll, a message when
        # host is the _UNREACHABLE_HOST sentinel — additive, existing keys
        # unchanged, so a consumer written against yesterday's output still
        # works (it just never sees a key it doesn't check for).
        # "reachable"/"poll_complete"/"claimed" added cassini-n782, and ADDITIVE
        # for the same reason "error" was: every key above keeps its name and
        # type, so a consumer written against yesterday's output still works.
        # They exist because `error` alone could not carry the fact -- it means
        # BOX/ssh reachability, and `{"error": null, "runs": []}` was
        # byte-identical between an unreachable DAEMON and an idle box.
        #
        # cassini-ao30: "claimed" renamed to "container_census" -- the old name
        # invited misreading as slot/core capacity rather than the container
        # census count it always was (see top.capacity_error's own docstring).
        # This is the one deliberate exception to the additive-only rule above:
        # the old name was actively causing wrong scheduling decisions in the
        # field, which outweighs preserving a name a consumer may have keyed on.
        assert set(self._json()) == {
            "ts",
            "host",
            "runs",
            "slots",
            "error",
            "reachable",
            "poll_complete",
            "container_census",
            # cassini-kloa E2: a third axis from `error`/`reachable` above -- a
            # poll can be complete and the daemon reachable and `container_census`
            # still be a number this box could not physically have produced. See
            # top.capacity_error's own docstring.
            "capacity_error",
            # cassini-tjzo, additive like the rest: the container cgroups that
            # hold processes with no containerd shim, so no daemon manages
            # them. Top-level beside capacity_error, the other box-level
            # verdict a renderer of the box must not drop.
            "unmanaged_containers",
        }

    def test_the_host_keys(self):
        # name/source added cassini-ns3d: WHICH box these readings describe and
        # who chose it. Additive -- every reading below keeps its name and type,
        # so a consumer written against yesterday's payload still works.
        # Nested here rather than at the top level because the provenance
        # qualifies these figures; without it, `--once` reported cores and load
        # for an unnamed machine, and an honoured REMOTE_TEST_HOST was
        # indistinguishable from one that never reached the process.
        assert set(self._json()["host"]) == {
            "name",
            "source",
            "cores",
            "load1",
            "load5",
            "mem_total_gb",
            "mem_used_gb",
            "psi_cpu",
        }

    # The keys as of the day this contract was pinned. Kept as a NAMED set
    # rather than folded into the exact-match below, because these carry a
    # promise the newer ones do not: a consumer written before today still
    # works. Additions are allowed and must be deliberate; removals are not.
    ORIGINAL = frozenset({"id", "worktree", "branch", "phase", "kind", "supervisor", "orphaned", "run_id", "elapsed_s"})

    def test_a_run_carries_every_field_a_consumer_may_read(self):
        """EXACT, so an accidental addition or removal fails rather than drifts.

        This failed an hour after it was written, when the model's newer fields
        were finally surfaced to machines — which is the guard working. Updating
        it is a deliberate act; loosening it to a subset check would have made it
        stop noticing anything.
        """
        run = self._json()["runs"][0]
        assert set(run) == self.ORIGINAL | {
            "suite",
            "cpu",
            "mem",
            "quiet_s",
            "by",
            "workdir",
            "unhealthy",
            "age_s",
            # cassini-n782: the ROSTER-FILTERED health signal, which until now
            # reached only the text renderers while both --once payloads carried
            # the unfiltered `unhealthy` above. Additive, like every key here --
            # `unhealthy` keeps its name, its type and its meaning.
            "unhealthy_required",
            # cassini-v1l: the per-suite table, additive alongside `suite`
            # exactly like `provisioning` is additive alongside `STATE` below
            # -- see `top.suites_text`'s own docstring for why this is a text
            # form rather than a new stats_app.py DataTable/detail pane.
            "suites_text",
            # cassini-coju: `cassini status` has shown this since cassini-2g5,
            # via `top.provisioning_containers_text()` -- but neither --once
            # payload carried it. Additive, and deliberately NOT routed through
            # the STATE cell/`_phase_cell`: that cell's exact "provisioning…"
            # text is a pinned contract other repos' fixtures match on.
            "provisioning",
            # cassini-kloa D3: whether a work container was ever observed for
            # this run, running or not -- the signal that tells "provisioned
            # fine and then died" apart from "never provisioned" once both
            # read `phase: failed` identically. See RunState.reached_work.
            "reached_work",
            # cassini-98i4: the run id of a later run of this worktree that took
            # this one's place, while this poll can still see the displacer --
            # null otherwise, including for a displacement whose displacer has
            # been reaped (the durable answer is `cassini status`, which reads
            # the preserved manifest instead). Additive, like every key here:
            # nothing above changes name, type or meaning, and the three
            # container-derived fields a superseded corpse withholds
            # (`provisioning`, `unhealthy`, `unhealthy_required`) keep their
            # names and their existing null-means-nothing-observed spelling.
            "superseded_by",
            # cassini-i8uj: how a finished run ended, from its own record
            # (model.Ended), beside `phase` rather than in it, plus the
            # record's executed count and provisioning error. Additive: `phase`
            # keeps its value, which the fleet's probe reads.
            "ended",
            "executed",
            "provisioning_error",
            # cassini-2i57.62: what the fleet's controller times an idle
            # machine by, in its own look: when the run's supervisor exited,
            # and the idle timeout its project's profile set. Additive.
            "finished_at",
            "idle_timeout_minutes",
            # Billing adds its own supervisor lifetime and identity metadata;
            # the existing elapsed/work fields keep their meanings.
            "billing_started_at",
            "project",
            "initiator",
            "billing_identity",
        }
        assert run["billing_started_at"] == "2026-08-13T19:00:00+00:00"
        # This legacy supervisor declares no billing identity or project.
        assert (run["project"], run["initiator"], run["billing_identity"]) == (None, None, None)

    def test_nothing_a_consumer_already_reads_was_removed(self):
        assert self.ORIGINAL <= set(self._json()["runs"][0])

    # cassini-qay.3: the TYPES and the slots count migrated to
    # tests/test_scenario_top.py::test_the_machine_readable_form_is_a_contract,
    # which asserts both over a real poll and checks the slot count against the
    # runs it just read rather than merely against `int`.
    #
    # The KEY SETS stay here, and the difference is the point: the scenario test
    # can only notice a key it happens to READ, so it cannot fail on an added
    # key at all and fails on a removed one only for the nine it names. These
    # assert the set EXACTLY, which is what a contract for other people's
    # scripts needs. The host half is out of the scenario suite's scope by its
    # own docstring — those keys come from a /proc probe, not from the daemon.
    def test_it_is_valid_json_and_not_merely_a_dict(self):
        """The function returns a STRING. A renderer swap that started handing
        back an object would break every `| jq` in existence."""
        from cassini.top import HostStats, as_json

        out = as_json(
            HostStats(cores=1, load1=0, load5=0, mem_total_gb=1, mem_used_gb=0, psi_cpu=0),
            _poll_status({}),
        )
        assert isinstance(out, str)


class TestAMachineSeesWhatAPersonSees:
    """Six fields were added to the model today and surfaced only to humans.

    as_json's own docstring says "scripts and agents consume it", and an agent
    reading it got the pre-today picture: no CPU, no memory, no live suite name,
    no quiet time, no `by`, no workdir. Everything the six-point critique asked
    for landed in the rich table and stopped there.

    That is the producer-with-no-consumer shape inverted — a model field with a
    human consumer and no machine one — and it is the fifth instance found in
    this session's own work. An agent asked to answer "is anything wedged" could
    see ELAPSED and not QUIET, which is exactly the question QUIET exists for.

    ADDITIVE, so no existing consumer breaks: the keys pinned by the contract
    tests beside this one all remain, with the same types.
    """

    def _run_json(self):
        import json

        from cassini import state
        from cassini.top import HostStats, as_json

        lbls = {
            "cassini.owner": "cassini",
            "cassini.wid": "sa-a1",
            "cassini.worktree": "salesagent-a1",
            "cassini.branch": "feat/x",
            "cassini.role": "supervisor",
            "cassini.run-id": "abc123def456",
            "cassini.kind": "run",
            "cassini.by": "maintainer",
            "cassini.workdir": "/srv/sa-runs/sa-a1",
        }
        row = "\t".join(
            [
                "a" * 12,
                "true",
                "2026-08-13T19:00:00Z",
                "0",
                json.dumps(lbls),
                "",
                "0001-01-01T00:00:00Z",
            ]
        )
        payload = (
            f"2026-08-13T19:30:00Z\n---\n{row}\n---STATS---\n"
            f"{'a' * 64}\t42.5%\t2.5GiB / 86GiB\n"
            f"---LOGS---\n=={'a' * 12}\n2026-08-13T19:29:00.0Z [cassini] suite=bdd_e2e"
        )
        runs = state.runs_from(payload).runs
        host = HostStats(cores=16, load1=1.5, load5=1.0, mem_total_gb=86.0, mem_used_gb=7.0, psi_cpu=0.0)
        return json.loads(as_json(host, _poll_status(runs)))["runs"][0]

    def test_what_it_is_costing_the_box(self):
        run = self._run_json()
        assert run["cpu"] == "42.5%"
        assert run["mem"] == "2.5GiB"

    def test_which_suite_is_running_now(self):
        assert self._run_json()["suite"] == "bdd_e2e"

    def test_the_per_suite_table_reaches_json_too(self):
        """cassini-v1l: additive, following `provisioning`'s own precedent
        (top.py:919-966) -- a piped consumer of `cassini top --once` (and,
        via stats.as_json()'s lift of this same payload, `cassini stats
        --once`) gets the per-suite table too, not just the single `suite`
        guess."""
        assert self._run_json()["suites_text"] == "bdd_e2e running", self._run_json()

    def test_how_long_since_it_said_anything(self):
        """The field that distinguishes a working run from a wedged one — and
        the one an agent asked "is anything stuck?" most needs."""
        assert self._run_json()["quiet_s"] == 60

    def test_how_long_the_run_has_existed_at_all(self):
        """`age` counts from the supervisor and includes the queue wait and the
        build; `elapsed` is the WORK clock and is None until work starts. Both
        are real questions with different answers, which is why they are two
        fields rather than one number meaning whichever the reader assumed.

        It reaches a machine because it reaches nothing else: the property was
        added this morning, then orphaned the same day when _visible was
        rewritten to rank runs instead of aging them out. A run queued for
        twenty minutes reports elapsed_s null, and without this a consumer
        cannot tell that from a run that does not exist.
        """
        assert self._run_json()["age_s"] == 1800

    def test_who_launched_it_and_where_it_ran(self):
        run = self._run_json()
        assert run["by"] == "maintainer"
        assert run["workdir"] == "/srv/sa-runs/sa-a1"

    def test_the_existing_keys_are_untouched(self):
        """Additive. A consumer written against yesterday's output still works."""
        run = self._run_json()
        for key in ("id", "worktree", "branch", "phase", "kind", "supervisor", "orphaned", "run_id", "elapsed_s"):
            assert key in run, key


# DELETED by cassini-qay.3: TestIdleDoesNotClaimASidecarThatIsNotThere.
# `cassini top` printed `idle (sidecar)` for every IDLE phase while the box held
# no sidecars at all. Both halves are now asserted over real containers:
#   a warm sidecar IS named        -> tests/test_scenario_top.py::
#                                     test_an_idle_worktree_says_which_idle_it_is
#   an all-exited worktree is not  -> test_a_finished_run_is_counted_not_shown_and_shown_under_all
#                                     (the residue row, exactly "finished (residue)")
# Verified red by forcing `_phase_cell`'s `warm` to True.
class TestTopShowsWhatIsHappeningNow:
    """Six rows, five of them a finished run's residue, and the live one buried.

    Reported verbatim: "right now the cassini top is garbage". The table showed
    one orphaned run and five worktrees whose containers had all exited, with
    BRANCH shredded to eleven characters across six wrapped lines because those
    rows pushed the table past the terminal.

    Every complaint had the same cause. A monitor answers WHAT IS HAPPENING NOW.
    A finished run is not happening: its SUP cell reads `exited`, which is the
    ordinary end of every run rather than a finding; its STATE claimed
    `idle (sidecar)` while the box had no sidecars at all; and its CPU, MEM,
    ELAPSED and QUIET are all `-`. Six columns of nothing, crowding out the one
    row that mattered.

    They are not deleted — they are counted, and `--all` and `--history` show
    them. What is removed is their claim on the reader's attention.
    """

    def _payload(self, *rows: str) -> str:
        return "2026-08-13T20:15:00Z\n---\n" + "\n".join(rows) + "\n---STATS---\n\n---LOGS---\n"

    def _rows(self, *raw):
        from cassini import state, top

        return top.rows(state.runs_from(self._payload(*raw)).runs)

    # cassini-qay.3. The counted/listed/not-buried trio migrated to
    # tests/test_scenario_top.py, over five real finished worktrees built beside
    # the live ones by worlds.RESIDUE:
    #   a finished run is counted    -> test_a_finished_run_is_counted_not_shown_and_shown_under_all
    #   a live run is listed         -> test_the_live_run_says_which_run_in_which_worktree_on_which_branch
    #   the live one is not buried   -> test_the_union_of_rows_is_exactly_the_worlds_built…
    # Verified red by forcing `_worth_a_row` to True.
    #
    # The orphan below STAYS: `_worth_a_row` only shows an unowned stack once it
    # is PAST reaper.ORPHAN_GRACE_MINUTES, and a world built seconds ago cannot
    # be that old. The scenario suite covers the fresh orphan (hidden, and loud
    # under --all); nothing there can reach the aged one, which is the 3h43m
    # container this branch was written for.
    def test_an_orphaned_stack_still_shows_even_with_nothing_of_ours_running(self):
        """The one thing that MUST survive the filter: work burning the box with
        no supervisor. That is the row worth interrupting someone for, and it
        was the only true row in the reported table."""
        import json

        row = "\t".join(
            [
                "c" * 12,
                "true",
                "2026-08-13T16:30:00Z",
                "0",
                json.dumps(
                    {
                        "com.docker.compose.project.working_dir": "/srv/sa-runs/sa-orphan",
                        "com.docker.compose.service": "adcp-server",
                    }
                ),
                "unhealthy",
                "0001-01-01T00:00:00Z",
            ]
        )
        shown, _ = self._rows(row)
        assert len(shown) == 1, shown
        assert "UNHEALTHY" in shown[0]["STATE"].plain


class TestOneCellDoesNotStarveAnother:
    """`⚠ UNHEALTHY adcp-server,proxy,tls-proxy` is 41 characters, and BRANCH is
    the only column that can shrink — so naming every failing service wrapped
    the branch across lines even in a 140-column terminal.

    The reported version of this was worse (six wrapped lines at eleven
    characters), and removing the dead rows fixed most of it. What remained was
    one cell spending the table's width on detail the reader does not need
    there: the first question is WHETHER the stack is broken, and how badly, not
    the full roster.

    The count carries the severity, one name carries the scent, and `--once`
    already reports every service under `unhealthy` for anything that needs the
    list.
    """

    def _cell(self, *services):
        from cassini.top import _phase_cell

        class _Run:
            unhealthy = tuple(services)
            # What _phase_cell actually reads (cassini-qay.6). Equal to
            # `unhealthy` here because this stub is a run that DECLARED
            # nothing, and an undeclared run keeps every failing service loud —
            # so these cases mean exactly what they meant before the split.
            # UnhealthyService, not a bare name: the roster-filtered signal now
            # carries the DURATION it has been failing (cassini-34z4), because
            # 30s unhealthy at startup is noise and 58m is a dead run. `since_s`
            # is None here -- this stub declares no containers, so there is no
            # Health.Log to read a streak start from, and None is exactly what
            # "the daemon did not say" must look like.
            unhealthy_required = tuple(model.UnhealthyService(service=s) for s in services)
            phase = Phase.TESTING
            kind = None
            suite = None
            orphaned = False
            containers = ()

        return _phase_cell(_Run()).plain

    # cassini-qay.3: the three-service case migrated. worlds.UNHEALTHY_BUT_WORKING
    # runs three real containers whose healthchecks really fail, and
    # tests/test_scenario_top.py::test_an_unhealthy_stack_names_one_service_and_counts_the_rest
    # asserts the same string exactly — verified red by making _phase_cell list
    # the whole roster again.
    #
    # The one-service and five-service cases stay: no world holds either shape,
    # and the LENGTH bound is the actual property (this cell must not be the
    # reason BRANCH wraps), which needs a roster longer than any world builds.
    def test_one_bad_service_is_named(self):
        assert self._cell("adcp-server") == "⚠ UNHEALTHY adcp-server"

    def test_it_stays_short_enough_to_leave_the_branch_room(self):
        """The property, not the wording: this cell must not be the reason a
        branch name wraps."""
        assert len(self._cell("adcp-server", "proxy", "tls-proxy", "creative-agent", "postgres")) <= 30


class TestAFinishedRunIsNotAnAlarm:
    """A run that PASSED was displayed as `⚠ UNHEALTHY adcp-server +2`.

    Reported live, and the supervisor's own log settles it: "7 passed in 5.15s",
    "finished exit=0". What remained was the app's compose stack winding down,
    whose containers report unhealthy while they stop — and the filter kept
    anything unhealthy, on the reasoning that work burning the box with nothing
    owning it is worth interrupting someone for.

    That reasoning is right and the rule was too broad. It could not tell a
    STUCK stack from a stack that is simply over, so every successful run turned
    into a standing alarm the moment its supervisor exited. Worse than the
    clutter it replaced, because clutter is ignorable and a false alarm is not.

    The distinction is the one the reaper already makes: no live supervisor AND
    still running past the grace period. Before that, it is residue. After it,
    it is the orphan the reaper is about to remove — so the display flags
    exactly what the reaper acts on, and the two cannot tell different stories.
    """

    def _payload(self, *rows: str) -> str:
        return "2026-08-13T22:35:00Z\n---\n" + "\n".join(rows) + "\n---STATS---\n\n---LOGS---\n"

    def _stack(self, cid, *, wid, started, health="unhealthy"):
        import json

        return "\t".join(
            [
                cid,
                "true",
                f"2026-08-13T{started}Z",
                "0",
                json.dumps(
                    {
                        "com.docker.compose.project.working_dir": f"/srv/sa-runs/{wid}",
                        "com.docker.compose.service": "adcp-server",
                    }
                ),
                health,
                "0001-01-01T00:00:00Z",
            ]
        )

    def _rows(self, *raw):
        from cassini import state, top

        return top.rows(state.runs_from(self._payload(*raw)).runs)

    # cassini-qay.3: the winding-down case migrated. worlds.ORPHANED_STACK is a
    # real compose-labelled container running under a run root with no
    # supervisor, seconds old, and tests/test_scenario_top.py::
    # test_work_with_no_supervisor_is_loud_in_both_cells asserts it is hidden and
    # counted — verified red by forcing `_worth_a_row` to True.
    #
    # The AGED half stays. It needs a stack that has been running longer than
    # reaper.ORPHAN_GRACE_MINUTES, which a world built seconds ago cannot be, and
    # it is the case the 3h43m leak was actually about.
    def test_a_stack_still_up_hours_later_is_shown_loudly(self):
        """The genuinely stuck case — the 3h43m run — must never be filtered."""
        shown, _ = self._rows(self._stack("b" * 12, wid="sa-stuck", started="18:00:00"))
        assert len(shown) == 1, shown
        assert "UNHEALTHY" in shown[0]["STATE"].plain

    def test_the_display_and_the_reaper_agree(self):
        """Whatever the display calls an orphan is what the reaper removes. Two
        thresholds would eventually tell two different stories."""
        from cassini import reaper, top

        assert top.ORPHAN_GRACE == reaper.ORPHAN_GRACE_MINUTES
