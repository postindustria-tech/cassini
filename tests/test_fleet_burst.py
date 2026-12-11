"""`cassini run` starts a server when nothing has room; a reclaimed server's run reads reclaimed (cassini-9rx5.22).

The owner's policy (bd memory cassini-fleet-optimizes-for-fastest-execution):
never queue a run while a pool can grow. When placement finds no machine with
room, `cassini run` creates one server through the same path `cassini fleet
up` takes (pools in order, a refusal falls through to the next), waits for it
to become reachable, saying which server it waits for and why, and places the
run there. It waits for a run slot only when no pool can grow.

Every test drives the real CLI against a configuration file and a
`CASSINI_FLEET_FAKE` world. The fake provider writes each create back to the
world file (`created`), so a test reads which servers a command asked for.
The launch seams are the ones tests/test_fleet_placement.py fakes, and a
faked clock stands in for the wait, changing the world between looks: the
new server becomes reachable once the provider has booted it.

The questions an operator asks, and the tests that answer them:

    the permanent machines are full and a pool is empty?   one server is created and the run lands on it
    does a second look create a second server?             no, it waits for the first
    and when the listing does not show the new server yet? still no second server
    the first pool is out of stock?                        the next pool's server is created
    every pool is at max_servers?                          it waits, and says so
    --fleet-wait 0?                                        no server it would not wait for
    and does it say a pool can still grow?                 exactly when `cassini fleet up` would create
    can the run ssh to the server it created?              its fleet- alias is written before the run is placed
    and to a server some other machine created?            the same: every look writes what it listed
    and when the run looks only once?                      the same: written before any machine is read
    the server it created is too small for the run?        no second one; it waits for a slot and says why
    and another run took a big enough one first?           not too small: the fleet grows
    and another run fills one too small by size?           still too small: no second one
    its server reads unreachable once the controller saw it? waited for, not bought again, until its window ends
    the provider took the run's server back?               status reads reclaimed, never failed
    and the worktree's next run?                           placed, not refused for an unreadable machine
    and a run followed to its end?                         reclaimed, exit 75, not a test failure
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from cassini import lifecycle, main, profile, runtime
from cassini import sync as sync_mod
from cassini.fleet import context, placement
from cassini.fleet.domain import FLEET_USER, Kind, Machine, Observation
from tests.fleet_box import FakeBoxes
from tests.fleet_world import IDLE, World, busy, code, server, ssh_hosts, top_once
from tests.test_fleet_placement import POOL, _FakeTime

# `world` is test_fleet_routing's fixture, which `placed` below hands on.
from tests.test_fleet_routing import _ANSI, _placed_on_a_spot_server, world  # noqa: F401

# worker-a-vm is the one permanent machine here, at the owner's two slots.
EXAMPLE = """
[[machine]]
name = "worker-a-vm"
max_runs = 2
"""
FULL = {"worker-a-vm": busy(2)}


def _spot_pool(max_servers: int = 2, runs_per_server: int = 1) -> str:
    return f"""
