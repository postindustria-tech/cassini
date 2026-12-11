"""After a placed run, the per-run commands read the machine it went to (cassini-9rx5.12).

`cassini run` places a full run on a fleet machine (cassini-9rx5.2). Before
this, `cassini status`, `fetch`, `follow`, `logs`, `kill`, `containers` and
`is-live` went on reading REMOTE_TEST_HOST or the single-host default, so an
agent asking about its own placed run read a machine that had never heard of
it: cassini-dche's false-evidence pattern, one command later.

Every test drives the real CLI. A configuration file names the machines,
`CASSINI_FLEET_FAKE` names the world placement observes, and the first step
is a real `cassini run` whose real `launch.launch()` writes the real launch
record; only `start_run()` is faked. Every seam a per-run command reaches the
box through is faked to record `runtime.host()` at the moment it is called,
so a command that routed after its first host read fails here.

The questions an agent asks, and the tests that answer them:

    after a placed run, which machine do my commands read?   the one it went to
    and do they say where that came from?                    yes, on a line of their own
    can I still pick the host myself?                        REMOTE_TEST_HOST wins
    and when this machine has no record of a launch?         the default, said so
    and after a slice on another machine?                    still the full run's
    and without a fleet file?                                nothing changes
    does the run banner say the fleet chose the host?        yes, never REMOTE_TEST_HOST
    can a second run launch elsewhere while the first
    run's machine cannot be read?                            no, it refuses
    two full runs on two machines, and I name one?           that run's machine
    and by the prefix the RUN column shows?                  that run's machine
    and by a prefix both runs share?                         refused, naming both
    and I name neither?                                      the newest's, and which run it is
    and by a prefix of a run the box no longer shows?        its machine, with no HOST CHANGED
    is whoever chose the host said, and said once?           yes, REMOTE_TEST_HOST included
    does code handed a host reach that host?                 yes, and never with another's socket

The host a per-run command reads is decided in one place,
`main.resolve_run_host()`, and every per-run command reaches it through one
preamble, `main._per_run()` (cassini-2i57.6;
tests/test_guards_per_run_commands_read_the_launched_host.py).
"""

from __future__ import annotations

import itertools
import json
import os
import re
import subprocess
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from cassini import launch as launch_mod
from cassini import launchstamp, lifecycle, main, manifest, model, profile, runtime
from cassini import sync as sync_mod
from cassini.fleet import placement
from tests.fleet_box import FakeBoxes
from tests.fleet_world import IDLE, World, busy, server
from tests.test_a_shown_run_id_resolves import _run as _supervised_run
from tests.test_fleet_placement import PERMANENT, POOL, TWO_MORE, _FakeTime

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

# The machine placement chooses in the default world below: the most free
# slots, and never the single-host default (worker-vm) or worker-a-vm, the
# value REMOTE_TEST_HOST carries throughout the rest of the suite.
X = "example-c-vm"
WORLD = {"worker-a-vm": busy(3), "worker-vm": busy(1), X: IDLE, "example-d-vm": busy(1)}

RECORDED = f"'{X}' (where this worktree's last full run launched, recorded on this machine — REMOTE_TEST_HOST unset)"


def _plain(text: str) -> str:
    return " ".join(_ANSI.sub("", text).replace("│", " ").split())


def _fleet_lines(output: str) -> list[str]:
    """What a command said about whose host it reads: its `fleet  :` lines,
    in order, each without the tag and with its whitespace collapsed."""
    lines = [" ".join(_ANSI.sub("", line).split()) for line in output.splitlines()]
    return [line.removeprefix("[sa] ") for line in lines if line.startswith("[sa] fleet :")]


