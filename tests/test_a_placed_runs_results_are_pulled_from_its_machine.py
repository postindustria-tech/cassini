"""A run placed elsewhere from the workload host has its results pulled from the placed machine (cassini-2i57.48).

Found by cassini-2i57.43, which moved such a run's sync and launch onto the
machine placement chose. The pull after the run still asked whether this
process is on the workload host (`on_workload_host()`), not whether it is on
the machine `host()` names (`runtime.on_host(host())`). So, on the workload
host, for a run placed on spot-1:

- the pull marker (results.mark_pulled, cassini-9rx5.45) was skipped, as if
  this client's copy shared spot-1's disk, and a fleet archive of spot-1
  copied the run's results again although this client already had them;
- the guard against a pull into itself (results.pull_reports) compared this
  machine's working directory with the run directory on spot-1. A `cassini
  fetch` from this machine's own copy of that run directory skipped the pull,
  and the run's results stayed on spot-1.

A run placed on the workload host itself is on this machine: its pull writes
no marker, and a fetch from inside its run directory still copies nothing
into itself. So is a run whose caller set REMOTE_TEST_HOST on the workload
host (runtime.on_host()): the guard's own incident was a status from inside
such a run directory.

Every test drives the real `cassini run`, with its real sync, launch and
reconcile, and `cassini fetch` after it, under test_fleet_slot_reservations's
fakes: a fleet, a fake world, FakeBoxes for the run slots, and every machine
standing on this disk (`_OnTheMachinesItReaches`). Here each machine other
than this one keeps its run root on a disk of its own (`_EachOnItsOwnDisk`),
so what a run leaves on spot-1 is not on this machine until a pull copies it.
The supervisor is not run: the follow is where the run ends, leaving what a
finished full run leaves in its run directory on its machine.

    placed on spot-1 and followed to its end?          its results come from spot-1, and spot-1
                                                        holds the marker its archive reads
    fetched from this machine's copy of its run dir?    the same: pulled from spot-1, marked there
    placed on the workload host itself?                 copied here, and no marker anywhere
    and fetched from inside its own run dir?            nothing copied into itself, no marker
    the caller's own REMOTE_TEST_HOST, fetched there?   the same: nothing copied into itself
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cassini import main, model, results, runtime
from cassini.fleet import archive
from tests import test_fleet_burst, test_per_repo_facts
from tests.fleet_world import IDLE
from tests.test_fleet_archive_skips_pulled_runs import _full_run
from tests.test_fleet_burst import _plain
from tests.test_fleet_slot_reservations import (
    _HERE,
    _HERE_ALONE,
    SPOT_1,
    _far,
    _one_server_one_slot,
    _OnTheMachinesItReaches,
)

# test_fleet_burst's fixture: a fleet, a fake world, and `cassini run`.
burst = test_fleet_burst.burst
# test_per_repo_facts's fixture: a real `docker` on PATH recording the argv
# a launch hands the daemon, the box-native transport, and the run root in
# the test's own directory.
box = test_per_repo_facts.box

# The result directory the run's supervisor leaves under test-results/.
STAMP = "innet_241126_1000"
# A workload host the caller addresses itself, with REMOTE_TEST_HOST.
_CALLERS_OWN = "worker-a-vm"


class _EachOnItsOwnDisk(_OnTheMachinesItReaches):
    """`_OnTheMachinesItReaches`, with every machine but `here` keeping its
    run root on a disk of its own (`disk()`), under `disks`.

    A shell command sent over ssh and an rsync operand `alias:path` reach
    the run root as `alias` holds it. The slot script still goes to
    FakeBoxes, and docker, which touches no run directory here, is
    unchanged."""

    def __init__(self, burst, disks: Path, here: str = _HERE) -> None:
        super().__init__(burst, here)
        self.base = model.run_root()
        self.disks = disks
        # Where in `reached` the calls made after the run ended begin.
        self.ended_at: int | None = None

    def disk(self, machine: str) -> Path:
        """The run root on `machine`, as it stands on this disk."""
        if machine == self.here:
            return Path(self.base)
        return self.disks / machine / self.base.lstrip("/")

    def after_the_run(self) -> list[tuple[str, str, bool]]:
        """The calls made once the run ended: the reconcile's."""
        assert self.ended_at is not None, "the run never ended"
        return self.reached[self.ended_at :]

    def _run(self, argv, *args, **kwargs):
        argv = [str(a) for a in argv]
        program = os.path.basename(argv[0])
        if program == "ssh" and not argv[-1].startswith("python3 - "):
            argv[-1] = argv[-1].replace(self.base, str(self.disk(argv[-2])))
        elif program == "rsync":
            argv = [self._on_its_disk(operand) for operand in argv]
        return super()._run(argv, *args, **kwargs)

    def _on_its_disk(self, operand: str) -> str:
        far = _far(operand)
        if far is None or not far[1].startswith(self.base):
            return operand
        alias, path = far
        return f"{alias}:{self.disk(alias)}{path[len(self.base) :]}"


