"""`cassini run` places a full run on the fleet when no host is pinned (cassini-9rx5.2).

Every test drives the real `cassini run` command. A configuration file names
the machines and `CASSINI_FLEET_FAKE` names the world each machine's
`cassini top --once` reading comes from, so the service, the domain and the
parser are the ones a live command uses. The launch itself is faked at the
seam tests/test_admission_refuses_when_memory_short.py already uses
(`main.lifecycle.launch`, `main.state.is_live`, `sync_mod.sync_tree`), and
each fake records `runtime.host()` at the moment it is called: placement only
works if it has set the host BEFORE the first of them reads it.

The questions an operator asks, and the tests that answer them:

    where does my run go?                    the permanent machine with room
    and when the permanent machines are full? a ready temporary server
    can it land on a machine it cannot read? never
    and when nothing has room?               it waits, then exits 2 naming the fleet
    can I still pick the host myself?        REMOTE_TEST_HOST skips placement
    and without a fleet file?                nothing changes
    how many workers does it start there?    the chosen machine's env table
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from cassini import lifecycle, main, profile, runtime
from cassini import sync as sync_mod
from cassini.fleet import placement
from tests.fleet_box import FakeBoxes
from tests.fleet_world import IDLE, busy, server, top_once

# tests/test_fleet_slot_reservations.py imports `_busy` from here; it is
# edited in parallel (cassini-2i57.25), and moves to fleet_world's `busy`
# once both have landed.
_busy = busy


PERMANENT = """
[[machine]]
name = "worker-a-vm"
max_runs = 3

[[machine]]
name = "worker-vm"
max_runs = 1
"""

# Two more permanent machines, so a test's expected choice is never the
# single-host default (worker-vm) that an ignored placement would also give.
TWO_MORE = """
[[machine]]
name = "example-c-vm"
max_runs = 2