class Routed(World):
    """The fleet world, a repo, and every box seam faked to record the host."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.wid = main.worktree_id(str(tmp_path))
        # (seam, host it was called with), in call order.
        self.reads: list[tuple[str, str]] = []

    def write(self, config: str, machines: dict, servers: list | None = None) -> None:
        """`config` as given, no key file named, and a world of `machines`
        and `servers`."""
        self.make(config, machines, servers or [], keys=False)

    def seam(self, name: str, result=None):
        def fake(*a, **k):
            self.reads.append((name, runtime.host()))
            return result

        return fake

    def hosts(self) -> set[str]:
        assert self.reads, "the command reached none of the faked box seams"
        return {host for _, host in self.reads}

    def invoke(self, *argv: str):
        result = CliRunner().invoke(main.app, list(argv))
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception
        return result

    def placed_run(self, config: str = PERMANENT + TWO_MORE, machines: dict | None = None, servers=None):
        """One real `cassini run --detach` against the world; returns its result."""
        self.write(config, WORLD if machines is None else machines, servers)
        before = dict(os.environ)
        result = self.invoke("run", "--detach")
        assert result.exit_code == 0, result.output
        assert self.reads, "the run reached none of the faked box seams"
        self.reads.clear()
        # The next command is a new process: nothing the run pinned for its
        # own process survives into it. Only the launch record does.
        os.environ.clear()
        os.environ.update(before)
        return result


# cassini-9rx5.18: a Hetzner pool first and an AWS spot pool second.
SPOT_POOL = (
    POOL.replace("[pool]", "[[pool]]")
    + '\n[[pool]]\nname = "spot"\nprovider = "aws"\nprofile = "cassini-fleet"\nmarket = "spot"\n'
    'max_servers = 2\nruns_per_server = 1\nserver_types = ["m7a.12xlarge"]\n'
    'locations = ["eu-central-1a"]\nimage = "cassini-box"\narchive_root = "/srv/fleet-archive"\n'
)


def _placed_on_a_spot_server(world) -> tuple[str, dict]:
    """One placed run on the AWS server spot-1; returns (config, spot-1's record)."""
    config = PERMANENT + SPOT_POOL
    spot = {
        **server("i-0abc0001", "spot-1"),
        "labels": {"cassini.fleet": "ephemeral", "cassini.pool": "spot"},
        "provider": "aws",
    }
    world.placed_run(config, {"worker-a-vm": busy(3), "worker-vm": busy(1), "fleet-spot-1": IDLE}, [spot])
    return config, spot


@pytest.fixture
def world(tmp_path, monkeypatch):
    # Every environment write this test's commands make (placement and
    # routing pin the host for the process) is discarded at teardown, so a
    # host chosen here can never colour another test's reading.
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.delenv(runtime.HOST_ENV, raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(
        main.profile,
        "load",
        lambda root: profile.Profile(
            compose_file="docker-compose.yml", service="tests", run_command=("true",), mem_gb=65.0
        ),
    )
    w = Routed(tmp_path, monkeypatch)

    # The launch: the real launch.launch(), which writes the launch
    # record, around a faked start_run() that reaches no box.
    monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
    monkeypatch.setattr(launch_mod, "start_run", w.seam("start_run", "sa-sup"))
    monkeypatch.setattr(sync_mod, "sync_tree", w.seam("sync_tree"))
    # The unplaced host's memory, which `cassini run` reads before launching
    # there (cassini-9rx5.19): a 196 GB box.
    big_box = lifecycle.top.HostStats(
        cores=40, load1=1.0, load5=1.0, mem_total_gb=196.0, mem_used_gb=49.0, psi_cpu=None
    )
    monkeypatch.setattr(lifecycle.top, "host_stats", w.seam("host_stats", big_box))
    # The machines' own filesystems, where `cassini run` reserves its run
    # slot before it syncs (cassini-9rx5.43; tests/fleet_box.py).
    monkeypatch.setattr(runtime, "run_slot_script", FakeBoxes(tmp_path).run_slot_script)

    # Every seam the per-run commands read the box through.
    monkeypatch.setattr(main.state, "is_live", w.seam("is_live", False))
    monkeypatch.setattr(main.state, "list_runs", w.seam("list_runs", SimpleNamespace(runs={})))
    monkeypatch.setattr(main, "remote_manifest_unchecked", w.seam("remote_manifest_unchecked", None))
    monkeypatch.setattr(main.follow_mod, "follow_supervisor", w.seam("follow_supervisor", 0))
    monkeypatch.setattr(
        main.state, "resolve_supervisor", w.seam("resolve_supervisor", main.state.SupervisorMatch(ids=("cid-1",)))
    )
    monkeypatch.setattr(main.state, "dump_supervisor_logs", w.seam("dump_supervisor_logs", 0))
    monkeypatch.setattr(main.state, "containers_for", w.seam("containers_for", SimpleNamespace(members=[])))
    monkeypatch.setattr(
        main.kill_mod, "kill_supervisor", w.seam("kill_supervisor", main.kill_mod.Killed(supervisors=("sup-1",)))
    )
    return w


# Every per-run command, as an agent types it with no id (this worktree's run).
PER_RUN = [("status",), ("fetch",), ("follow",), ("logs",), ("kill",), ("containers",), ("is-live",)]


class TestEveryPerRunCommandReadsTheMachineThePlacedRunWentTo:
    @pytest.mark.parametrize("argv", PER_RUN, ids=lambda a: a[0])
    def test_it_addresses_that_machine_and_says_where_that_came_from(self, world, argv):
        world.placed_run()
        result = world.invoke(*argv)
        assert world.hosts() == {X}, world.reads
        assert RECORDED in _plain(result.output), result.output

    @pytest.mark.parametrize("argv", PER_RUN, ids=lambda a: a[0])
    def test_an_explicit_id_is_routed_the_same_way(self, world, argv):
        world.placed_run()
        world.invoke(*argv, world.wid)
        assert world.hosts() == {X}, world.reads

    def test_a_run_placed_on_a_temporary_server_is_read_there(self, world):
        world.placed_run(
            PERMANENT + POOL,
            {"worker-a-vm": busy(3), "worker-vm": busy(1), "fleet-burst-1": IDLE},
            [server("101", "burst-1")],
        )
        result = world.invoke("status")
        assert world.hosts() == {"fleet-burst-1"}, world.reads
        assert "'fleet-burst-1' (where this worktree's last full run launched" in _plain(result.output)

    def test_the_status_header_names_the_same_machine_as_its_address_line(self, world):
        world.placed_run()
        out = _plain(world.invoke("status").output)
        assert f"remote : {X}:" in out
        assert f"host : {RECORDED}" in out
        assert "HOST CHANGED" not in out, "the reading IS of the machine it launched on"


class TestRemoteTestHostStillOverrides:
    @pytest.mark.parametrize("argv", PER_RUN, ids=lambda a: a[0])
    def test_the_pinned_host_is_read_and_named_as_pinned(self, world, argv):
        world.placed_run()
        world.monkeypatch.setenv(runtime.HOST_ENV, "worker-vm")
        result = world.invoke(*argv)
        assert world.hosts() == {"worker-vm"}, world.reads
        out = _plain(result.output)
        assert "recorded on this machine —" not in out
        assert "'worker-vm' (from REMOTE_TEST_HOST)" in out, out

    @pytest.mark.parametrize("argv", PER_RUN, ids=lambda a: a[0])
    def test_it_is_said_once_as_the_callers_own_choice(self, world, argv):
        """cassini-2i57.6: whoever chose the host is said once, before
        anything is read. REMOTE_TEST_HOST was said by nothing here, so a
        `kill` or `logs` of a run recorded on another machine never said that
        the caller's own variable had won over the record."""
        world.placed_run()
        world.monkeypatch.setenv(runtime.HOST_ENV, "worker-vm")
        lines = _fleet_lines(world.invoke(*argv).output)
        assert lines == ["fleet : reading 'worker-vm' (from REMOTE_TEST_HOST)"], lines

    def test_status_says_the_pinned_host_is_not_where_the_run_went(self, world):
        world.placed_run()
        world.monkeypatch.setenv(runtime.HOST_ENV, "worker-vm")
        out = _plain(world.invoke("status").output)
        assert "'worker-vm' (from REMOTE_TEST_HOST)" in out
        assert "HOST CHANGED" in out and X in out


class TestWithNoRecordTheDefaultIsReadAndSaidToBeOne:
    @pytest.mark.parametrize("argv", PER_RUN, ids=lambda a: a[0])
    def test_a_worktree_this_machine_never_launched_reads_the_default(self, world, argv):
        world.write(PERMANENT + TWO_MORE, WORLD)
        result = world.invoke(*argv)
        assert world.hosts() == {runtime.DEFAULT_HOST}, world.reads
        out = _plain(result.output)
        assert f"no full run of {world.wid} is recorded on this machine" in out
        assert f"'{runtime.DEFAULT_HOST}' (default — REMOTE_TEST_HOST unset)" in out


class TestWithoutAFleetFileNothingChanges:
    @pytest.mark.parametrize("argv", PER_RUN, ids=lambda a: a[0])
    def test_the_single_host_is_read_whatever_the_record_says(self, world, argv, tmp_path):
        world.placed_run()
        world.monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(tmp_path / "absent.toml"))
        result = world.invoke(*argv)
        assert world.hosts() == {runtime.DEFAULT_HOST}, world.reads
        assert "fleet  :" not in result.output and "recorded on this machine —" not in result.output


class TestThePlacedRunsOwnBannerSaysTheFleetChoseItsHost:
    def test_the_banner_never_names_a_placed_host_as_requested(self, world):
        out = _plain(world.placed_run().output)
        assert f"offloading to '{X}' (placed by the fleet — REMOTE_TEST_HOST unset)" in out
        assert "(from REMOTE_TEST_HOST)" not in out


class TestASecondRunWaitsForItsMachineRatherThanLaunchingElsewhere:
    """The first run may still be live on a machine placement cannot read, and
    an unreadable machine shows no live runs, so the in-flight check cannot
    see it there."""

    def _second_run(self, world, machines: dict, *argv: str, servers=None, config=PERMANENT + TWO_MORE):
        world.write(config, machines, servers)
        return world.invoke("run", "--detach", *argv)

    def test_an_unreachable_recorded_machine_refuses_with_nothing_synced(self, world):
        world.placed_run()
        result = self._second_run(world, {**WORLD, X: {"unreachable": "ssh: connect timed out"}})
        assert result.exit_code == 2, result.output
        assert world.reads == [], "nothing may be synced, checked or launched on another machine"
        out = _plain(result.output)
        assert X in out and "ssh: connect timed out" in out
        assert "REMOTE_TEST_HOST" in out

    def test_a_partial_reading_of_the_recorded_machine_refuses_too(self, world):
        world.placed_run()
        partial = {"top_once": {**IDLE["top_once"], "poll_complete": "no"}}
        result = self._second_run(world, {**WORLD, X: partial})
        assert result.exit_code == 2, result.output
        assert world.reads == []

    def test_it_refuses_at_once_instead_of_waiting_for_capacity(self, world, monkeypatch):
        world.placed_run()
        clock = _FakeTime()
        monkeypatch.setattr(placement, "time", clock)
        machines = {"worker-a-vm": busy(3), "worker-vm": busy(1), "example-d-vm": busy(2)}
        result = self._second_run(world, {**machines, X: {"unreachable": "ssh: connect timed out"}})
        assert result.exit_code == 2, result.output
        assert clock.sleeps == []
        assert world.reads == []

    def test_attach_if_running_cannot_say_no_run_is_in_flight_either(self, world):
        world.placed_run()
        result = self._second_run(world, {**WORLD, X: {"unreachable": "ssh: connect timed out"}}, "--attach-if-running")
        assert result.exit_code == 2, result.output
        assert world.reads == []

    def test_a_readable_recorded_machine_with_no_live_run_is_placed_normally(self, world):
        world.placed_run()
        result = self._second_run(world, {**WORLD, X: busy(2), "example-d-vm": IDLE})
        assert result.exit_code == 0, result.output
        assert {host for name, host in world.reads if name == "start_run"} == {"example-d-vm"}

    def test_a_temporary_server_that_no_longer_exists_cannot_hold_a_run(self, world):
        world.placed_run(
            PERMANENT + POOL,
            {"worker-a-vm": busy(3), "worker-vm": busy(1), "fleet-burst-1": IDLE},
            [server("101", "burst-1")],
        )
        result = self._second_run(world, {"worker-a-vm": busy(2), "worker-vm": busy(1)}, config=PERMANENT + POOL)
        assert result.exit_code == 0, result.output
        assert {host for name, host in world.reads if name == "start_run"} == {"worker-a-vm"}

    def test_a_temporary_server_the_provider_could_not_list_refuses(self, world):
        world.placed_run(
            PERMANENT + POOL,
            {"worker-a-vm": busy(3), "worker-vm": busy(1), "fleet-burst-1": IDLE},
            [server("101", "burst-1")],
        )
        # A server record the provider cannot parse: the listing fails, and
        # the pool is reported as unlisted rather than empty.
        unlisted = [{"id": "101", "labels": {"cassini.fleet": "ephemeral", "cassini.pool": "burst"}}]
        result = self._second_run(
            world, {"worker-a-vm": busy(2), "worker-vm": busy(1)}, servers=unlisted, config=PERMANENT + POOL
        )
        assert result.exit_code == 2, result.output
        assert world.reads == []
        assert "fleet-burst-1" in _plain(result.output)

    def test_only_the_recorded_servers_own_pool_being_unlisted_refuses(self, world):
        """cassini-9rx5.18: the run went to an AWS server, since deleted, and
        now the Hetzner pool cannot be listed. The AWS pool's listing shows
        the server is gone, so it holds no run, and the run is placed."""
        config, _ = _placed_on_a_spot_server(world)
        world.write(config, {"worker-a-vm": busy(2), "worker-vm": busy(1)}, [])
        unlisted = json.loads(world.path.read_text())
        unlisted["list_errors"] = {"burst": "HTTP 503 from the API"}
        world.path.write_text(json.dumps(unlisted))
        result = world.invoke("run", "--detach")
        assert result.exit_code == 0, result.output
        assert {host for name, host in world.reads if name == "start_run"} == {"worker-a-vm"}

    def test_the_recorded_servers_own_pool_being_unlisted_refuses(self, world):
        config, spot = _placed_on_a_spot_server(world)
        world.write(config, {"worker-a-vm": busy(2), "worker-vm": busy(1)}, [spot])
        unlisted = json.loads(world.path.read_text())
        unlisted["list_errors"] = {"spot": "RequestLimitExceeded"}
        world.path.write_text(json.dumps(unlisted))
        result = world.invoke("run", "--detach")
        assert result.exit_code == 2, result.output
        assert world.reads == []
        assert "fleet-spot-1" in _plain(result.output)

    def test_it_reserves_nothing_and_stamps_nothing_on_another_machine(self, world, tmp_path, monkeypatch):
        """cassini-2i57.11: the refusal comes before the reservation and the
        stamps. A run that may still be live on spot-1 is answered by nothing
        on spot-2, which has room: no slot held there, no clock restarted."""
        config, spot = _placed_on_a_spot_server(world)
        boxes = FakeBoxes(tmp_path / "after")
        monkeypatch.setattr(runtime, "run_slot_script", boxes.run_slot_script)
        spot_2 = {**spot, **server("i-0abc0002", "spot-2"), "labels": spot["labels"], "provider": "aws"}
        machines = {
            "worker-a-vm": busy(3),
            "worker-vm": busy(1),
            "fleet-spot-1": {"unreachable": "ssh: connect timed out"},
            "fleet-spot-2": IDLE,
        }
        world.write(config, machines, [spot, spot_2])

        result = world.invoke("run", "--detach")

        assert result.exit_code == 2, result.output
        assert world.reads == []
        assert boxes.calls == [], f"a slot was reserved for a run that may still be live elsewhere: {boxes.calls}"
        labels = world.servers()["spot-2"]["labels"]
        assert "cassini.seen-at" not in labels and "cassini.busy-at" not in labels, labels

    def test_remote_test_host_still_launches_where_the_caller_said(self, world):
        world.placed_run()
        world.monkeypatch.setenv(runtime.HOST_ENV, "worker-vm")
        result = self._second_run(world, {**WORLD, X: {"unreachable": "ssh: connect timed out"}})
        assert result.exit_code == 0, result.output
        assert {host for name, host in world.reads if name == "start_run"} == {"worker-vm"}


class TestASliceDoesNotRedirectThePerRunCommandsAwayFromAPlacedFullRun:
    """cassini-9rx5.14. `cassini test` launches through the same
    `lifecycle.launch()` as `cassini run`, so it wrote the same launch record,
    naming the slice's own machine. A slice after a placed full run then sent
    `status`, `follow`, `logs` and `kill` to the slice's machine, which never
    saw the full run."""

    def _slice(self, world, pinned: str | None):
        """One real `cassini test unit`, on `pinned` or on the single-host default."""
        world.monkeypatch.setattr(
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
        before = dict(os.environ)
        if pinned is not None:
            os.environ[runtime.HOST_ENV] = pinned
        result = world.invoke("test", "unit")
        launched_on = {host for name, host in world.reads if name == "start_run"}
        assert launched_on == {pinned or runtime.DEFAULT_HOST}, result.output
        world.reads.clear()
        os.environ.clear()
        os.environ.update(before)
        return result

    @pytest.mark.parametrize("slice_host", [None, "worker-a-vm"], ids=["slice-on-default", "slice-pinned"])
    @pytest.mark.parametrize("argv", PER_RUN, ids=lambda a: a[0])
    def test_the_per_run_commands_still_read_the_full_runs_machine(self, world, argv, slice_host):
        world.placed_run()
        self._slice(world, slice_host)
        result = world.invoke(*argv)
        assert world.hosts() == {X}, world.reads
        assert RECORDED in _plain(result.output), result.output

    def test_status_of_the_recorded_full_run_does_not_claim_its_host_changed_after_a_slice(self, world):
        """The launch record names the full run we are reading; a later slice
        on another host does not change that full run's identity or host."""
        world.placed_run()
        self._slice(world, "worker-a-vm")
        out = _plain(world.invoke("status").output)
        assert f"host : {RECORDED}" in out
        assert "HOST CHANGED" not in out

    def test_a_second_run_still_refuses_while_the_full_runs_machine_is_unreadable(self, world):
        """That refusal is about a FULL run that may still be live; a slice on a
        readable machine must not make placement forget where that run went."""
        world.placed_run()
        self._slice(world, None)
        world.write(PERMANENT + TWO_MORE, {**WORLD, X: {"unreachable": "ssh: connect timed out"}})
        result = world.invoke("run", "--detach")
        assert result.exit_code == 2, result.output
        assert world.reads == []
        assert X in _plain(result.output)

    def test_a_later_full_run_moves_the_record(self, world):
        """Non-vacuity: the full-run record is not frozen at the first run."""
        world.placed_run()
        self._slice(world, "worker-a-vm")
        world.placed_run(machines={**WORLD, X: busy(2), "example-d-vm": IDLE})
        world.invoke("status")
        assert world.hosts() == {"example-d-vm"}, world.reads

    @pytest.mark.parametrize("argv", PER_RUN, ids=lambda a: a[0])
    def test_a_worktree_with_only_a_slice_reads_the_default_and_says_why(self, world, argv):
        """No full run was placed, so there is no placed machine to go to; the
        slice's own machine is not one, and is not claimed as one."""
        world.write(PERMANENT + TWO_MORE, WORLD)
        self._slice(world, "worker-a-vm")
        result = world.invoke(*argv)
        assert world.hosts() == {runtime.DEFAULT_HOST}, world.reads
        assert f"no full run of {world.wid} is recorded on this machine" in _plain(result.output)


class TestTwoFullRunsOfOneWorktreeOnTwoMachinesKeepTheirOwnMachines:
    """cassini-9rx5.35. The launch record was keyed by worktree, so a second
    full run placed on another machine overwrote where the first one went, and
    `status`, `logs` and `kill` naming the first run read the second's machine.
    It is keyed by run id now: each named run is read where it launched, and a
    bare id reads the newest run and says which one that is.

    A run is named by its full id or by the prefix the RUN column shows, which
    names the one recorded full run it is a prefix of (cassini-c7vj); a prefix
    two recorded runs share names neither, and is refused."""

    Y = "example-d-vm"

    @pytest.fixture
    def two_runs(self, world):
        """(run id on X, run id on Y): two real placed runs, X first."""
        return self._place_two(world)

    @pytest.fixture
    def twin_runs(self, world):
        """(run id on X, run id on Y): two real placed runs, X first, whose ids
        share the eight characters the RUN column shows."""
        minted = itertools.count(1)
        world.monkeypatch.setattr(
            main, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=f"abcdef12{next(minted):024x}"))
        )
        return self._place_two(world)

    def _place_two(self, world) -> tuple[str, str]:
        launched: list[tuple[str, str]] = []

        def start_run(*a, **k):
            world.reads.append(("start_run", runtime.host()))
            launched.append((k["run_id"], runtime.host()))
            return "sa-sup"

        world.monkeypatch.setattr(launch_mod, "start_run", start_run)
        world.placed_run()
        world.placed_run(machines={**WORLD, X: busy(2), self.Y: IDLE})
        (first, on_first), (second, on_second) = launched
        assert (on_first, on_second) == (X, self.Y), launched
        return first, second

    @staticmethod
    def _invoke(world, *argv: str):
        """One command as its own process: what it pins for itself is gone after."""
        before = dict(os.environ)
        try:
            return world.invoke(*argv)
        finally:
            os.environ.clear()
            os.environ.update(before)

    def _kills(self, world) -> list[tuple[str, str | None]]:
        """(host, run_id) of every kill_supervisor call the next command makes."""
        calls: list[tuple[str, str | None]] = []

        def kill_supervisor(observer, mutator, wid, *, run_id=None, force=False):
            world.reads.append(("kill_supervisor", runtime.host()))
            calls.append((runtime.host(), run_id))
            return main.kill_mod.Killed(supervisors=("sup-1",))

        world.monkeypatch.setattr(main.kill_mod, "kill_supervisor", kill_supervisor)
        return calls

    @pytest.mark.parametrize("argv", [a for a in PER_RUN if a != ("is-live",)], ids=lambda a: a[0])
    def test_each_named_run_is_read_on_its_own_machine(self, world, two_runs, argv):
        """`is-live` takes a worktree id, not a run's, so it has no named form."""
        first, second = two_runs
        for run_id, machine in ((first, X), (second, self.Y)):
            world.reads.clear()
            result = self._invoke(world, *argv, f"{world.wid}:{run_id}")
            assert world.hosts() == {machine}, (run_id, world.reads)
            assert f"'{machine}' (where run {run_id} launched, recorded on this machine" in _plain(result.output)

    def test_kill_of_a_named_run_stops_that_run_on_its_machine(self, world, two_runs):
        first, second = two_runs
        calls = self._kills(world)
        self._invoke(world, "kill", f"{world.wid}:{first}")
        self._invoke(world, "kill", f"{world.wid}:{second}")
        assert calls == [(X, first), (self.Y, second)]

    def test_status_of_the_older_run_on_its_own_machine_warns_of_no_host_change(self, world, two_runs):
        first, _ = two_runs
        out = _plain(world.invoke("status", f"{world.wid}:{first}").output)
        assert f"remote : {X}:" in out
        assert "HOST CHANGED" not in out, "the reading IS of the machine that run launched on"

    @pytest.mark.parametrize("argv", PER_RUN, ids=lambda a: a[0])
    def test_no_id_reads_the_newest_run_and_says_which(self, world, two_runs, argv):
        first, second = two_runs
        out = _plain(world.invoke(*argv).output)
        assert world.hosts() == {self.Y}, world.reads
        assert RECORDED.replace(X, self.Y) in out
        assert f"newest full run of {world.wid} recorded on this machine: {second}" in out
        assert f"{world.wid}:{first}" in out and f"'{X}'" in out, "the other run's machine is named"

    @pytest.mark.parametrize("argv", [a for a in PER_RUN if a != ("is-live",)], ids=lambda a: a[0])
    def test_a_named_run_this_machine_never_recorded_reads_the_default_and_says_so(self, world, two_runs, argv):
        """Never the machine of another recorded run of the worktree: an id
        that is not recorded is not stood in for. Said once."""
        result = self._invoke(world, *argv, f"{world.wid}:feedface")
        assert world.hosts() == {runtime.DEFAULT_HOST}, world.reads
        assert _fleet_lines(result.output) == [
            f"fleet : no full run feedface of {world.wid} is recorded on this machine; "
            f"reading '{runtime.DEFAULT_HOST}' (default — REMOTE_TEST_HOST unset)"
        ], result.output

    @pytest.mark.parametrize("argv", [a for a in PER_RUN if a != ("is-live",)], ids=lambda a: a[0])
    def test_a_named_runs_record_is_said_once(self, world, two_runs, argv):
        first, _ = two_runs
        result = self._invoke(world, *argv, model.RunKey(world.wid, first).shown)
        assert _fleet_lines(result.output) == [
            f"fleet : reading '{X}' (where run {first} launched, recorded on this machine — REMOTE_TEST_HOST unset)"
        ], result.output

    @pytest.mark.parametrize("argv", PER_RUN, ids=lambda a: a[0])
    def test_the_newest_runs_record_is_said_once_with_the_run_elsewhere(self, world, two_runs, argv):
        first, second = two_runs
        result = self._invoke(world, *argv)
        assert _fleet_lines(result.output) == [
            f"fleet : reading '{self.Y}' (where this worktree's last full run launched, recorded on this machine "
            "— REMOTE_TEST_HOST unset)",
            f"fleet : newest full run of {world.wid} recorded on this machine: {second}",
            f"fleet : also recorded: {world.wid}:{first} on '{X}'; name it to read that machine",
        ], result.output

    def test_a_shown_prefix_of_a_run_the_box_no_longer_shows_warns_of_no_host_change(self, world, two_runs):
        """The poll of the run's own machine no longer shows it and no root's
        record names it, so status's completion leaves the prefix as typed.
        The HOST CHANGED check then found no launch record under a prefix and
        compared with the worktree's last launch, the newer run's machine:
        it warned that the reading was of the wrong machine while reading the
        right one. The prefix is completed against the launch record there
        too (cassini-2i57.6)."""
        first, _ = two_runs
        out = _plain(self._invoke(world, "status", model.RunKey(world.wid, first).shown).output)
        assert world.hosts() == {X}, world.reads
        assert f"remote : {X}:" in out
        assert "HOST CHANGED" not in out, "the reading IS of the machine that run launched on"

    @pytest.mark.parametrize("argv", [a for a in PER_RUN if a != ("is-live",)], ids=lambda a: a[0])
    def test_the_prefix_the_run_column_shows_reads_that_runs_machine(self, world, two_runs, argv):
        """`cassini top` shows eight characters of a run id, and every command
        resolves that prefix back to the run (cassini-c7vj). The launch record
        it names is read the way a full id's is, so the command's own
        completion of the prefix then polls the machine that run went to."""
        first, second = two_runs
        for run_id, machine in ((first, X), (second, self.Y)):
            shown = model.RunKey(world.wid, run_id).shown
            assert run_id not in shown, "the RUN column's form must be a prefix, not the full id"
            world.reads.clear()
            result = self._invoke(world, *argv, shown)
            assert world.hosts() == {machine}, (shown, world.reads)
            assert f"'{machine}' (where run {run_id} launched, recorded on this machine" in _plain(result.output)

    def test_kill_of_a_shown_prefix_stops_that_run_on_its_machine(self, world, two_runs):
        """The prefix is completed against the poll of the machine the launch
        record names, so the kill reaches that machine scoped to the full id.
        A poll of any other machine shows neither run, and the kill would be
        scoped to the bare prefix, which no container carries."""
        first, second = two_runs
        live_on = {X: first, self.Y: second}

        def list_runs(observer):
            world.reads.append(("list_runs", runtime.host()))
            run_id = live_on.get(runtime.host())
            runs = [_supervised_run(world.wid, run_id)] if run_id else []
            return SimpleNamespace(runs={str(model.RunKey(world.wid, r.run_id)): r for r in runs})

        world.monkeypatch.setattr(main.state, "list_runs", list_runs)
        calls = self._kills(world)
        for run_id in (first, second):
            self._invoke(world, "kill", model.RunKey(world.wid, run_id).shown)
        assert calls == [(X, first), (self.Y, second)]

    @pytest.mark.parametrize("argv", [a for a in PER_RUN if a != ("is-live",)], ids=lambda a: a[0])
    def test_a_prefix_two_recorded_runs_share_exits_2_naming_both(self, world, twin_runs, argv):
        """No machine is chosen for a prefix that singles out no run: either
        choice would read, or kill, on the machine of a run the caller may not
        have meant. Refused as the poll's own completion refuses one."""
        first, second = twin_runs
        shown = model.RunKey(world.wid, first).shown
        assert shown == model.RunKey(world.wid, second).shown, "the two runs must share the RUN column's prefix"
        result = self._invoke(world, *argv, shown)
        assert result.exit_code == 2, result.output
        assert world.reads == [], "no machine may be read for either run"
        out = _plain(result.output)
        assert first in out and second in out, out

    @pytest.mark.parametrize("which", ["recorded", "unrecorded"])
    def test_is_live_refuses_a_named_run_with_its_own_code_and_reads_no_machine(self, world, two_runs, which):
        """`is-live` answers for a worktree: 0 a run of it is live, 1 none
        is, 2 the daemon could not be asked, which bin/salesagent-remote-run
        reads as unknown and refuses on. A run's form (`wid:run`) once went
        through the per-run preamble, and a named run was answered for the
        whole worktree (cassini-2i57.6's review). It takes a bare worktree id
        only, and refuses any other form with 64 (EX_USAGE) before it reads
        anything (cassini-2i57.13)."""
        first, _ = two_runs
        named = f"{world.wid}:{first}" if which == "recorded" else f"{world.wid}:feedface"
        result = self._invoke(world, "is-live", named)
        assert result.exit_code == 64, result.output
        assert world.reads == [], "no machine may be read for a named run"
        assert named in _plain(result.output), result.output

    def test_is_live_of_a_prefix_two_runs_share_exits_64_not_2(self, world, twin_runs):
        """2 would read as "could not verify the daemon" to the wrapper."""
        result = self._invoke(world, "is-live", model.RunKey(world.wid, twin_runs[0]).shown)
        assert result.exit_code == 64, result.output
        assert world.reads == [], "no machine may be read for a named run"

    def test_is_live_of_a_bare_worktree_id_still_answers_for_the_worktree(self, world, two_runs):
        world.monkeypatch.setattr(main.state, "is_live", world.seam("is_live", True))
        assert self._invoke(world, "is-live", world.wid).exit_code == 0

    def test_a_second_run_refuses_while_the_newest_runs_machine_is_unreadable(self, world, two_runs):
        world.write(PERMANENT + TWO_MORE, {**WORLD, self.Y: {"unreachable": "ssh: connect timed out"}})
        result = world.invoke("run", "--detach")
        assert result.exit_code == 2, result.output
        assert world.reads == []
        assert self.Y in _plain(result.output)