[[pool]]
name = "spot"
provider = "aws"
profile = "cassini-fleet"
market = "spot"
max_servers = {max_servers}
runs_per_server = {runs_per_server}
server_types = ["m7a.12xlarge"]
locations = ["eu-central-1a"]
image = "cassini-box"
archive_root = "/srv/fleet-archive"
"""


HETZNER_FIRST = POOL.replace("[pool]", "[[pool]]")


def _spot_server(id_: str, name: str, status: str = "running") -> dict:
    return server(id_, name, pool="spot", provider="aws", status=status)


def _plain(text: str) -> str:
    return " ".join(_ANSI.sub("", text).replace("│", " ").split())


def _pool_of(name: str) -> str:
    """The pool a `<pool>-<n>` server name is in. Which n is the naming's
    business (tests/test_fleet_server_creation.py): never one an earlier
    server of the pool had, so never a number a test can write down."""
    pool, _, n = name.rpartition("-")
    assert n.isdigit(), f"{name!r} is not <pool>-<n>"
    return pool


class _ReachedByItsAlias:
    """The fake world's probe, reaching a temporary server the way ssh
    does: by its `fleet-<name>` alias, which only the fleet's ssh file
    defines. A server whose alias the file does not hold yet reads
    unreachable, as `ssh fleet-<name>` would fail to resolve it. A
    permanent machine is reached through ~/.ssh/config, not this file."""

    def __init__(self, inner, ssh_file) -> None:
        self._inner = inner
        self._ssh_file = ssh_file

    def observe(self, machine: Machine) -> Observation:
        if machine.kind is Kind.EPHEMERAL:
            hosts = ssh_hosts(self._ssh_file.read_text()) if self._ssh_file.exists() else {}
            if machine.ssh_alias not in hosts:
                return Observation(complete=False, error=f"ssh: Could not resolve hostname {machine.ssh_alias}")
        return self._inner.observe(machine)


def reached_by_alias(monkeypatch, ssh_file) -> None:
    """Every fleet context a command builds (context.build, cassini-2i57.5)
    reads its machines through _ReachedByItsAlias."""
    built = context.build

    def build(*args, **kwargs):
        ctx = built(*args, **kwargs)
        return replace(ctx, probe=_ReachedByItsAlias(ctx.probe, ssh_file))

    monkeypatch.setattr(context, "build", build)


class Burst:
    """A fleet, a fake world, and `cassini run` with its launch seams faked.

    A server the run creates is known by the name the fake provider records
    in the world's `created` list, never by a name the test assumes."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        # The configuration, the fake world, the key files and the fleet's
        # ssh configuration, in the test's own directory.
        self.fleet = World(tmp_path, monkeypatch)
        self.config = self.fleet.config
        self.world_file = self.fleet.path
        self.keys = self.fleet.keys
        self.ssh_file = self.fleet.ssh_file
        self.monkeypatch = monkeypatch
        # Each faked step and the host it was called with.
        self.seen: dict[str, str] = {}
        # Each faked step and the ssh configuration as it stood then: the
        # first, is_live, is the run's first ssh to the machine it was placed on.
        self.ssh_at: dict[str, str] = {}
        # Each machine's filesystem, where the run reserves its slot.
        self.boxes = FakeBoxes(tmp_path)

    def write(self, config: str, machines: dict, servers: list | None = None, **extra) -> None:
        self.fleet.make(config, machines, servers or [], **extra)

    def world(self) -> dict:
        return self.fleet.read()

    def update(self, change) -> None:
        state = self.world()
        change(state)
        self.world_file.write_text(json.dumps(state))

    def created(self) -> list[str]:
        return [c["name"] for c in self.fleet.created()]

    def only_created(self) -> str:
        """The name of the one server created so far."""
        [name] = self.created()
        return name

    def aliases(self) -> dict[str, dict[str, str]]:
        """The ssh configuration's Host blocks as they stand now."""
        return ssh_hosts(self.ssh_file.read_text()) if self.ssh_file.exists() else {}

    def boots(self, after: int = 1, reading: dict = IDLE, on_sleep=None):
        """A clock whose `after`-th pause makes every server the provider
        has created reachable, by its alias, with `reading` (idle unless
        given): its provider booted it and its cloud-init finished.
        `on_sleep(polls)` runs first at every pause."""

        def booted(polls: int) -> None:
            if on_sleep is not None:
                on_sleep(polls)
            if polls >= after:
                self.update(lambda w: w["machines"].update({f"fleet-{n}": reading for n in self.created()}))

        clock = _FakeTime(on_sleep=booted)
        self.monkeypatch.setattr(placement, "time", clock)
        return clock

    def run(self, *argv: str):
        result = CliRunner().invoke(main.app, ["run", "--detach", *argv])
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception
        return result


@pytest.fixture
def burst(tmp_path, monkeypatch) -> Iterator[Burst]:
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
    b = Burst(tmp_path, monkeypatch)
    reached_by_alias(monkeypatch, b.ssh_file)

    def step(name: str, result=None):
        def fake(*a, **k):
            b.seen[name] = runtime.host()
            b.ssh_at[name] = b.ssh_file.read_text() if b.ssh_file.exists() else ""
            return result

        return fake

    monkeypatch.setattr(main.state, "is_live", step("is_live", False))
    monkeypatch.setattr(sync_mod, "sync_tree", step("sync"))
    monkeypatch.setattr(main.launch_mod, "launch", step("launch", SimpleNamespace(name="sa-sup", run_id="r" * 32)))
    # The machines' own filesystems, where `cassini run` reserves its run
    # slot before it syncs (cassini-9rx5.43): no cap recorded, so the
    # script's own fallback count, and a slot free on every machine.
    monkeypatch.setattr(runtime, "run_slot_script", b.boxes.run_slot_script)
    yield b
    b.boxes.close()