[[machine]]
name = "example-d-vm"
max_runs = 2
"""

POOL = """
[pool]
name = "burst"
max_servers = 3
runs_per_server = 2
server_types = ["ccx63"]
locations = ["hel1"]
image = "cassini-box"
archive_root = "/srv/fleet-archive"
"""


class _FakeTime:
    """Stands in for the `time` module the service waits with: `sleep` moves
    the clock instead of blocking, and can change the world between polls."""

    def __init__(self, on_sleep=None) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []
        self._on_sleep = on_sleep

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self._on_sleep is not None:
            self._on_sleep(len(self.sleeps))


def wait_clock(monkeypatch, clock: _FakeTime | None = None) -> _FakeTime:
    """Make `clock` (a fresh _FakeTime when None) the time `cassini run`'s
    placement wait reads and sleeps on, and return it."""
    clock = clock if clock is not None else _FakeTime()
    monkeypatch.setattr(placement, "time", clock)
    return clock


@pytest.fixture
def cassini_run(tmp_path, monkeypatch):
    """Point cassini at a fleet configuration and a fake world, fake the
    launch seam, and return (invoke, seen).

    `invoke(config, machines, servers, *argv)` runs `cassini run --detach`;
    `seen` maps each faked step to the host it was called with."""
    # Every environment write this test's command makes (placement pins
    # REMOTE_TEST_HOST and its origin for the process) is discarded at
    # teardown, as in test_fleet_routing.py. delenv alone did not do it: on a
    # variable that is absent, monkeypatch records nothing to restore, so a
    # host placement set here reached the next test on the same worker
    # (test_file_consumers.py then synced to fleet-burst-1).
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.delenv(runtime.HOST_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(
        main.profile,
        "load",
        lambda root: profile.Profile(
            compose_file="docker-compose.yml", service="tests", run_command=("true",), mem_gb=65.0
        ),
    )
    seen: dict[str, str] = {}
    # The environment the run was launched with (`lifecycle.launch`'s
    # `forward`), which is what reaches run_all_tests.sh on the machine.
    launched_with: dict[str, str] = {}

    def is_live(*a, **k):
        seen["is_live"] = runtime.host()
        return seen.get("live", False)

    def sync_tree(*a, **k):
        seen["sync"] = runtime.host()

    def launch(observer, mutator, **kw):
        seen["launch"] = runtime.host()
        launched_with.update(kw.get("forward") or {})
        return SimpleNamespace(name="sa-sup", run_id="r" * 32)

    # The single host's memory reading (`top.host_stats()`, the one
    # start_run()'s admission takes), for a run placement did not place.
    # `invoke.host_mem["total"]` sets its MemTotal; 0 is the reading of a host that
    # answered nothing.
    host_mem = {"total": 196.0}

    def host_stats():
        seen["host_stats"] = runtime.host()
        total = host_mem["total"]
        return lifecycle.top.HostStats(
            cores=40, load1=1.0, load5=1.0, mem_total_gb=total, mem_used_gb=total / 4, psi_cpu=None
        )

    monkeypatch.setattr(main.state, "is_live", is_live)
    monkeypatch.setattr(sync_mod, "sync_tree", sync_tree)
    monkeypatch.setattr(main.launch_mod, "launch", launch)
    monkeypatch.setattr(lifecycle.top, "host_stats", host_stats)
    # The machines' own filesystems, where `cassini run` reserves its run
    # slot before it syncs (cassini-9rx5.43; tests/fleet_box.py).
    monkeypatch.setattr(runtime, "run_slot_script", FakeBoxes(tmp_path).run_slot_script)

    cfg = tmp_path / "fleet.toml"
    world_file = tmp_path / "world.json"
    monkeypatch.setenv("CASSINI_FLEET_FAKE", str(world_file))
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))

    def invoke(config: str | None, machines: dict, servers: list | None = None, *argv: str):
        if config is not None:
            cfg.write_text(config)
        world_file.write_text(json.dumps({"machines": machines, "servers": servers or []}))
        result = CliRunner().invoke(main.app, ["run", "--detach", *argv])
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception
        return result

    invoke.world_file = world_file  # type: ignore[attr-defined]
    invoke.wid = main.worktree_id(str(tmp_path))  # type: ignore[attr-defined]
    invoke.launched_with = launched_with  # type: ignore[attr-defined]
    invoke.host_mem = host_mem  # type: ignore[attr-defined]
    return invoke, seen


def _launched_on(result, seen) -> str:
    assert result.exit_code == 0, result.output
    assert seen["is_live"] == seen["sync"] == seen["launch"], seen
    return seen["launch"]


class TestARunLandsOnThePermanentMachineWithRoom:
    def test_the_permanent_machine_with_the_most_free_slots_wins(self, cassini_run):
        invoke, seen = cassini_run
        result = invoke(PERMANENT, {"worker-a-vm": busy(1), "worker-vm": IDLE})
        assert _launched_on(result, seen) == "worker-a-vm"
        assert "worker-a-vm" in result.output and "2 of 3 run slots free" in result.output

    def test_equal_free_slots_break_by_name(self, cassini_run):
        """Deterministic: the same snapshot always picks the same machine."""
        invoke, seen = cassini_run
        result = invoke(
            PERMANENT + TWO_MORE,
            {"worker-a-vm": busy(3), "worker-vm": busy(1), "example-d-vm": busy(1), "example-c-vm": busy(1)},
        )
        assert _launched_on(result, seen) == "example-c-vm"

    def test_a_machine_short_of_the_profiles_memory_is_passed_over(self, cassini_run):
        """A free slot on a machine with less available memory than the
        profile's mem_gb would only be refused by admission on the same
        reading, so placement does not choose it."""
        invoke, seen = cassini_run
        result = invoke(
            PERMANENT + POOL,
            {"worker-a-vm": {"top_once": top_once(used=156.0)}, "worker-vm": busy(1), "fleet-burst-1": IDLE},
            [server("101", "burst-1")],
        )
        assert _launched_on(result, seen) == "fleet-burst-1"

    def test_a_full_permanent_tier_sends_the_run_to_a_ready_temporary_server(self, cassini_run):
        """Fewest free slots first among temporary servers, so the emptier one
        can go idle and be deleted."""
        invoke, seen = cassini_run
        servers = [server("101", "burst-1"), server("102", "burst-2")]
        result = invoke(
            PERMANENT + POOL,
            {
                "worker-a-vm": busy(3),
                "worker-vm": busy(1),
                "fleet-burst-1": IDLE,
                "fleet-burst-2": busy(1),
            },
            servers,
        )
        assert _launched_on(result, seen) == "fleet-burst-2"
        assert "burst-2" in result.output


# cassini-9rx5.18: AWS second, sized one run per server (a full run peaked at
# 101.6 GB on an m7a.12xlarge's 184 GB).
AWS_POOL = """
[[pool]]
name = "spot"
provider = "aws"
profile = "cassini-fleet"
market = "spot"
max_servers = 2
runs_per_server = 1
server_types = ["m7a.12xlarge"]
locations = ["eu-central-1a"]
image = "cassini-box"
archive_root = "/srv/fleet-archive"
"""


def _aws_server(id_: str, name: str) -> dict:
    return {
        **server(id_, name),
        "server_type": "m7a.12xlarge",
        "location": "eu-central-1a",
        "labels": {"cassini.fleet": "ephemeral", "cassini.pool": "spot"},
        "provider": "aws",
    }


class TestTemporaryServersAreChosenInPoolOrder:
    """cassini-9rx5.18: permanent machines first, then ready servers in the
    order the pools are configured, fewest free slots first within a pool."""

    def test_a_ready_hetzner_server_wins_over_an_aws_one_with_fewer_free_slots(self, cassini_run):
        """Fewest free slots alone would pick the AWS server (one slot of one);
        the Hetzner pool comes first."""
        invoke, seen = cassini_run
        result = invoke(
            PERMANENT + POOL.replace("[pool]", "[[pool]]") + AWS_POOL,
            {"worker-a-vm": busy(3), "worker-vm": busy(1), "fleet-burst-1": IDLE, "fleet-spot-1": IDLE},
            [server("101", "burst-1"), _aws_server("i-0abc0001", "spot-1")],
        )
        assert _launched_on(result, seen) == "fleet-burst-1"

    def test_with_the_hetzner_servers_full_the_run_goes_to_aws(self, cassini_run):
        invoke, seen = cassini_run
        result = invoke(
            PERMANENT + POOL.replace("[pool]", "[[pool]]") + AWS_POOL,
            {"worker-a-vm": busy(3), "worker-vm": busy(1), "fleet-burst-1": busy(2), "fleet-spot-1": IDLE},
            [server("101", "burst-1"), _aws_server("i-0abc0001", "spot-1")],
        )
        assert _launched_on(result, seen) == "fleet-spot-1"

    def test_an_aws_server_holds_one_full_run(self, cassini_run):
        """runs_per_server = 1: a spot server with one live full run is full,
        and the run waits rather than doubling up on it."""
        invoke, seen = cassini_run
        result = invoke(
            PERMANENT + AWS_POOL,
            {"worker-a-vm": busy(3), "worker-vm": busy(1), "fleet-spot-1": busy(1)},
            [_aws_server("i-0abc0001", "spot-1")],
            "--fleet-wait",
            "0",
        )
        assert result.exit_code == 2, result.output
        assert "launch" not in seen
        assert "spot-1 full 1/1" in result.output


class TestAMachineItCannotReadIsNeverChosen:
    def test_an_unreachable_machine_with_more_slots_loses_to_a_readable_one(self, cassini_run):
        invoke, seen = cassini_run
        result = invoke(
            PERMANENT + TWO_MORE,
            {
                "worker-a-vm": {"unreachable": "ssh: connect timed out"},
                "worker-vm": busy(1),
                "example-c-vm": {"top_once": top_once(poll_complete="no")},
                "example-d-vm": IDLE,
            },
        )
        assert _launched_on(result, seen) == "example-d-vm"

    def test_unreachable_full_and_provisioning_machines_take_nothing(self, cassini_run):
        invoke, seen = cassini_run
        new = datetime.now(timezone.utc).isoformat()
        result = invoke(
            PERMANENT + POOL,
            {"worker-a-vm": {"unreachable": "ssh: connect timed out"}, "worker-vm": busy(1)},
            [server("103", "burst-new", created=new)],
            "--fleet-wait",
            "0",
        )
        assert result.exit_code == 2, result.output
        assert "launch" not in seen and "sync" not in seen and "is_live" not in seen
        for fact in ("worker-a-vm unreachable", "worker-vm full", "burst-new provisioning"):
            assert fact in result.output, result.output


class TestNothingFreeWaitsThenRefuses:
    def test_it_re_polls_and_exits_two_naming_the_fleet_after_the_timeout(self, cassini_run, monkeypatch):
        invoke, seen = cassini_run
        clock = _FakeTime()
        monkeypatch.setattr(placement, "time", clock)
        result = invoke(PERMANENT, {"worker-a-vm": busy(3), "worker-vm": busy(1)}, None, "--fleet-wait", "150")
        assert result.exit_code == 2, result.output
        assert clock.sleeps == [placement.POLL_INTERVAL_S, placement.POLL_INTERVAL_S, 30.0]
        assert "launch" not in seen and "sync" not in seen
        assert "worker-a-vm full" in result.output and "worker-vm full" in result.output
        assert "nothing was synced or launched" in result.output

    def test_a_slot_that_frees_during_the_wait_is_taken(self, cassini_run, monkeypatch):
        invoke, seen = cassini_run

        def worker_finishes(polls: int) -> None:
            world = json.loads(invoke.world_file.read_text())
            world["machines"]["worker-vm"] = IDLE
            invoke.world_file.write_text(json.dumps(world))

        clock = _FakeTime(on_sleep=worker_finishes)
        monkeypatch.setattr(placement, "time", clock)
        result = invoke(PERMANENT, {"worker-a-vm": busy(3), "worker-vm": busy(1)})
        assert _launched_on(result, seen) == "worker-vm"
        assert clock.sleeps == [placement.POLL_INTERVAL_S]

    def test_attach_if_running_never_waits_for_capacity(self, cassini_run, monkeypatch):
        """Attaching needs a run in flight, not a free slot: with none in
        flight the flag's own refusal answers (exit 1) at once."""
        invoke, seen = cassini_run
        clock = _FakeTime()
        monkeypatch.setattr(placement, "time", clock)
        result = invoke(PERMANENT, {"worker-a-vm": busy(3), "worker-vm": busy(1)}, None, "--attach-if-running")
        assert result.exit_code == 1, result.output
        assert clock.sleeps == []
        assert "launch" not in seen


