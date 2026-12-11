"""cassini-i8uj and cassini-1hgf, through the real poll: an exited supervisor's
own record reaches `top --once` on the poll's one round trip.

`tests/test_a_finished_run_says_how_it_ended.py` proves what the model and the
display make of a record. This file proves the half those tests cannot: that
`state.POLL_CMD`, run for real against a real daemon, finds the record of each
exited supervisor in the workdir its label names, carries it back, and keeps
stderr empty while it does (`tests/test_capture_freshness.py` fails any poll
that writes to stderr).

The supervisors are real containers on the isolated scenario daemon, labelled
by `labels.build()` and exited with code 1. Their records are written by the
production writer, `manifest.write()`, into a directory of this test's own; the
poll reads them there because it runs in this machine's shell, exactly as it
runs in the box's shell in production.

Three worlds, one per answer:

    finished    the record says 6513 tests ran         -> ended "tests_ran"
    broke       the record carries a provisioning error -> ended "broke"
    displaced   manifest.json is a LATER run's record,  -> ended "tests_ran",
                and this run's own is the preserved copy   from the copy

and the containers of all three are removed when this module ends, so a later
module's whole-daemon poll never sees them.
"""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from collections.abc import Iterator

import pytest

from cassini import labels as lbl
from cassini import manifest, model, state, top
from tests import capture
from tests.capture import Res, Spec

pytestmark = pytest.mark.capture

requires_daemon = pytest.mark.skipif(not capture.daemon_name(), reason="no local Docker daemon")

_HOST = top.HostStats(cores=8, load1=1.0, load5=1.0, mem_total_gb=32.0, mem_used_gb=8.0, psi_cpu=None)


def _spec(name: str, prefix: str, root: str) -> Spec:
    return Spec(
        name=name,
        prefix=prefix,
        resources=(
            Res(
                "supervisor",
                "ours",
                "supervisor-1",
                role=lbl.Role.SUPERVISOR,
                label_kind=lbl.Kind.RUN,
                running=False,
                exit_code=1,
                root=root,
                says="[supervisor] run finished exit=1",
            ),
        ),
    )


def _write(world: capture.World, root: str, **fields) -> None:
    manifest.write(
        f"{root}/{world.wid}",
        manifest.Manifest(run_id=world.run_ids[0], wid=world.wid, suites=(), exit_code=1, **fields),
    )


@pytest.fixture(scope="module")
def recorded(scenario_daemon, tmp_path_factory) -> Iterator[tuple[subprocess.CompletedProcess, dict]]:
    """The three worlds, their records, and one real POLL_CMD reply over them."""
    capture.require_isolated_daemon(scenario_daemon.host, scenario_daemon.cid)
    root = str(tmp_path_factory.mktemp("records"))
    session = scenario_daemon.session
    tag = uuid.uuid4().hex[:4]
    worlds = {
        name: capture.build_world(scenario_daemon.host, session, _spec(name, f"{prefix}{tag}", root))
        for name, prefix in (("finished", "rfin"), ("broke", "rbrk"), ("displaced", "rdsp"))
    }
    try:
        _write(worlds["finished"], root, executed=6513)
        _write(worlds["broke"], root, provisioning_error="compose up: service adcp-server failed to start")
        # The displaced world's own record first, then a LATER run of the same
        # worktree overwrites the slot: manifest.write() preserves the first
        # one aside under its run id, which is the copy the poll must read.
        _write(worlds["displaced"], root, executed=42)
        manifest.write(
            f"{root}/{worlds['displaced'].wid}",
            manifest.Manifest(run_id=uuid.uuid4().hex, wid=worlds["displaced"].wid, suites=(), exit_code=0, executed=0),
        )
        env = dict(os.environ)
        env.pop("DOCKER_CONTEXT", None)
        env["DOCKER_HOST"] = scenario_daemon.host
        done = capture.poll(env)
        yield done, worlds
    finally:
        capture.require_isolated_daemon(scenario_daemon.host, scenario_daemon.cid)
        names = [n for w in worlds.values() for n in w.containers.values()]
        capture._docker("rm", "-f", "-v", *names, host=scenario_daemon.host, check=False)


def _row(done: subprocess.CompletedProcess, world: capture.World) -> dict:
    status = state.runs_from(done.stdout)
    mine = {k: r for k, r in status.runs.items() if r.wid == world.wid}
    assert len(mine) == 1, f"expected one run for {world.wid}, got {sorted(mine)}"
    (row,) = json.loads(top.as_json(_HOST, model.PollStatus(**{**_fields(status), "runs": mine})))["runs"]
    return row


def _fields(status: model.PollStatus) -> dict:
    return {
        "reachable": status.reachable,
        "poll_complete": status.poll_complete,
        "container_census": status.container_census,
        "observed_at": status.observed_at,
    }


@requires_daemon
def test_reading_the_records_writes_nothing_to_stderr(recorded) -> None:
    done, _ = recorded
    assert done.stderr.strip() == "", f"the poll wrote to stderr:\n{done.stderr}"


@requires_daemon
def test_a_finished_run_with_failures_reads_tests_ran(recorded) -> None:
    done, worlds = recorded
    row = _row(done, worlds["finished"])
    assert row["phase"] == "failed", row
    assert row["supervisor"] == "exited", row
    assert row["ended"] == "tests_ran", row
    assert row["executed"] == 6513, row
    assert row["reached_work"] == "yes", row


@requires_daemon
def test_a_run_that_broke_reads_broke(recorded) -> None:
    done, worlds = recorded
    row = _row(done, worlds["broke"])
    assert row["phase"] == "failed", row
    assert row["ended"] == "broke", row
    assert row["executed"] is None, row


@requires_daemon
def test_a_displaced_run_reads_its_own_preserved_record(recorded) -> None:
    done, worlds = recorded
    row = _row(done, worlds["displaced"])
    assert row["ended"] == "tests_ran", row
    assert row["executed"] == 42, row


@requires_daemon
def test_the_state_cell_tells_the_two_apart(recorded) -> None:
    done, worlds = recorded
    runs = state.runs_from(done.stdout).runs
    cells = {
        name: top._phase_cell(next(r for r in runs.values() if r.wid == w.wid)).plain
        for name, w in worlds.items()
        if name in ("finished", "broke")
    }
    assert "finished" in cells["finished"] and "6513 tests ran" in cells["finished"], cells
    assert "FAILED" not in cells["finished"], cells
    assert "FAILED" in cells["broke"] and "broke" in cells["broke"], cells