def _launched_on(result, seen) -> str:
    assert result.exit_code == 0, result.output
    assert seen["is_live"] == seen["sync"] == seen["launch"], seen
    return seen["launch"]


class TestNoRoomAndAPoolThatCanGrowStartsAServer:
    def test_example_full_and_an_empty_aws_pool_creates_one_server_and_places_the_run_on_it(self, burst):
        burst.write(EXAMPLE + _spot_pool(), FULL)
        clock = burst.boots()
        result = burst.run()
        made = burst.only_created()
        assert _pool_of(made) == "spot"
        assert _launched_on(result, burst.seen) == f"fleet-{made}"
        assert burst.world()["created"][0]["pool"] == "spot"
        # cassini-2i57.58: the wait ends at the probe's first answer, one
        # probe pause in, not at the look's cadence tick.
        assert clock.sleeps == [placement.CREATED_PROBE_PAUSE_S]
        out = _plain(result.output)
        # Which server, and why.
        assert f"created {made} in pool spot (aws spot)" in out, out
        assert f"waiting for {made} to become reachable" in out, out
        assert "no machine has room for a full run" in out and "worker-a-vm full 2/2" in out, out
        assert f"placed on {made}" in out and "created for this run" in out, out

    def test_a_second_look_waits_for_the_server_it_created_rather_than_making_another(self, burst):
        burst.write(EXAMPLE + _spot_pool(), FULL)
        clock = burst.boots(after=3)
        result = burst.run()
        made = burst.only_created()
        assert _pool_of(made) == "spot"
        assert _launched_on(result, burst.seen) == f"fleet-{made}"
        # Three probe pauses before the server boots (cassini-2i57.58), and
        # the wait is said through them: a line for the reason the server
        # is not ready — once while it holds (cassini-2i57.67) — until the
        # answer that brings the next look.
        assert clock.sleeps == [placement.CREATED_PROBE_PAUSE_S] * 3
        out = _plain(result.output)
        assert out.count(f"{made} not ready: not in the fake world") == 1, out
        assert f"{made} not ready: answered; the next look comes at once" in out, out

    def test_a_new_server_the_listing_does_not_show_yet_is_not_created_twice(self, burst):
        """EC2's listing is eventually consistent: a server just created can
        be missing from the next one. The run waits for the server it asked
        for instead of asking again."""
        burst.write(EXAMPLE + _spot_pool(), FULL)
        hidden: list[dict] = []

        def listing_lags(polls: int) -> None:
            if polls == 1:
                burst.update(lambda w: hidden.extend(w["servers"]) or w.update(servers=[]))
            if polls == 2:
                burst.update(
                    lambda w: (
                        w.update(servers=hidden) or w["machines"].update({f"fleet-{n}": IDLE for n in burst.created()})
                    )
                )

        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=listing_lags))
        result = burst.run()
        made = burst.only_created()
        assert _pool_of(made) == "spot"
        assert _launched_on(result, burst.seen) == f"fleet-{made}"

    def test_a_pool_out_of_stock_falls_through_to_the_next_pool(self, burst):
        burst.write(EXAMPLE + HETZNER_FIRST + _spot_pool(), FULL, no_capacity=["burst"])
        burst.boots()
        result = burst.run()
        made = burst.only_created()
        assert _pool_of(made) == "spot"
        assert _launched_on(result, burst.seen) == f"fleet-{made}"
        out = _plain(result.output)
        assert re.search(r"not created burst-[0-9]+ in pool burst \(hetzner\): out of capacity", out), out

    def test_attach_if_running_never_creates_a_server(self, burst):
        burst.write(EXAMPLE + _spot_pool(), FULL)
        clock = burst.boots()
        result = burst.run("--attach-if-running")
        assert result.exit_code == 1, result.output
        assert burst.created() == [] and clock.sleeps == []