class TestThisWorktreesRunInFlightPinsItsMachine:
    def test_a_second_invocation_attaches_where_the_first_run_lives(self, cassini_run, monkeypatch):
        """Placing it elsewhere would launch a second full run of the same
        worktree beside the first, the hazard the ATTACH check exists for."""
        invoke, seen = cassini_run
        seen["live"] = True
        monkeypatch.setattr(
            main.state, "resolve_supervisor", lambda *a, **k: main.state.SupervisorMatch(ids=("sa-sup",))
        )
        example_b = {"top_once": top_once(("run", "testing", invoke.wid), ("run", "testing"), ("run", "testing"))}
        result = invoke(PERMANENT, {"worker-a-vm": example_b, "worker-vm": IDLE})
        assert result.exit_code == 0, result.output
        assert seen["is_live"] == "worker-a-vm"
        assert "launch" not in seen
        assert "ATTACH" in result.output


class TestAPinnedHostOrNoFleetChangesNothing:
    def test_remote_test_host_bypasses_placement_and_the_banner_says_so(self, cassini_run, monkeypatch):
        invoke, seen = cassini_run
        monkeypatch.setenv(runtime.HOST_ENV, "worker-vm")
        # A world where every machine is unreadable: a probe would find no
        # room anywhere, so launching at all proves nothing was asked.
        result = invoke(PERMANENT, {})
        assert _launched_on(result, seen) == "worker-vm"
        assert "placement skipped" in result.output

    def test_no_fleet_file_leaves_the_run_on_the_single_host(self, cassini_run, tmp_path, monkeypatch):
        invoke, seen = cassini_run
        monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(tmp_path / "absent.toml"))
        result = invoke(None, {})
        assert _launched_on(result, seen) == runtime.DEFAULT_HOST
        # No fleet line at all: the tmp_path in the worktree line can contain
        # the word, so the check is on what a fleet line would say.
        assert "fleet    :" not in result.output and "placement" not in result.output

    def test_an_invalid_fleet_file_refuses_before_anything_is_synced(self, cassini_run):
        invoke, seen = cassini_run
        result = invoke('[[machine]]\nname = "a"\nmax_run = 3\n', {})
        assert result.exit_code == 2, result.output
        assert "max_run" in result.output
        assert seen == {}

    @pytest.mark.parametrize("argv", [("--fleet-wait", "soon"), ("--fleet-wait=-5",), ("--fleet-wait",)])
    def test_a_bad_fleet_wait_is_refused(self, cassini_run, argv):
        invoke, seen = cassini_run
        result = invoke(PERMANENT, {"worker-a-vm": IDLE}, None, *argv)
        assert result.exit_code == 2, result.output
        assert "--fleet-wait" in result.output
        assert seen == {}


