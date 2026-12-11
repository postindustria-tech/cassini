"""A finished supervisor's services cannot resurrect its preparation.

The December 9 Example observation had an exited supervisor, eleven live
Compose services in its run directory, and no held slot. Exercise the poll's
grouping and the actual top JSON -> fleet capacity boundary together.
"""

from __future__ import annotations

import contextlib
from dataclasses import replace
from datetime import timedelta

import pytest

from cassini import labels, lifecycle, model, reaper, state, top
from cassini.fleet import domain
from tests import capabilities, capture, worlds

RUN = "03b413de077445ecb47a5848ca2d4ad4"
WID = "sa-59aa290a"
OBSERVED = "2026-12-09T16:07:45Z"
STARTED = "2026-12-09T05:20:23.297465886Z"
FINISHED = "2026-12-09T05:26:45.330796241Z"
WORKDIR = f"/srv/sa-runs/{WID}"


def _supervisor(
    *,
    running=False,
    code=1,
    finished=FINISHED,
    run_id=RUN,
    provisioning_services=("adcp-server", "proxy", "postgres"),
):
    return model.Observation(
        {
            "Id": "a821c55901dc",
            "State": {"Running": running, "ExitCode": code, "StartedAt": STARTED, "FinishedAt": finished},
            "Config": {
                "Labels": labels.build(
                    role=labels.Role.SUPERVISOR,
                    kind=labels.Kind.RUN,
                    wid=WID,
                    worktree="salesagent-2396-binding-bdd",
                    run_id=run_id,
                    workdir=WORKDIR,
                    provisioning_services=provisioning_services,
                )
            },
        }
    )


def _service(service="adcp-server", *, workdir=WORKDIR):
    return model.Observation(
        {
            "Id": f"compose-{service}",
            "State": {"Running": True, "StartedAt": "2026-12-09T05:22:00Z", "ExitCode": 0},
            "Config": {
                "Labels": {
                    "com.docker.compose.service": service,
                    "com.docker.compose.project": "adcp-test-6cbfc700",
                    model.COMPOSE_WORKDIR: workdir,
                }
            },
        }
    )


def _run(*containers):
    grouped = state._group(OBSERVED, list(containers))
    return next(run for run in grouped.values() if run.run_id == RUN)


def _view(run):
    status = model.PollStatus(
        reachable=model.Reading.YES,
        poll_complete=model.Reading.YES,
        container_census=len(run.containers),
        observed_at=model.DaemonTime(info={"SystemTime": OBSERVED}),
        runs={f"{WID}:{RUN}": run},
    )
    payload = top.as_json(top.HostStats(40, 2.22, 2.0, 197, 8, None), status)
    observation = domain.parse_top_once(payload)
    assert observation.complete
    return domain.assess(domain.Machine("worker-a-vm", domain.Kind.PERMANENT, "worker-a-vm", 1), observation)


@pytest.mark.parametrize("code,phase", [(1, model.Phase.FAILED), (137, model.Phase.FAILED), (0, model.Phase.IDLE)])
def test_finished_supervisor_beats_its_running_provisioning_leftovers(code, phase):
    run = _run(_supervisor(code=code), _service(), _service("proxy"), _service("postgres"))
    assert run.phase is phase
    assert run.elapsed is None
    view = _view(run)
    assert view.full_runs == 0
    assert view.free_slots == 1
    assert view.live_runs == ()


def test_real_running_work_still_occupies_capacity_after_its_supervisor_dies():
    run = _run(_supervisor(), _service(), _service("tests"))
    assert run.phase is model.Phase.TESTING
    assert run.orphaned
    assert _view(run).free_slots == 0


def test_running_supervisor_with_services_is_still_provisioning():
    run = _run(_supervisor(running=True, finished="0001-01-01T00:00:00Z"), _service())
    assert run.phase is model.Phase.PROVISIONING
    assert _view(run).free_slots == 0


@pytest.mark.parametrize("finished", ["", "0001-01-01T00:00:00Z", "2026-12-09T04:00:00Z"])
def test_absent_or_previous_exit_does_not_prove_preparation_has_finished(finished):
    run = _run(_supervisor(code=0, finished=finished), _service())
    assert run.phase is model.Phase.PROVISIONING
    assert _view(run).free_slots == 0