class TestWithNoPoolAbleToGrowItWaitsAndSaysSo:
    def test_every_pool_at_max_servers_waits_for_a_slot_and_says_why(self, burst):
        burst.write(
            EXAMPLE + _spot_pool(max_servers=1), {**FULL, "fleet-spot-1": busy(1)}, [_spot_server("i-1", "spot-1")]
        )
        clock = burst.boots()
        result = burst.run("--fleet-wait", "150")
        assert result.exit_code == 2, result.output
        assert burst.created() == []
        assert clock.sleeps == [placement.POLL_INTERVAL_S, placement.POLL_INTERVAL_S, 30.0]
        out = _plain(result.output)
        assert "every pool is at max_servers" in out, out
        assert "pool spot holds 1 of max_servers 1" in out, out
        assert "launch" not in burst.seen

    def test_fleet_wait_zero_creates_no_server_it_would_not_wait_for(self, burst):
        burst.write(EXAMPLE + _spot_pool(), FULL)
        result = burst.run("--fleet-wait", "0")
        assert result.exit_code == 2, result.output
        assert burst.created() == []
        out = _plain(result.output)
        assert "a pool can still grow" in out and "--fleet-wait" in out, out

    @pytest.mark.parametrize(
        "case, would_create",
        [
            ("an-empty-pool", True),
            ("a-free-slot-the-run-does-not-fit", True),
            ("a-full-pool", False),
            ("only-room-claimed-by-another-run", False),
            ("an-unlisted-pool", False),
            ("room-and-an-unclaimed-server-provisioning", False),
        ],
    )
    def test_fleet_wait_zero_says_a_pool_can_grow_exactly_when_a_waiting_run_would_create(
        self, burst, case, would_create
    ):
        """cassini-2i57.4: the hint names what `--fleet-wait N` would do. A
        server still provisioning that no other run claimed is capacity
        already asked for, so a waiting run creates none beside it. A free
        run slot the run does not fit in is not: placement already found no
        slot fits, so a waiting run creates one server where `cassini fleet
        up` would create none."""
        now = datetime.now(timezone.utc)
        fresh = {**_spot_server("i-7", "spot-7"), "created_at": (now - timedelta(minutes=2)).isoformat()}
        claimed = {**fresh, "labels": {**fresh["labels"], "cassini.claimed-by": "sa-0000feed"}}
        # One of worker-a-vm's two slots busy, 36 GB available: the 65 GB run does not fit.
        too_little = {"worker-a-vm": {"top_once": top_once(("run", "testing"), total=100.0, used=64.0)}}
        worlds: dict[str, tuple[str, dict, list[dict], dict]] = {
            "an-empty-pool": (_spot_pool(), FULL, [], {}),
            "a-free-slot-the-run-does-not-fit": (_spot_pool(), too_little, [], {}),
            "a-full-pool": (
                _spot_pool(max_servers=1),
                {**FULL, "fleet-spot-1": busy(1)},
                [_spot_server("i-1", "spot-1")],
                {},
            ),
            "only-room-claimed-by-another-run": (
                _spot_pool(max_servers=1),
                {**FULL, "fleet-spot-7": IDLE},
                [claimed],
                {},
            ),
            "an-unlisted-pool": (_spot_pool(), FULL, [], {"list_errors": {"spot": "RequestExpired"}}),
            # Not in the world's machines: unreadable, inside its window, never seen.
            "room-and-an-unclaimed-server-provisioning": (_spot_pool(max_servers=2), FULL, [fresh], {}),
        }
        config, machines, servers, extra = worlds[case]
        burst.write(EXAMPLE + config, machines, servers, **extra)

        result = burst.run("--fleet-wait", "0")
        assert result.exit_code == 2, result.output
        assert burst.created() == []
        hinted = "a pool can still grow" in _plain(result.output)

        burst.boots()
        burst.run("--fleet-wait", "150")
        assert bool(burst.created()) is would_create, burst.world()
        assert hinted is would_create, result.output


# --- reaching the server: the ssh alias (cassini-9rx5.25) -------------------

TAILNET = "tail0000.ts.net"
# How the pool's servers are reached: the image's user (the only one its
# cloud-init creates, cassini-2i57.4), and the pool's tailnet domain for the
# alias's HostName. The key is tests/fleet_keys.py's placeholder.
OVER_THE_TAILNET = f"""ssh_user = "{FLEET_USER}"
tailnet_domain = "{TAILNET}"
"""