class TestTheTransportReachesTheHostItIsHanded:
    """cassini-2i57.6. `runtime.run_remote()` took no host: it read
    REMOTE_TEST_HOST, so code that had to ask a machine other than the
    process's own rewrote the variable around the call (main's `_asking`).
    The host is a parameter now, as `sync.rsync_pull_tree()`'s already was.

    The daemon address that `pin_docker` prepends is still derived per
    process, from the process's own host, so a pinned command sent to a named
    host would run there against another machine's socket. That combination
    is refused before anything runs, until cassini-ry7g derives the address
    per host.

    `subprocess.run` is faked one layer below the function under test, as in
    tests/test_workload_target.py: the argv is the fact, and nothing reaches
    a network."""

    @pytest.fixture
    def argvs(self, monkeypatch):
        seen: list[list[str]] = []

        def run(argv, **_):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(runtime.subprocess, "run", run)
        monkeypatch.setenv(runtime.HOST_ENV, "a")
        return seen

    @pytest.mark.parametrize("local", ["0", "1"], ids=["off-box", "on-box"])
    def test_a_named_host_is_reached_over_ssh_whatever_remote_test_host_says(self, argvs, monkeypatch, local):
        """On the workload host too: `bash -c` there runs on the process's
        own host, which is not the one named."""
        monkeypatch.setenv("CASSINI_LOCAL", local)
        runtime.ensure_box_directory("/tmp/probe", host="b")
        assert argvs == [["ssh", *runtime._SSH_BOUNDS, "b", "mkdir -p /tmp/probe"]]

    @pytest.mark.parametrize(
        ("local", "argv"),
        [
            ("0", ["ssh", *runtime._SSH_BOUNDS, "a", "mkdir -p /tmp/probe"]),
            ("1", ["bash", "-c", "mkdir -p /tmp/probe"]),
        ],
    )
    def test_no_host_named_or_the_processs_own_reads_as_before(self, argvs, monkeypatch, local, argv):
        monkeypatch.setenv("CASSINI_LOCAL", local)
        runtime.probe_box_socket(timeout=30)
        runtime.run_slot_script(("list", "/tmp/probe"), host="a", timeout=60)
        assert len(argvs) == 2
        assert [args[:-1] for args in argvs] == [argv[:-1], argv[:-1]]
        assert "docker.sock" in argvs[0][-1]
        assert argvs[1][-1] == "python3 - list /tmp/probe"

    @pytest.mark.parametrize("pinned", [{}, {"pin_docker": True}], ids=["by-default", "asked"])
    def test_a_named_host_with_the_daemon_pin_is_refused_before_anything_runs(self, argvs, monkeypatch, pinned):
        monkeypatch.setenv("CASSINI_LOCAL", "0")
        with pytest.raises(TypeError):
            runtime.read_box_file("docker ps", expand_tilde=False, host="b", **pinned)
        assert argvs == []