def test_a_live_supervisor_in_the_same_reading_cannot_be_hidden_by_an_old_one():
    # RunState also serves direct observations, whose container sequence may
    # include an earlier supervisor before the current one.
    run = _run(_supervisor(), _service())
    run = replace(run, containers=(*run.containers, _supervisor(running=True, finished="")))
    assert run.phase is model.Phase.PROVISIONING
    assert _view(run).free_slots == 0


def test_unrelated_same_project_services_do_not_become_this_runs_work():
    run = _run(_supervisor(), _service(), _service("tests", workdir="/srv/unrelated"))
    assert all(c.compose_service != "tests" for c in run.containers)
    assert run.phase is model.Phase.FAILED
    assert _view(run).free_slots == 1


def test_terminal_supervisor_also_beats_a_custom_repos_declared_roster():
    run = _run(
        _supervisor(provisioning_services=("api", "redis", "worker")),
        _service("api"),
        _service("redis"),
        _service("worker"),
    )
    assert run.provisioning_services == ("api", "redis", "worker")
    assert run.phase is model.Phase.FAILED
    assert run.elapsed is None
    assert _view(run).free_slots == 1


def test_an_unknown_exit_code_does_not_invent_failure_or_keep_preparation_alive():
    run = _run(_supervisor(code=None), _service())
    assert run.phase is model.Phase.IDLE
    assert run.orphaned
    assert _view(run).free_slots == 1


@pytest.mark.capture
def test_real_finished_supervisor_does_not_reserve_capacity_and_its_owned_services_are_reapable(monkeypatch):
    # A private daemon for this destructive proof: the session scenario daemon
    # also holds other tests' worlds, which must not be reaped by this test.
    private_daemon = contextlib.contextmanager(worlds.scenario_daemon.__wrapped__)
    with private_daemon() as isolated:
        dead = capture.build_world(
            isolated.host,
            isolated.session,
            capture.Spec(
                name="failed-provisioning",
                prefix="dead",
                provisioning=("adcp-server",),
                resources=(
                    capture.Res("service", "work", "server", service="adcp-server"),
                    capture.Res(
                        "supervisor",
                        "ours",
                        "supervisor",
                        role=labels.Role.SUPERVISOR,
                        label_kind=labels.Kind.RUN,
                        running=False,
                        exit_code=1,
                    ),
                ),
            ),
        )
        live = capture.build_world(
            isolated.host,
            isolated.session,
            capture.Spec(
                name="live-preparation",
                prefix="live",
                resources=(
                    capture.Res("supervisor", "ours", "supervisor", role=labels.Role.SUPERVISOR),
                    capture.Res("service", "work", "server", service="adcp-server"),
                    capture.Res("tenant", "work", "tenant", workdir="/srv/unrelated", service="adcp-server"),
                ),
            ),
        )
        worlds.use_scenario_daemon_for_state(monkeypatch, isolated)
        polled = state.list_runs(capabilities.observer())
        run = next(run for run in polled.runs.values() if run.run_id == dead.run_ids[0])
        assert run.phase is model.Phase.FAILED
        assert run.orphaned
        assert _view(run).free_slots == 1

        # Move the observation instant past the shipped orphan grace using
        # the daemon's own clock; no threshold or input timestamp is changed.
        now = polled.observed_at.value + timedelta(minutes=reaper.ORPHAN_GRACE_MINUTES + 1)
        observed = state.observe_reap(capabilities.observer(), now=now)
        assert observed.stack_error is None and observed.candidates_error is None
        assert observed.live == {live.wid}
        doomed = reaper.orphaned_stacks(observed.stacks, live_supervisor_wids=observed.live)
        assert [c.name for c in doomed] == [dead.containers["service"]]
        failures = []
        gone = lifecycle.remove_expired(
            capabilities.mutator(), observed, on_error=lambda what, exc: failures.append((what, str(exc)))
        )
        assert not failures
        assert dead.containers["service"] in gone
        # Query the actual daemon after removal, rather than accepting a
        # recorded removal request as evidence that the services disappeared.
        left = capabilities.observer().running_compose(workdir_label=model.COMPOSE_WORKDIR)
        assert left is not None
        names = {row.container.name for row in left}
        assert dead.containers["service"] not in names
        assert {live.containers["service"], live.containers["tenant"]} <= names