class TestTheRunReachesItsServerByItsAlias:
    """Every probe and every ssh of the run goes to `fleet-<name>`, which
    only ~/.ssh/cassini-fleet.conf (CASSINI_FLEET_SSH_CONFIG here) defines.
    A server whose alias is missing is one the run cannot reach."""

    def _assert_reached_as_the_pool_says(self, burst, hosts: dict[str, dict[str, str]], name: str) -> None:
        entry = hosts.get(f"fleet-{name}")
        assert entry is not None, f"no Host fleet-{name} in {sorted(hosts)}"
        assert entry["HostName"] == f"{name}.{TAILNET}"
        assert entry["User"] == FLEET_USER
        assert entry["IdentityFile"] == str(burst.keys / "fleet-key")

    def test_a_server_created_for_the_run_has_its_alias_before_the_run_is_placed_on_it(self, burst):
        burst.write(EXAMPLE + _spot_pool() + OVER_THE_TAILNET, FULL)
        # The ssh file as it stood at the first pause: right after the
        # create, before the server is reachable and before any placement.
        at_first_pause: list[dict[str, dict[str, str]]] = []
        burst.boots(on_sleep=lambda polls: polls == 1 and at_first_pause.append(burst.aliases()))

        result = burst.run()

        made = burst.only_created()
        assert _launched_on(result, burst.seen) == f"fleet-{made}"
        [created_then] = at_first_pause
        self._assert_reached_as_the_pool_says(burst, created_then, made)
        # The run's first ssh to the machine it was placed on found the alias.
        self._assert_reached_as_the_pool_says(burst, ssh_hosts(burst.ssh_at["is_live"]), made)

    def test_a_listed_server_no_fleet_command_has_written_yet_gets_its_alias(self, burst):
        """Created by example's cron or another laptop's run: listed at the
        provider, absent from this machine's ssh file until a listing
        writes it. Placement's listing does."""
        burst.write(
            EXAMPLE + _spot_pool() + OVER_THE_TAILNET,
            {**FULL, "fleet-spot-41": IDLE},
            [_spot_server("i-41", "spot-41")],
        )
        burst.boots()

        result = burst.run()

        assert _launched_on(result, burst.seen) == "fleet-spot-41"
        assert burst.created() == []
        self._assert_reached_as_the_pool_says(burst, ssh_hosts(burst.ssh_at["is_live"]), "spot-41")

    def test_a_ready_server_with_no_alias_yet_is_placed_on_at_the_first_look(self, burst):
        """--fleet-wait 0 looks once. The server another machine created is
        ready, so that one look must reach it: its alias is written from the
        listing before any machine is read (cassini-9rx5.36)."""
        burst.write(
            EXAMPLE + _spot_pool() + OVER_THE_TAILNET,
            {**FULL, "fleet-spot-41": IDLE},
            [_spot_server("i-41", "spot-41")],
        )
        clock = burst.boots()

        result = burst.run("--fleet-wait", "0")

        assert _launched_on(result, burst.seen) == "fleet-spot-41"
        assert burst.created() == [] and clock.sleeps == []
        self._assert_reached_as_the_pool_says(burst, ssh_hosts(burst.ssh_at["is_live"]), "spot-41")

    def test_attach_if_running_finds_its_run_on_a_server_with_no_alias_yet(self, burst, tmp_path):
        """--attach-if-running looks once too: the worktree's run in flight on
        a server whose alias this machine has not written is found there."""
        wid = main.worktree_id(str(tmp_path))
        live_run = {"id": wid, "kind": "run", "phase": "testing", "age_s": 60}
        burst.write(
            EXAMPLE + _spot_pool() + OVER_THE_TAILNET,
            {**FULL, "fleet-spot-41": {"top_once": {**IDLE["top_once"], "runs": [live_run]}}},
            [_spot_server("i-41", "spot-41")],
        )

        burst.run("--attach-if-running")

        assert burst.seen["is_live"] == "fleet-spot-41", burst.seen
        assert burst.created() == []