class TestBareRunIds:
    def test_an_explicit_host_still_wins_for_a_bare_run_id(self, world):
        world.placed_run()
        [record] = launchstamp.full_runs(world.wid)
        world.monkeypatch.setenv(runtime.HOST_ENV, "operator-chosen")
        world.invoke("status", record.run_id)
        assert world.hosts() == {"operator-chosen"}

    def test_an_exact_record_wins_over_another_runs_longer_prefix(self, world):
        launchstamp.record("sa-first", "first", run_id="abcdef121111", full_run=True)
        launchstamp.record("sa-other", "other", run_id="abcdef1211112222", full_run=True)
        assert launchstamp.find("abcdef121111") == model.RunKey("sa-first", "abcdef121111")

    def test_status_by_bare_id_reports_the_live_runs_identity(self, world):
        world.placed_run()
        [record] = launchstamp.full_runs(world.wid)
        run = _supervised_run(world.wid, record.run_id)
        world.monkeypatch.setattr(
            main.state,
            "list_runs",
            world.seam(
                "list_runs",
                model.PollStatus(
                    model.Reading.YES,
                    model.Reading.YES,
                    1,
                    run.observed_at,
                    {str(model.RunKey(world.wid, record.run_id)): run},
                ),
            ),
        )
        result = world.invoke("status", "--json", record.run_id[:8])
        payload = json.loads(result.stdout)
        assert payload["state"] == "running", result.output
        assert payload["run_id"] == record.run_id
        assert world.hosts() == {X}

    @pytest.mark.parametrize("command", ["status", "fetch", "follow", "logs", "kill", "containers"])
    @pytest.mark.parametrize("prefix", [False, True], ids=["full-id", "prefix"])
    def test_recorded_id_routes_without_a_worktree_prefix_or_matching_cwd(self, world, command, prefix):
        world.placed_run()
        [record] = launchstamp.full_runs(world.wid)
        world.monkeypatch.setattr(main.repo, "repo_root", lambda: "/another/worktree")
        named = record.run_id[:8] if prefix else record.run_id
        result = world.invoke(command, named)
        assert world.hosts() == {X}, result.output
        assert f"where run {record.run_id} launched" in _plain(result.output)

    def test_a_raw_run_id_scopes_kill_to_the_full_id_even_without_containers(self, world):
        world.placed_run()
        [record] = launchstamp.full_runs(world.wid)
        killed = []

        def kill_run(observer, mutator, wid, **kwargs):
            killed.append((wid, kwargs["run_id"], runtime.host()))
            return SimpleNamespace(verdict=SimpleNamespace(lines=[], ok=True))

        world.monkeypatch.setattr(main.kill_mod, "kill_run", kill_run)
        result = world.invoke("kill", record.run_id[:8])
        assert result.exit_code == 0, result.output
        assert killed == [(world.wid, record.run_id, X)]

    def test_a_prefix_shared_by_different_worktrees_is_refused_before_any_host_read(self, world):
        world.placed_run()
        launchstamp.record("sa-other", "elsewhere", run_id="abcdef121111", full_run=True)
        launchstamp.record(world.wid, X, run_id="abcdef122222", full_run=True)
        result = world.invoke("status", "abcdef12")
        assert result.exit_code == 2, result.output
        assert world.reads == []
        assert "abcdef121111" in result.output and "abcdef122222" in result.output

    def test_newest_recorded_id_survives_an_empty_poll_for_status(self, world):
        world.placed_run()
        [record] = launchstamp.full_runs(world.wid)
        per_run = main._per_run(None)
        assert per_run.target().asked == record.run_id

    def test_no_argument_status_grades_the_finished_record_after_containers_are_gone(self, world):
        world.placed_run()
        [record] = launchstamp.full_runs(world.wid)
        finished = manifest.Manifest(run_id=record.run_id, wid=world.wid, suites=(), exit_code=1, executed=0)
        remote = SimpleNamespace(
            worktree="", branch="", **{field.name: getattr(finished, field.name) for field in main.fields(finished)}
        )
        world.monkeypatch.setattr(main, "remote_manifest_unchecked", world.seam("remote_manifest_unchecked", remote))
        world.monkeypatch.setattr(main, "remote_manifest_verified", world.seam("remote_manifest_verified", finished))

        def pull(dest, root, **kwargs):
            manifest.write(root, finished)
            return main.results.PullResult(False, True)

        world.monkeypatch.setattr(main.results, "pull_reports", pull)
        result = world.invoke("status", "--json")
        payload = json.loads(result.stdout)
        assert payload["state"] == "finished", result.output
        assert payload["run_id"] == record.run_id
        assert payload["outcome"] == "provisioning_failed"

    def test_a_reclaimed_runs_json_keeps_its_named_identity(self, world):
        _placed_on_a_spot_server(world)
        [record] = launchstamp.full_runs(world.wid)
        world.monkeypatch.setattr(main.fleet_service, "reclaimed", lambda alias, **kwargs: "provider reclaimed it")
        result = world.invoke("status", "--json", record.run_id)
        payload = json.loads(result.stdout)
        assert payload["state"] == "reclaimed", result.output
        assert payload["run_id"] == record.run_id
        assert payload["wid"] == world.wid
        assert world.reads == [], "a reclaimed machine must not be polled"