@pytest.fixture
def worktree(burst, tmp_path) -> Path:
    """A real git worktree, which the real sync reads its file list from."""
    root = test_per_repo_facts.make_repo(tmp_path, "worktree")
    burst.monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
    burst.monkeypatch.chdir(root)
    return root


def _ended(burst, machines: _EachOnItsOwnDisk, wid: str) -> tuple[str, str]:
    """The run's supervisor ends, exit 0, on the machine it started on, and
    leaves a finished full run's directory there: its own result directory,
    its record, its log. (machine, run id)."""
    [(machine, run_id, _)] = burst.boxes.started
    assert run_id is not None
    _full_run(machines.disk(machine) / wid, run_id, STAMP)
    machines.ended_at = len(machines.reached)
    return machine, run_id


def _followed_to_its_end(burst, machines: _EachOnItsOwnDisk, ended: list[tuple[str, str]]) -> None:
    """`cassini run --nodetach`'s follow: the run ends while it is followed."""

    def follow(observer, wid, **kwargs) -> int:
        ended.append(_ended(burst, machines, wid))
        return 0

    burst.monkeypatch.setattr(main.follow_mod, "follow_supervisor", follow)


def _fetch_from(burst, cwd: Path, key: str):
    """`cassini fetch <key>`, a process of its own: nothing `cassini run`
    pinned (a caller's own REMOTE_TEST_HOST stays), and `cwd` its working
    directory and worktree."""
    if runtime.chosen_host() is not None:
        os.environ.pop(runtime.HOST_ENV, None)
        os.environ.pop(runtime.HOST_ORIGIN_ENV, None)
    burst.monkeypatch.setattr(main.repo, "repo_root", lambda: str(cwd))
    burst.monkeypatch.chdir(cwd)
    result = CliRunner().invoke(main.app, ["fetch", key])
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        raise result.exception
    return result


def _marker_on(machines: _EachOnItsOwnDisk, machine: str, run_id: str) -> Path:
    return machines.disk(machine) / results.pull_marker_name(run_id)


def _pulls(machines: _EachOnItsOwnDisk) -> set[tuple[str, bool]]:
    """Each machine the reconcile's rsyncs reached, and whether over ssh."""
    return {(machine, crossed) for machine, program, crossed in machines.after_the_run() if program == "rsync"}


class TestARunPlacedOnAnotherMachineIsPulledFromThere:
    @pytest.mark.parametrize("local", ["0", "1"], ids=["from-the-mac", "on-the-workload-host"])
    def test_followed_to_its_end_its_results_come_from_its_machine_which_holds_the_marker(
        self, box, burst, worktree, tmp_path, local
    ):
        _one_server_one_slot(burst)
        burst.monkeypatch.setenv("CASSINI_LOCAL", local)
        machines = _EachOnItsOwnDisk(burst, tmp_path / "disks")
        ended: list[tuple[str, str]] = []
        _followed_to_its_end(burst, machines, ended)
        wid = main.worktree_id(str(worktree))

        result = burst.run("--nodetach")

        assert "placed on spot-1" in _plain(result.output), result.output
        [(machine, run_id)] = ended
        assert machine == SPOT_1, ended
        assert result.exit_code == 0, result.output
        assert (worktree / "test-results" / STAMP / "e2e" / "junit.xml").is_file(), result.output
        assert _pulls(machines) == {(SPOT_1, True)}, machines.after_the_run()
        # The marker is on spot-1, where a fleet archive of spot-1 reads it,
        # and leaves out what this client brought home.
        assert not _marker_on(machines, _HERE, run_id).exists()
        marker = results.read_pull_marker(_marker_on(machines, SPOT_1, run_id))
        assert marker is not None, f"spot-1 holds no proven pull marker for {run_id}: {result.output}"
        assert (marker.run_id, marker.run_dir, marker.results_dirs) == (run_id, wid, (STAMP,))
        assert archive.pulled_skips(machines.disk(SPOT_1)) == (f"/{wid}/test-results/{STAMP}/",)

    @pytest.mark.parametrize("local", ["0", "1"], ids=["from-the-mac", "on-the-workload-host"])
    def test_fetched_from_this_machines_copy_of_its_run_dir_it_is_pulled_from_its_machine(
        self, box, burst, worktree, tmp_path, local
    ):
        """This machine holds a run directory at the path the run's has on
        spot-1, as one an earlier run of the worktree left here. A fetch
        from inside it copies from spot-1, not into itself."""
        _one_server_one_slot(burst)
        burst.monkeypatch.setenv("CASSINI_LOCAL", local)
        machines = _EachOnItsOwnDisk(burst, tmp_path / "disks")
        wid = main.worktree_id(str(worktree))
        launched = burst.run()
        assert launched.exit_code == 0, launched.output
        assert "placed on spot-1" in _plain(launched.output), launched.output
        machine, run_id = _ended(burst, machines, wid)
        here = machines.disk(_HERE) / wid
        here.mkdir(parents=True)

        result = _fetch_from(burst, here, f"{wid}:{run_id}")

        out = _plain(result.output)
        assert machine == SPOT_1
        assert "skipping report pull" not in out, out
        assert result.exit_code == 0, result.output
        assert (here / "test-results" / STAMP / "e2e" / "junit.xml").is_file(), result.output
        assert _pulls(machines) == {(SPOT_1, True)}, machines.after_the_run()
        assert not _marker_on(machines, _HERE, run_id).exists()
        assert results.read_pull_marker(_marker_on(machines, SPOT_1, run_id)) is not None, result.output
        assert archive.pulled_skips(machines.disk(SPOT_1)) == (f"/{wid}/test-results/{STAMP}/",)