# cassini-9rx5.13: a full run's parallelism belongs to the machine it lands on.
# run_all_tests.sh sizes some of it from the machine's own `docker info` (its
# 86 GB and 32 GB floors) but not BDD_XDIST_N, so a machine's sizing is written
# beside it in the fleet configuration, as an `env` table on its [[machine]] or
# on the [[pool]] its servers come from.
SMALL_POOL = """
[[pool]]
name = "small"
max_servers = 3
runs_per_server = 1
server_types = ["cpx62"]
locations = ["hel1"]
image = "cassini-box"
archive_root = "/srv/fleet-archive"
env = { E2E_WORKERS = 2, BDD_XDIST_N = 4, INTEGRATION_XDIST_N = "4" }
"""
SMALL_ENV_LINE = 'env = { E2E_WORKERS = 2, BDD_XDIST_N = 4, INTEGRATION_XDIST_N = "4" }'
SMALL_ENV = {"E2E_WORKERS": "2", "BDD_XDIST_N": "4", "INTEGRATION_XDIST_N": "4"}

# What a full run started with before machines had env tables, which a machine
# with none still gets: the box profile ported from bin/salesagent-remote-run,
# less E2E_WORKERS, which run_all_tests.sh's memory tier sets to the same 8 on
# worker-a-vm's 196 GB.
BOX_DEFAULTS = {
    "BDD_DIST": "load",
    "PYTEST_XDIST_AUTO_NUM_WORKERS": "16",
    "INTEGRATION_XDIST_N": "auto",
    "BDD_XDIST_N": "16",
}


def _small_server(id_: str, name: str) -> dict:
    return {
        **server(id_, name),
        "server_type": "cpx62",
        "labels": {"cassini.fleet": "ephemeral", "cassini.pool": "small"},
    }


# The permanent tier full, so the run goes to the small pool's server.
FULL_PERMANENT = {"worker-a-vm": busy(3), "worker-vm": busy(1)}