class TestAServerCreatedTooSmallForTheRunIsNotFollowedByAnother:
    """The pool's server type offers less memory than the run's mem_gb (65
    here). The next server the same pools make would be the same size, so
    the run makes no second one: it waits for a run slot, and says why."""

    def test_one_server_is_created_and_the_run_says_it_does_not_fit(self, burst):
        burst.write(EXAMPLE + _spot_pool(max_servers=3), FULL)
        # Booted, reachable, idle, and 60 GB available.
        clock = burst.boots(reading={"top_once": top_once(total=64.0, used=4.0)})

        result = burst.run("--fleet-wait", "300")

        assert result.exit_code == 2, result.output
        made = burst.only_created()
        assert _pool_of(made) == "spot"
        assert "launch" not in burst.seen
        # cassini-2i57.58: the probe's first answer (one probe pause), then
        # the whole pauses of the looks after it: nothing is watched once
        # the server is read, so the wait sleeps them whole.
        assert clock.sleeps == [placement.CREATED_PROBE_PAUSE_S, 60.0, 60.0, 60.0, 60.0, 55.0]
        out = _plain(result.output)
        assert f"{made} 60 GB available, needs 65" in out, out
        assert "creating no more servers for this run" in out, out
        assert "not reachable yet" not in out, out

    def test_a_created_server_another_run_took_first_does_not_stop_growth(self, burst):
        """The server is big enough (128 GB) but another worktree's run landed
        on it before this one could: 58 GB is free now, not 65. Its size is
        not what is short, so the fleet grows and the run gets a server of
        its own (cassini-9rx5.36)."""
        burst.write(EXAMPLE + _spot_pool(max_servers=3, runs_per_server=2), FULL)
        taken = {"top_once": top_once(("run", "testing"), total=128.0, used=70.0)}

        def booted(polls: int) -> None:
            # Each server the provider created is reachable at the next
            # pause: the first with another run on it, every later one idle.
            names = burst.created()
            burst.update(
                lambda w: w["machines"].update({f"fleet-{n}": taken if i == 0 else IDLE for i, n in enumerate(names)})
            )

        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=booted))

        result = burst.run("--fleet-wait", "300")

        first, second = burst.created()
        assert _pool_of(first) == _pool_of(second) == "spot"
        assert _launched_on(result, burst.seen) == f"fleet-{second}"
        out = _plain(result.output)
        assert "creating no more servers for this run" not in out, out
        assert f"placed on {second}" in out, out

    def test_a_created_server_too_small_stops_growth_even_once_another_run_fills_it(self, burst):
        """64 GB in all is too small for 65 whatever runs there. Another run
        taking its one slot leaves it no bigger, so no second server is made
        for this run (cassini-9rx5.36)."""
        burst.write(EXAMPLE + _spot_pool(max_servers=3), FULL)
        clock = burst.boots(reading={"top_once": top_once(("run", "testing"), total=64.0, used=30.0)})

        result = burst.run("--fleet-wait", "300")

        assert result.exit_code == 2, result.output
        made = burst.only_created()
        assert "launch" not in burst.seen
        assert clock.sleeps == [placement.CREATED_PROBE_PAUSE_S, 60.0, 60.0, 60.0, 60.0, 55.0]
        out = _plain(result.output)
        assert f"{made} 64 GB in all, needs 65" in out, out
        assert "creating no more servers for this run" in out, out


# --- a server it created reads unreachable once (cassini-9rx5.46) -----------