class TestARunOnTheWorkloadHostItselfStaysThere:
    def test_followed_to_its_end_its_results_are_copied_here_and_no_marker_is_written(
        self, box, burst, worktree, tmp_path
    ):
        burst.write(_HERE_ALONE, {_HERE: IDLE})
        burst.monkeypatch.setenv("CASSINI_LOCAL", "1")
        machines = _EachOnItsOwnDisk(burst, tmp_path / "disks")
        ended: list[tuple[str, str]] = []
        _followed_to_its_end(burst, machines, ended)

        result = burst.run("--nodetach")

        assert f"placed on {_HERE}" in _plain(result.output), result.output
        [(machine, run_id)] = ended
        assert machine == _HERE, ended
        assert result.exit_code == 0, result.output
        assert (worktree / "test-results" / STAMP / "e2e" / "junit.xml").is_file(), result.output
        assert _pulls(machines) == {(_HERE, False)}, machines.after_the_run()
        assert not _marker_on(machines, _HERE, run_id).exists()
        assert archive.pulled_skips(machines.disk(_HERE)) == ()

    def test_fetched_from_inside_its_run_dir_nothing_is_copied_into_itself(self, box, burst, worktree, tmp_path):
        burst.write(_HERE_ALONE, {_HERE: IDLE})
        burst.monkeypatch.setenv("CASSINI_LOCAL", "1")
        machines = _EachOnItsOwnDisk(burst, tmp_path / "disks")
        wid = main.worktree_id(str(worktree))
        launched = burst.run()
        assert launched.exit_code == 0, launched.output
        assert f"placed on {_HERE}" in _plain(launched.output), launched.output
        machine, run_id = _ended(burst, machines, wid)
        run_dir = machines.disk(_HERE) / wid

        result = _fetch_from(burst, run_dir, f"{wid}:{run_id}")

        out = _plain(result.output)
        assert machine == _HERE
        assert "skipping report pull: cwd is already the run dir" in out, out
        assert _pulls(machines) == set(), machines.after_the_run()
        assert not _marker_on(machines, _HERE, run_id).exists()

    def test_with_the_callers_own_remote_test_host_a_fetch_from_inside_its_run_dir_copies_nothing_into_itself(
        self, box, burst, worktree, tmp_path
    ):
        """Nothing placed: the caller pinned the machine this process is on,
        and still has it pinned for the fetch."""
        _one_server_one_slot(burst)
        burst.monkeypatch.setenv("CASSINI_LOCAL", "1")
        burst.monkeypatch.setenv(runtime.HOST_ENV, _CALLERS_OWN)
        machines = _EachOnItsOwnDisk(burst, tmp_path / "disks", here=_CALLERS_OWN)
        wid = main.worktree_id(str(worktree))
        launched = burst.run()
        assert launched.exit_code == 0, launched.output
        assert "placement skipped" in _plain(launched.output), launched.output
        machine, run_id = _ended(burst, machines, wid)
        run_dir = machines.disk(_CALLERS_OWN) / wid

        result = _fetch_from(burst, run_dir, f"{wid}:{run_id}")

        out = _plain(result.output)
        assert machine == _CALLERS_OWN
        assert "skipping report pull: cwd is already the run dir" in out, out
        assert _pulls(machines) == set(), machines.after_the_run()
        assert not _marker_on(machines, _CALLERS_OWN, run_id).exists()