class TestARunStartsWithTheParallelismOfItsMachine:
    def test_a_small_pools_server_gets_that_pools_env_and_nothing_sized_for_a_bigger_box(self, cassini_run):
        """The 30 GB CPX62 of the manual test (cassini-9rx5.8) logged
        e2e_workers=8 and would have started eight per-worker stacks, about
        77 GB. Its pool's table is all it gets; run_all_tests.sh's own tier
        decides the rest from the server's memory."""
        invoke, seen = cassini_run
        result = invoke(
            PERMANENT + SMALL_POOL, {**FULL_PERMANENT, "fleet-small-1": IDLE}, [_small_server("201", "small-1")]
        )
        assert _launched_on(result, seen) == "fleet-small-1"
        assert invoke.launched_with == SMALL_ENV
        assert "BDD_XDIST_N=4 E2E_WORKERS=2 INTEGRATION_XDIST_N=4" in result.output
        assert "pool small" in result.output

    def test_a_permanent_machine_with_an_env_table_gets_its_own(self, cassini_run):
        invoke, seen = cassini_run
        # PERMANENT ends inside worker-vm's table, so the line is its.
        config = PERMANENT + "env = { E2E_WORKERS = 4, BDD_XDIST_N = 8 }\n"
        result = invoke(config, {"worker-a-vm": busy(3), "worker-vm": IDLE})
        assert _launched_on(result, seen) == "worker-vm"
        assert invoke.launched_with == {"E2E_WORKERS": "4", "BDD_XDIST_N": "8"}
        assert "machine worker-vm" in result.output

    def test_example_b_vm_with_no_env_table_starts_as_it_did(self, cassini_run):
        invoke, seen = cassini_run
        result = invoke(PERMANENT + SMALL_POOL, {"worker-a-vm": IDLE, "worker-vm": busy(1)})
        assert _launched_on(result, seen) == "worker-a-vm"
        assert invoke.launched_with == BOX_DEFAULTS

    @pytest.mark.parametrize("on_small_server", [True, False], ids=["machine-env", "box-defaults"])
    def test_an_exported_value_still_wins(self, cassini_run, monkeypatch, on_small_server):
        invoke, seen = cassini_run
        monkeypatch.setenv("E2E_WORKERS", "5")
        monkeypatch.setenv("BDD_XDIST_N", "10")
        machines = {**FULL_PERMANENT, "fleet-small-1": IDLE} if on_small_server else {"worker-a-vm": IDLE}
        result = invoke(PERMANENT + SMALL_POOL, machines, [_small_server("201", "small-1")])
        assert _launched_on(result, seen) == ("fleet-small-1" if on_small_server else "worker-a-vm")
        assert invoke.launched_with["E2E_WORKERS"] == "5"
        assert invoke.launched_with["BDD_XDIST_N"] == "10"

    def test_a_run_without_bdd_starts_no_per_worker_stacks_from_the_env(self, cassini_run):
        """The rule the box defaults already follow: E2E_WORKERS and
        BDD_XDIST_N engage the per-worker bdd path, which a run without bdd
        does not take."""
        invoke, seen = cassini_run
        result = invoke(
            PERMANENT + SMALL_POOL,
            {**FULL_PERMANENT, "fleet-small-1": IDLE},
            [_small_server("201", "small-1")],
            "unit,integration",
        )
        assert _launched_on(result, seen) == "fleet-small-1"
        assert invoke.launched_with == {"INTEGRATION_XDIST_N": "4"}

    def test_a_pinned_host_keeps_the_single_host_defaults(self, cassini_run, monkeypatch):
        """REMOTE_TEST_HOST skips placement, and with it the machine's table."""
        invoke, seen = cassini_run
        monkeypatch.setenv(runtime.HOST_ENV, "worker-vm")
        result = invoke(PERMANENT + "env = { E2E_WORKERS = 4 }\n", {})
        assert _launched_on(result, seen) == "worker-vm"
        assert invoke.launched_with == BOX_DEFAULTS

    def test_no_fleet_file_keeps_the_single_host_defaults(self, cassini_run, tmp_path, monkeypatch):
        invoke, seen = cassini_run
        monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(tmp_path / "absent.toml"))
        result = invoke(None, {})
        assert _launched_on(result, seen) == runtime.DEFAULT_HOST
        assert invoke.launched_with == BOX_DEFAULTS

    @pytest.mark.parametrize(
        "env, complaint",
        [
            ('env = { "E2E-WORKERS" = 2 }', "E2E-WORKERS"),
            ("env = { E2E_WORKERS = true }", "E2E_WORKERS"),
            ("env = { E2E_WORKERS = 2.5 }", "E2E_WORKERS"),
            ('env = { E2E_WORKERS = "" }', "E2E_WORKERS"),
            ("env = { E2E_WORKERS = [2] }", "E2E_WORKERS"),
            ('env = "E2E_WORKERS=2"', "`env`"),
        ],
        ids=["bad-name", "bool", "float", "empty", "list", "not-a-table"],
    )
    @pytest.mark.parametrize("where", ["machine", "pool"])
    def test_an_invalid_env_table_refuses_before_anything_is_synced(self, cassini_run, env, complaint, where):
        invoke, seen = cassini_run
        if where == "machine":
            config = PERMANENT + env + "\n"
        else:
            config = PERMANENT + SMALL_POOL.replace(SMALL_ENV_LINE, env)
        result = invoke(config, {"worker-a-vm": IDLE})
        assert result.exit_code == 2, result.output
        assert "invalid fleet configuration" in result.output
        assert complaint in result.output
        assert seen == {}