class TestAServerItCreatedIsWaitedForThroughItsProvisioningWindow:
    """Live burst, 2026-11-23: the controller read a run's new server
    completely and stamped cassini.seen-at; the run's next reading of it was
    incomplete, so it read unreachable rather than provisioning, and the run
    bought a second server it never used. A server this wait created is on
    its way until its pool's provisioning window has passed since its
    creation, whatever one reading of it says. Reconcile judges the same
    server as it did: the seen-at rule is the controller's."""

    @staticmethod
    def _seen_then_unreadable(burst, name: str, age: timedelta = timedelta(0)) -> None:
        """The controller read `name` completely just now and stamped its
        seen-at; this run's reading of it is incomplete. `age`: how long ago
        the provider created it."""
        now = datetime.now(timezone.utc)

        def change(state: dict) -> None:
            for listed in state["servers"]:
                if listed["name"] == name:
                    listed["labels"] = {**listed["labels"], "cassini.seen-at": str(int(now.timestamp()))}
                    if age:
                        listed["created_at"] = (now - age).isoformat()
            state["machines"][f"fleet-{name}"] = {"unreachable": "ssh: connect to host: Connection refused"}

        burst.update(change)

    @staticmethod
    def _verdict(name: str) -> dict:
        """Reconcile's dry-run decision for `name` on the world as it stands."""
        result = CliRunner().invoke(main.app, ["fleet", "reconcile", "--json"])
        assert result.exception is None or isinstance(result.exception, SystemExit), result.output
        return {d["name"]: d for d in json.loads(result.stdout)["decisions"]}[name]

    def test_a_server_seen_by_the_controller_then_read_incomplete_is_waited_for_not_bought_again(self, burst):
        burst.write(EXAMPLE + _spot_pool(max_servers=3), FULL)
        verdicts: list[dict] = []

        def meanwhile(polls: int) -> None:
            made = burst.created()[0]
            if polls == 1:
                self._seen_then_unreadable(burst, made)
                verdicts.append(self._verdict(made))
            if polls == 3:
                burst.update(lambda w: w["machines"].update({f"fleet-{made}": IDLE}))

        clock = _FakeTime(on_sleep=meanwhile)
        burst.monkeypatch.setattr(placement, "time", clock)

        result = burst.run()

        made = burst.created()[0]
        assert burst.created() == [made], "the run bought a second server while its own was on its way"
        assert _launched_on(result, burst.seen) == f"fleet-{made}"
        assert clock.sleeps == [placement.CREATED_PROBE_PAUSE_S] * 3
        out = _plain(result.output)
        # cassini-2i57.58: the wait's probes say the unread machine, each
        # with its time and reason, until the one that answers; no look
        # waits on it any more, so it is never read unreachable by one.
        # The reason is said once while it holds (cassini-2i57.67).
        assert out.count(f"{made} not ready: ssh: connect to host: Connection refused") == 1, out
        # Deletion judges it as before: unreachable since its seen-at, kept.
        [verdict] = verdicts
        assert (verdict["state"], verdict["verdict"]["action"], verdict["verdict"]["rule"]) == (
            "unreachable",
            "keep",
            "unreachable",
        ), verdict

    def test_past_its_provisioning_window_the_run_grows_again(self, burst):
        """16 minutes after its creation (the pool's provision timeout is 15)
        the server it created is not coming, and the run creates another."""
        burst.write(EXAMPLE + _spot_pool(max_servers=3), FULL)
        verdicts: list[dict] = []

        def meanwhile(polls: int) -> None:
            first = burst.created()[0]
            if polls == 1:
                self._seen_then_unreadable(burst, first, age=timedelta(minutes=16))
                verdicts.append(self._verdict(first))
            # The first never answers, so the look past its window makes a
            # second; that one boots as soon as it exists (cassini-2i57.58:
            # the wait's pauses are probe-sized, not look-sized).
            burst.update(lambda w: w["machines"].update({f"fleet-{n}": IDLE for n in burst.created()[1:]}))

        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=meanwhile))

        result = burst.run()

        first, second = burst.created()
        assert _launched_on(result, burst.seen) == f"fleet-{second}"
        [verdict] = verdicts
        assert (verdict["state"], verdict["verdict"]["action"], verdict["verdict"]["rule"]) == (
            "unreachable",
            "keep",
            "unreachable",
        ), verdict

    @pytest.mark.parametrize(
        "taken",
        [
            {"status": "reclaimed"},
            # cassini-2i57.23: EC2 shutting the instance down is it going
            # away, reclaim or no reclaim; before, only a reclaim was.
            {"status": "shutting-down"},
            {"status": "shutting-down", "reason": "Server.SpotInstanceTermination"},
        ],
    )
    def test_a_server_it_created_that_its_provider_took_back_is_not_waited_for(self, burst, taken):
        """Seen, then reclaimed or shut down inside its window (a spot
        interruption, or any deletion): the provider's listing says it is
        going, so it is not coming, and the run creates another at its next
        look."""
        burst.write(EXAMPLE + _spot_pool(max_servers=3), FULL)

        def meanwhile(polls: int) -> None:
            first = burst.created()[0]
            if polls == 1:
                self._seen_then_unreadable(burst, first)

                def taken_back(state: dict) -> None:
                    for listed in state["servers"]:
                        if listed["name"] == first:
                            listed.update(taken)

                burst.update(taken_back)
            # The taken-back server never answers, so the look that reads it
            # gone makes a second; that one boots as soon as it exists
            # (cassini-2i57.58: the wait's pauses are probe-sized).
            burst.update(lambda w: w["machines"].update({f"fleet-{n}": IDLE for n in burst.created()[1:]}))

        clock = _FakeTime(on_sleep=meanwhile)
        burst.monkeypatch.setattr(placement, "time", clock)

        result = burst.run()

        first, second = burst.created()
        assert _launched_on(result, burst.seen) == f"fleet-{second}"
        # One whole look's pause of probing a server that never answers,
        # then the wait's second minute's backed-off pause until the second
        # answers (cassini-2i57.58; the interval backs off, .67).
        assert sum(clock.sleeps) == placement.POLL_INTERVAL_S + 2 * placement.CREATED_PROBE_PAUSE_S