@pytest.mark.parametrize("wrong", [None, "wid", "run_id", "server", "pool", "to", "server_id"])
def test_a_gone_servers_reclaim_requires_an_exact_journal_witness(world, wrong):
    config, spot = _placed_on_a_spot_server(world)
    [record] = launchstamp.full_runs(world.wid)
    world.write(config, {"worker-a-vm": busy(3), "worker-vm": busy(1)}, [])
    witness = {
        "event": "transition",
        "entity": "run",
        "from": "live",
        "to": "reclaimed",
        "server": "spot-1",
        "server_id": spot["id"],
        "pool": "spot",
        "wid": world.wid,
        "run_id": record.run_id,
    }
    if wrong is not None:
        witness[wrong] = None if wrong == "server_id" else "different"
    world.seed_journal(
        {
            "event": "transition",
            "entity": "server",
            "server": "spot-1",
            "server_id": spot["id"],
            "pool": "spot",
            "to": "gone",
            "reading": {"reclaim": True},
        },
        witness,
    )
    result = world.invoke("status", "--json", record.run_id)
    payload = json.loads(result.stdout)
    if wrong is None:
        assert payload["state"] == "reclaimed", result.output
        assert payload["run_id"] == record.run_id
        assert "journal witnessed" in payload["cause"]
        assert world.reads == []
    else:
        assert payload["state"] == "unknown", result.output
        assert payload["run_id"] == record.run_id
        assert "completion is unknown" in payload["cause"]