# cassini-9rx5.19: the box defaults are sized for run_all_tests.sh's high tier,
# which starts at its _CI_BOX_FLOOR_GB of 86 GB of Docker MemTotal. Below it
# the script picks 2 per-worker e2e stacks (32-85 GB) or none (under 32 GB),
# and a BDD_XDIST_N=16 beside none makes salesagent's tests/bdd/conftest.py
# refuse the bdd suite (e2e mode under -n 16).
CONTROLLER_HOST = '[[machine]]\nname = "worker-vm"\nmax_runs = 1\n'


def _reads(total_gb: float) -> dict:
    """A machine reading `total_gb` of MemTotal with room for one 65 GB run
    wherever it has that much."""
    return {"top_once": top_once(total=total_gb, used=2.0)}


class TestTheBoxDefaultsNeedAMachineAtTheHighTier:
    @pytest.mark.parametrize("total_gb", [74.0, 85.9])
    def test_a_placed_machine_under_the_floor_with_no_table_gets_none(self, cassini_run, total_gb):
        """worker-vm reads 74 GB: the script's middle tier is what it gets,
        with no in-process bdd budget sized for a 196 GB box beside it."""
        invoke, seen = cassini_run
        result = invoke(CONTROLLER_HOST, {"worker-vm": _reads(total_gb)})
        assert _launched_on(result, seen) == "worker-vm"
        assert invoke.launched_with == {}
        assert f"{total_gb:g} GB, under the 86 GB" in result.output
        # Placement's own reading decided it; nothing read the machine again.
        assert "host_stats" not in seen

    @pytest.mark.parametrize("total_gb", [86.0, 196.0])
    def test_a_placed_machine_at_or_above_the_floor_keeps_them(self, cassini_run, total_gb):
        invoke, seen = cassini_run
        result = invoke(CONTROLLER_HOST, {"worker-vm": _reads(total_gb)})
        assert _launched_on(result, seen) == "worker-vm"
        assert invoke.launched_with == BOX_DEFAULTS

    def test_an_aws_server_with_no_table_keeps_them(self, cassini_run):
        """An m7a.12xlarge reads 184 GB, inside the range the defaults were
        measured green on."""
        invoke, seen = cassini_run
        result = invoke(
            PERMANENT + AWS_POOL,
            {"worker-a-vm": busy(3), "worker-vm": busy(1), "fleet-spot-1": _reads(184.0)},
            [_aws_server("i-0abc0001", "spot-1")],
        )
        assert _launched_on(result, seen) == "fleet-spot-1"
        assert invoke.launched_with == BOX_DEFAULTS

    def test_a_table_still_wins_under_the_floor(self, cassini_run):
        invoke, seen = cassini_run
        result = invoke(CONTROLLER_HOST + "env = { E2E_WORKERS = 2 }\n", {"worker-vm": _reads(74.0)})
        assert _launched_on(result, seen) == "worker-vm"
        assert invoke.launched_with == {"E2E_WORKERS": "2"}

    @pytest.mark.parametrize("total_gb", [74.0, 30.0])
    def test_a_pinned_host_under_the_floor_gets_none(self, cassini_run, monkeypatch, total_gb):
        """The single-host fallback reads the pinned host the way admission
        does; 30 GB is the laptop tier, where bdd runs serially."""
        invoke, seen = cassini_run
        monkeypatch.setenv(runtime.HOST_ENV, "worker-vm")
        invoke.host_mem["total"] = total_gb
        result = invoke(PERMANENT, {})
        assert _launched_on(result, seen) == "worker-vm"
        assert seen["host_stats"] == "worker-vm"
        assert invoke.launched_with == {}
        assert f"{total_gb:g} GB, under the 86 GB" in result.output

    def test_a_pinned_host_at_the_high_tier_keeps_them(self, cassini_run, monkeypatch):
        invoke, seen = cassini_run
        monkeypatch.setenv(runtime.HOST_ENV, "worker-a-vm")
        result = invoke(PERMANENT, {})
        assert _launched_on(result, seen) == "worker-a-vm"
        assert seen["host_stats"] == "worker-a-vm"
        assert invoke.launched_with == BOX_DEFAULTS

    def test_with_no_fleet_a_small_host_gets_none(self, cassini_run, tmp_path, monkeypatch):
        invoke, seen = cassini_run
        monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(tmp_path / "absent.toml"))
        invoke.host_mem["total"] = 30.0
        result = invoke(None, {})
        assert _launched_on(result, seen) == runtime.DEFAULT_HOST
        assert seen["host_stats"] == runtime.DEFAULT_HOST
        assert invoke.launched_with == {}

    def test_a_host_that_gives_no_memory_reading_gets_none(self, cassini_run, monkeypatch):
        """An unread figure is not a big box: the script reads `docker info`
        itself and sizes the run from that."""
        invoke, seen = cassini_run
        monkeypatch.setenv(runtime.HOST_ENV, "worker-vm")
        invoke.host_mem["total"] = 0.0
        result = invoke(PERMANENT, {})
        assert _launched_on(result, seen) == "worker-vm"
        assert invoke.launched_with == {}
        assert "no memory reading" in result.output

    def test_an_exported_value_still_wins_under_the_floor(self, cassini_run, monkeypatch):
        invoke, seen = cassini_run
        monkeypatch.setenv(runtime.HOST_ENV, "worker-vm")
        monkeypatch.setenv("BDD_XDIST_N", "4")
        invoke.host_mem["total"] = 74.0
        result = invoke(PERMANENT, {})
        assert _launched_on(result, seen) == "worker-vm"
        assert invoke.launched_with == {"BDD_XDIST_N": "4"}