# --- reclaimed ----------------------------------------------------------------


@pytest.fixture
def placed(request):
    """test_fleet_routing's `world`: a real `cassini run` whose real launch
    record names the machine it was placed on."""
    return request.getfixturevalue("world")


def _reclaim(placed, config: str, spot: dict, machines: dict) -> None:
    """AWS took the spot server back: its listing says reclaimed, and nothing answers there."""
    placed.write(config, machines, [{**spot, "status": "reclaimed"}])


class TestARunOnAReclaimedServerReadsReclaimed:
    def test_status_reads_reclaimed_and_never_a_test_failure(self, placed):
        config, spot = _placed_on_a_spot_server(placed)
        _reclaim(placed, config, spot, {"worker-a-vm": busy(3), "worker-vm": busy(1)})
        result = placed.invoke("status", "--json")
        assert result.exit_code == 0, result.output
        record = json.loads(result.stdout.strip().splitlines()[-1])
        assert record["state"] == "reclaimed", record
        assert code(record) is None and record["exit_code"] is None, record
        assert "spot-1" in record["cause"] and "reclaimed" in record["cause"], record
        out = _plain(result.output)
        assert "state : reclaimed" in out, out
        assert "not a test failure" in out, out
        # The machine is gone: nothing asks it.
        assert placed.reads == [], placed.reads

    def test_the_worktrees_next_run_is_placed_rather_than_refused(self, placed):
        """An unreadable recorded machine refuses the next run, since its run
        may still be live there. A reclaimed one holds no run."""
        config, spot = _placed_on_a_spot_server(placed)
        _reclaim(placed, config, spot, {"worker-a-vm": busy(2), "worker-vm": busy(1)})
        result = placed.invoke("run", "--detach")
        assert result.exit_code == 0, result.output
        assert {host for name, host in placed.reads if name == "start_run"} == {"worker-a-vm"}

    def test_a_run_followed_to_its_end_says_reclaimed_and_exits_75(self, placed):
        config, spot = _placed_on_a_spot_server(placed)

        def server_taken_back(*a, **k):
            _reclaim(placed, config, spot, {"worker-a-vm": busy(3), "worker-vm": busy(1)})
            raise lifecycle.DaemonRefused("ssh: connect to host fleet-spot-1: Connection timed out")

        placed.monkeypatch.setattr(main.follow_mod, "follow_supervisor", server_taken_back)
        # The worktree's run is in flight on spot-1, so this attaches and follows it.
        placed.monkeypatch.setattr(main.state, "is_live", lambda *a, **k: True)
        live_run = {"id": placed.wid, "kind": "run", "phase": "testing", "age_s": 60}
        spot_live = {"top_once": {**IDLE["top_once"], "runs": [live_run]}}
        placed.write(config, {"worker-a-vm": busy(3), "worker-vm": busy(1), "fleet-spot-1": spot_live}, [spot])
        result = placed.invoke("run", "--nodetach")
        assert result.exit_code == 75, result.output
        out = _plain(result.output)
        assert "reclaimed" in out and "not a test failure" in out, out
        assert "could not reach the daemon" not in out, out
