"""A run its machine's reclaim watcher ended reads `reclaimed`, with its results pulled (cassini-2i57.30).

The watcher on a fleet server (tests/test_fleet_reclaim_watch.py) reads
its provider's notice, records the reclaim beside the run directories,
naming each live run, and then kills those runs' supervisors. The machine
still answers for the rest of the notice, two minutes on EC2, and the
provider still lists it running. So the end a follower reads is a
supervisor that exited, and `cassini run`'s and `cassini test`'s own
end-of-run reconcile is what must say what happened: the record names the
run, so the run was reclaimed, nothing was graded, its results are pulled
while the machine is there to pull them from, and the command exits 75,
fleet/exits.py's RETRY, as a run whose server the listing names reclaimed
already does (tests/test_fleet_burst.py, cassini-9rx5.22).

The record is read only for a run that has no record of its own on the
box, the shape a killed run leaves: a run that wrote its own manifest
finished, and every finished run on every machine would otherwise pay one
more round trip for a file only a reclaim writes.

The questions, and the tests that answer them:

    a followed run the watcher ended?             reclaimed, results pulled from its machine, exit 75
    `cassini status` inside the notice?           reclaimed, from the machine's own record
    a slice the watcher ended?                    reclaimed, its report pulled, exit 75
    a record that names another run?              this run's own account, never reclaimed
    a run that wrote its own record?              the reclaim record is not even read
    a slice whose machine is already gone?        reclaimed from the listing, exit 75 (not 2)
    a record from an earlier boot of the machine? never reclaimed: the run's own account
    a machine whose boot id cannot be read?       never reclaimed on a guess
    a worktree match of another kind?             never reclaimed: a slice's end is not a full run's
    a record naming the worktree and kind alone?  ends that worktree's run of that kind
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from cassini import launch as launch_mod
from cassini import lifecycle, main, model, profile, reclaim, runtime
from cassini import sync as sync_mod
from tests.fleet_world import IDLE, busy, server
from tests.test_fleet_burst import _plain
from tests.test_fleet_routing import PERMANENT, SPOT_POOL, _placed_on_a_spot_server, world  # noqa: F401


@pytest.fixture
def placed(request):
    """test_fleet_routing's `world`: the fleet world, a repo, and every box
    seam faked to record the host it reached."""
    return request.getfixturevalue("world")


SPOT = {
    **server("i-0abc0001", "spot-1"),
    "labels": {"cassini.fleet": "ephemeral", "cassini.pool": "spot"},
    "provider": "aws",
}
MACHINES = {"worker-a-vm": busy(3), "worker-vm": busy(1), "fleet-spot-1": IDLE}
# What `docker inspect` says of a supervisor the watcher killed (SIGKILL).
KILLED = 137
NOTICE_AT = "2026-11-24T20:02:00Z"
NOTICED_AT = "2026-11-24T20:00:03Z"
# Where Linux gives this boot's id (proc(5)), and the machine's current one.
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
BOOT = "8d2f1c3e-0000-4000-8000-00000000b007"


def _record(*runs: dict, boot: str = BOOT) -> bytes:
    return json.dumps(
        {
            "format": 2,
            "provider": "aws",
            "action": "terminate",
            "at": NOTICE_AT,
            "noticed_at": NOTICED_AT,
            "boot_id": boot,
            "runs": list(runs),
        }
    ).encode()


class Machine:
    """fleet-spot-1's files as the client reads them: the reclaim record in
    a run root, every read and pull recorded with the host it went to."""

    def __init__(self, placed) -> None:
        self.placed = placed
        self.records: dict[str, bytes] = {BOOT_ID_PATH: f"{BOOT}\n".encode()}
        self.reads: list[tuple[str, str]] = []
        self.pulls: list[tuple[str, str]] = []
        self.launched: list[str] = []
        placed.monkeypatch.setattr(sync_mod, "read_remote", self.read_remote)
        placed.monkeypatch.setattr(sync_mod, "rsync_pull", self.rsync_pull)
        launch = placed.seam("start_run", "sa-sup")

        def start_run(*a, **k):
            self.launched.append(k["run_id"])
            return launch(*a, **k)

        placed.monkeypatch.setattr(launch_mod, "start_run", start_run)

    def read_remote(self, path: str) -> bytes:
        self.reads.append((path, runtime.host()))
        return self.records.get(path, b"")

    def rsync_pull(self, remote_path: str, local_path: str) -> bool:
        self.pulls.append((remote_path, runtime.host()))
        return True

    def record_reads(self) -> list[tuple[str, str]]:
        return [(path, host) for path, host in self.reads if path.endswith(reclaim.RECORD_NAME)]


def _follow_ends(placed, rc: int) -> None:
    placed.monkeypatch.setattr(main.follow_mod, "follow_supervisor", lambda *a, **k: rc)


def _record_for_the_launched_run(
    machine: Machine, root: str, kind: str, *, boot: str = BOOT, run_id: str | None = None
) -> None:
    """The record the watcher wrote naming the run `cassini` just launched,
    whose id only the launch knows: filled in at the first read after it.
    `run_id` "" records it as the watcher records a supervisor with no run
    id label: by its worktree and kind alone."""
    path = f"{root}/{reclaim.RECORD_NAME}"
    read = machine.read_remote

    def read_remote(remote_path: str) -> bytes:
        if remote_path == path and machine.launched:
            named = machine.launched[-1] if run_id is None else run_id
            entry = {"run_id": named, "wid": machine.placed.wid, "kind": kind}
            machine.records[path] = _record(entry, boot=boot)
        return read(remote_path)

    machine.placed.monkeypatch.setattr(sync_mod, "read_remote", read_remote)


def test_a_followed_run_its_machines_watcher_ended_reads_reclaimed_pulls_its_results_and_exits_75(placed):
    machine = Machine(placed)
    placed.write(PERMANENT + SPOT_POOL, MACHINES, [SPOT])
    _follow_ends(placed, KILLED)
    _record_for_the_launched_run(machine, model.RUN_ROOT, "run")

    result = placed.invoke("run", "--nodetach")

    assert result.exit_code == 75, result.output
    out = _plain(result.output)
    assert "state : reclaimed" in out, out
    assert "terminate" in out and NOTICE_AT in out, out
    assert "not a test failure" in out, out
    # The machine the run went to, while it still answers: its record, and
    # its results.
    assert machine.record_reads() == [(f"{model.RUN_ROOT}/{reclaim.RECORD_NAME}", "fleet-spot-1")]
    dest = f"{model.RUN_ROOT}/{placed.wid}"
    assert (f"{dest}/test-results/", "fleet-spot-1") in machine.pulls, machine.pulls


def test_status_inside_the_notice_reads_reclaimed_from_the_machines_own_record(placed):
    """The provider still lists spot-1 running: only the machine's record
    knows yet."""
    machine = Machine(placed)
    # The killed run wrote no record of its own (the placed's manifest is None).
    _placed_on_a_spot_server(placed)
    [run_id] = machine.launched
    machine.records[f"{model.RUN_ROOT}/{reclaim.RECORD_NAME}"] = _record(
        {"run_id": run_id, "wid": placed.wid, "kind": "run"}
    )

    result = placed.invoke("status", "--json")

    assert result.exit_code == 0, result.output
    record = json.loads(result.stdout.strip().splitlines()[-1])
    assert record["state"] == "reclaimed", record
    assert record["exit_code"] is None and record["outcome"] is None, record
    assert "terminate" in record["cause"] and "spot-1" in record["cause"], record
    assert (f"{model.RUN_ROOT}/{placed.wid}/test-results/", "fleet-spot-1") in machine.pulls, machine.pulls


def test_a_slice_its_machines_watcher_ended_reads_reclaimed_pulls_its_report_and_exits_75(placed):
    machine = Machine(placed)
    placed.write(PERMANENT + SPOT_POOL, MACHINES, [SPOT])
    placed.monkeypatch.setattr(
        main.profile,
        "load",
        lambda root: profile.Profile(
            compose_file="docker-compose.yml",
            service="tests",
            run_command=("true",),
            mem_gb=65.0,
            suites={"unit": "tests/unit"},
        ),
    )
    os.environ[runtime.HOST_ENV] = "fleet-spot-1"
    _follow_ends(placed, KILLED)
    _record_for_the_launched_run(machine, model.SLICE_ROOT, "test")

    result = placed.invoke("test", "unit")

    assert result.exit_code == 75, result.output
    out = _plain(result.output)
    assert "state : reclaimed" in out and "not a test failure" in out, out
    [run_id] = machine.launched
    report = lifecycle.slice_report_name(run_id)
    assert (f"{model.SLICE_ROOT}/{placed.wid}/{report}", "fleet-spot-1") in machine.pulls, machine.pulls


def test_a_record_that_names_another_run_leaves_this_runs_own_account(placed):
    machine = Machine(placed)
    placed.write(PERMANENT + SPOT_POOL, MACHINES, [SPOT])
    _follow_ends(placed, KILLED)
    machine.records[f"{model.RUN_ROOT}/{reclaim.RECORD_NAME}"] = _record(
        {"run_id": "f" * 32, "wid": "sa-00000000", "kind": "run"}
    )

    result = placed.invoke("run", "--nodetach")

    assert result.exit_code != 75, result.output
    assert "reclaimed" not in _plain(result.output), result.output


def test_a_run_that_wrote_its_own_record_never_reads_the_reclaim_record(placed):
    """A finished run's own manifest is its account; the round trip for a
    file only a reclaim writes is not paid."""
    machine = Machine(placed)
    placed.write(PERMANENT + SPOT_POOL, MACHINES, [SPOT])
    _follow_ends(placed, 0)

    def own_manifest(dest):
        return SimpleNamespace(
            run_id=machine.launched[-1], kind="run", worktree=None, branch=None, exit_code=0, finalized=True
        )

    placed.monkeypatch.setattr(main, "remote_manifest_unchecked", own_manifest)

    placed.invoke("run", "--nodetach")

    assert machine.launched, "the run never launched"
    assert machine.record_reads() == []


def test_a_slice_whose_machine_is_already_gone_reads_reclaimed_from_the_listing_and_exits_75(placed):
    """The sibling of `cassini run`'s own answer (tests/test_fleet_burst.py):
    a follow that loses a machine its provider reclaimed says so, rather
    than "could not reach the daemon" and exit 2."""
    Machine(placed)
    placed.write(PERMANENT + SPOT_POOL, MACHINES, [SPOT])
    placed.monkeypatch.setattr(
        main.profile,
        "load",
        lambda root: profile.Profile(
            compose_file="docker-compose.yml",
            service="tests",
            run_command=("true",),
            mem_gb=65.0,
            suites={"unit": "tests/unit"},
        ),
    )
    os.environ[runtime.HOST_ENV] = "fleet-spot-1"

    def machine_taken_back(*a, **k):
        placed.write(
            PERMANENT + SPOT_POOL,
            {"worker-a-vm": busy(3), "worker-vm": busy(1)},
            [{**SPOT, "status": "reclaimed"}],
        )
        raise lifecycle.DaemonRefused("ssh: connect to host fleet-spot-1: Connection timed out")

    placed.monkeypatch.setattr(main.follow_mod, "follow_supervisor", machine_taken_back)

    result = placed.invoke("test", "unit")

    assert result.exit_code == 75, result.output
    out = _plain(result.output)
    assert "reclaimed" in out and "not a test failure" in out, out


# --- the review of e5d68ae ---------------------------------------------------------


@pytest.mark.parametrize("boot", ["an-earlier-boot", "unreadable"])
def test_a_record_not_from_the_machines_current_boot_never_reads_reclaimed(placed, boot):
    """A machine that came back with /srv intact keeps its old record. A
    record the machine's current boot cannot vouch for, because it names
    another boot or because the boot id cannot be read, ends no run."""
    machine = Machine(placed)
    placed.write(PERMANENT + SPOT_POOL, MACHINES, [SPOT])
    _follow_ends(placed, KILLED)
    if boot == "unreadable":
        del machine.records[BOOT_ID_PATH]
        _record_for_the_launched_run(machine, model.RUN_ROOT, "run")
    else:
        _record_for_the_launched_run(machine, model.RUN_ROOT, "run", boot="0ld-b007")

    result = placed.invoke("run", "--nodetach")

    assert result.exit_code != 75, result.output
    assert "reclaimed" not in _plain(result.output), result.output


def test_a_worktree_match_of_another_kind_never_reads_reclaimed(placed):
    """`cassini status` with no run id matches the record by worktree: a
    slice of this worktree the reclaim ended is not this full run."""
    machine = Machine(placed)
    _placed_on_a_spot_server(placed)
    machine.records[f"{model.RUN_ROOT}/{reclaim.RECORD_NAME}"] = _record(
        {"run_id": "e" * 32, "wid": placed.wid, "kind": "test"}
    )

    result = placed.invoke("status", "--json")

    record = json.loads(result.stdout.strip().splitlines()[-1])
    assert record["state"] != "reclaimed", record


def test_a_record_naming_the_worktree_and_kind_alone_ends_that_worktrees_run(placed):
    """The watcher records a supervisor with no run id label by its worktree
    and kind: the machine is going, so that worktree's run of that kind was
    ended with it, whatever its id."""
    machine = Machine(placed)
    placed.write(PERMANENT + SPOT_POOL, MACHINES, [SPOT])
    _follow_ends(placed, KILLED)
    _record_for_the_launched_run(machine, model.RUN_ROOT, "run", run_id="")

    result = placed.invoke("run", "--nodetach")

    assert result.exit_code == 75, result.output
    assert "state : reclaimed" in _plain(result.output), result.output