def test_the_salesagent_profile_declares_what_one_full_run_needs():
    """80 GB, the lead's figure from the measured peaks (cassini-9rx5.8: 77 GB
    on worker-a-vm, 100 GB on an m7a.12xlarge): two runs fit worker-a-vm's
    196 GB and a third does not. Placement and admission both read it."""
    (salesagent,) = [p for p in profile.shipped() if p.name == "salesagent"]
    assert salesagent.mem_gb == 80.0


# cassini-9rx5.32: the salesagent profile holds measured run variables per
# machine type, a provider server type or a permanent machine's name, and a
# run placed on a machine of a listed type starts with them. These tests use
# the SHIPPED profile, so the values asserted are the ones it seeds.
#
# The spot pool lists both AWS types, as the fleet configuration's own example
# does: the type comes from the server placement chose, not from the pool.
SPOT_BOTH_TYPES = AWS_POOL.replace('["m7a.12xlarge"]', '["m7a.12xlarge", "c7a.24xlarge"]')
SPOT_ENV_LINE = "env = { BDD_XDIST_N = 20 }\n"

# On c7a.24xlarge (96 vCPU), measured: BDD_XDIST_N=32 cut the bdd-inprocess
# shards by a third and E2E_WORKERS=12 cut bdd_e2e by a fifth; 2x unit and
# integration workers bought nothing, so those stay at the box defaults.
C7A_ENTRY = {"BDD_XDIST_N": "32", "E2E_WORKERS": "12"}


def _c7a_server(id_: str, name: str) -> dict:
    return {**_aws_server(id_, name), "server_type": "c7a.24xlarge"}


# Everything else full, so the run goes to the spot server.
ONLY_SPOT_FREE = {"worker-a-vm": busy(3), "worker-vm": busy(1)}


@pytest.fixture
def salesagent_run(cassini_run, monkeypatch):
    """`cassini_run` with the shipped salesagent profile in place of the fixture's."""
    (salesagent,) = [p for p in profile.shipped() if p.name == "salesagent"]
    monkeypatch.setattr(main.profile, "load", lambda root: salesagent)
    return cassini_run


class TestARunStartsWithTheMeasuredValuesOfItsMachineType:
    def test_a_c7a_server_gets_the_profiles_c7a_entry(self, salesagent_run):
        """The entry's two values over the box defaults it leaves alone, and
        the banner names the entry and the measurement behind it."""
        invoke, seen = salesagent_run
        result = invoke(
            PERMANENT + SPOT_BOTH_TYPES,
            {**ONLY_SPOT_FREE, "fleet-spot-1": _reads(184.0)},
            [_c7a_server("i-0abc0001", "spot-1")],
        )
        assert _launched_on(result, seen) == "fleet-spot-1"
        assert invoke.launched_with == {**BOX_DEFAULTS, **C7A_ENTRY}
        assert "BDD_XDIST_N=32 E2E_WORKERS=12, from the salesagent profile's c7a.24xlarge entry" in result.output
        assert "cassini-9rx5.8" in result.output

    def test_a_pool_env_table_overrides_the_entry(self, salesagent_run):
        """Key by key: the pool's BDD_XDIST_N wins, the entry's E2E_WORKERS
        stays, and the box defaults go, as they do under any table."""
        invoke, seen = salesagent_run
        result = invoke(
            PERMANENT + SPOT_BOTH_TYPES + SPOT_ENV_LINE,
            {**ONLY_SPOT_FREE, "fleet-spot-1": _reads(184.0)},
            [_c7a_server("i-0abc0001", "spot-1")],
        )
        assert _launched_on(result, seen) == "fleet-spot-1"
        assert invoke.launched_with == {"BDD_XDIST_N": "20", "E2E_WORKERS": "12"}
        assert "c7a.24xlarge entry" in result.output
        assert "BDD_XDIST_N overridden by the fleet configuration's env" in result.output

    def test_an_exported_value_overrides_both(self, salesagent_run, monkeypatch):
        invoke, seen = salesagent_run
        monkeypatch.setenv("BDD_XDIST_N", "7")
        monkeypatch.setenv("E2E_WORKERS", "3")
        result = invoke(
            PERMANENT + SPOT_BOTH_TYPES + SPOT_ENV_LINE,
            {**ONLY_SPOT_FREE, "fleet-spot-1": _reads(184.0)},
            [_c7a_server("i-0abc0001", "spot-1")],
        )
        assert _launched_on(result, seen) == "fleet-spot-1"
        assert invoke.launched_with == {"BDD_XDIST_N": "7", "E2E_WORKERS": "3"}

    def test_an_unlisted_type_gets_the_box_defaults(self, salesagent_run):
        """A ccx53 has no entry: the fallback, as before, and no entry named.
        (ccx63 has one since it was measured, cassini-9rx5.8.)"""
        invoke, seen = salesagent_run
        unlisted = {**server("101", "burst-1"), "server_type": "ccx53"}
        result = invoke(PERMANENT + POOL, {**ONLY_SPOT_FREE, "fleet-burst-1": IDLE}, [unlisted])
        assert _launched_on(result, seen) == "fleet-burst-1"
        assert invoke.launched_with == BOX_DEFAULTS
        assert "profile's" not in result.output

    def test_an_m7a_server_keeps_the_defaults_its_entry_records(self, salesagent_run):
        """m7a.12xlarge is listed with no variables: its defaults are the
        measured ones, and the banner says so."""
        invoke, seen = salesagent_run
        result = invoke(
            PERMANENT + SPOT_BOTH_TYPES,
            {**ONLY_SPOT_FREE, "fleet-spot-1": _reads(184.0)},
            [_aws_server("i-0abc0001", "spot-1")],
        )
        assert _launched_on(result, seen) == "fleet-spot-1"
        assert invoke.launched_with == BOX_DEFAULTS
        assert "the salesagent profile's m7a.12xlarge entry keeps the defaults" in result.output

    def test_example_b_vm_is_listed_by_name(self, salesagent_run):
        invoke, seen = salesagent_run
        result = invoke(PERMANENT, {"worker-a-vm": IDLE, "worker-vm": busy(1)})
        assert _launched_on(result, seen) == "worker-a-vm"
        assert invoke.launched_with == BOX_DEFAULTS
        assert "the salesagent profile's worker-a-vm entry keeps the defaults" in result.output

    def test_a_run_without_bdd_gets_no_per_worker_stacks_from_the_entry(self, salesagent_run):
        invoke, seen = salesagent_run
        result = invoke(
            PERMANENT + SPOT_BOTH_TYPES,
            {**ONLY_SPOT_FREE, "fleet-spot-1": _reads(184.0)},
            [_c7a_server("i-0abc0001", "spot-1")],
            "unit,integration",
        )
        assert _launched_on(result, seen) == "fleet-spot-1"
        assert invoke.launched_with == {k: v for k, v in BOX_DEFAULTS.items() if k != "BDD_XDIST_N"}

    def test_the_entry_applies_without_a_memory_reading(self, salesagent_run):
        """The 86 GB gate is for the generic fallback; the entry was measured
        on the type itself. A reading with no memory figure drops the
        fallback and keeps the entry."""
        invoke, seen = salesagent_run
        result = invoke(
            PERMANENT + SPOT_BOTH_TYPES,
            {**ONLY_SPOT_FREE, "fleet-spot-1": {"top_once": top_once(total=0.0, used=0.0)}},
            [_c7a_server("i-0abc0001", "spot-1")],
        )
        assert _launched_on(result, seen) == "fleet-spot-1"
        assert invoke.launched_with == C7A_ENTRY

    def test_a_pinned_host_gets_no_type_entry(self, salesagent_run, monkeypatch):
        """Only placement knows the type; REMOTE_TEST_HOST keeps the single-host path."""
        invoke, seen = salesagent_run
        monkeypatch.setenv(runtime.HOST_ENV, "worker-a-vm")
        result = invoke(PERMANENT, {})
        assert _launched_on(result, seen) == "worker-a-vm"
        assert invoke.launched_with == BOX_DEFAULTS
        assert "profile's" not in result.output
