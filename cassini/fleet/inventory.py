"""The fleet's read side: list every pool, read every machine, assess each (cassini-2i57.5).

`status(ctx)` takes one snapshot through a FleetContext (fleet/context.py):
the configured machines, each pool's temporary servers as its own provider
lists them, and one reading of every machine, in parallel, through the
context's probe. Placement (placement.py, cassini-2i57.11) and the
controller (reconcile.py) both read the fleet here, so the scale-up path no
longer sits on the far side of an import cycle from the read side, which is
what once forced a `grow` hook on the placement wait (the review's AR-01,
root 1).

A machine's reading never costs the others theirs. `ports.MachineProbe`
promises never to raise; `observe()` holds every probe to it, so a probe
that breaks the promise reads that machine incomplete, naming the exception
(PP-02), and the domain offers no capacity there and never calls it idle. A
pool that cannot be listed does not raise either: every other machine is
still reported, and `pool_errors` says why that pool's servers are absent.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from cassini import launchstamp
from cassini.fleet.context import FleetContext, ProviderFor
from cassini.fleet.credentials import ParameterUnreadable
from cassini.fleet.domain import (
    CloudServer,
    FailedAt,
    FleetValue,
    Machine,
    MachineView,
    Observation,
    Pool,
    Provider,
    Selector,
    assess,
    ephemeral_machine,
    labelled,
)
from cassini.fleet.outcome import describe
from cassini.fleet.ports import MachineProbe


@dataclass(frozen=True)
class Listing:
    """What one look listed, before any machine is read: every configured
    machine and every listed temporary server, the configured pools, and
    why a pool's servers are missing (FleetStatus.pool_errors). Enough to
    write the fleet's ssh configuration (service.write_ssh) before the probe
    reaches a server by its alias (cassini-9rx5.36)."""

    pools: tuple[Pool, ...]
    machines: tuple[Machine, ...]
    pool_errors: Mapping[str, str] = field(default_factory=dict)

    def pool_machines(self, name: str) -> tuple[Machine, ...]:
        """The listed temporary servers of the pool called `name`."""
        return tuple(machine for machine in self.machines if machine.in_pool(name))


@dataclass(frozen=True)
class FleetStatus:
    config_path: Path
    observed_at: datetime
    machines: tuple[MachineView, ...]
    # The context this snapshot was read through: a decision acting on it
    # (reconcile's, a waiting run's growth and stamps) uses the same
    # providers, probe and archives (cassini-2i57.5).
    context: FleetContext = field(compare=False, repr=False)
    # Every configured pool, in the order placement and scale-up try them.
    pools: tuple[Pool, ...] = ()
    # Why a pool's servers are missing from `machines`, by pool name: its
    # provider could not be listed. A pool absent here was listed. An
    # unlisted pool is never reported as an empty one.
    pool_errors: Mapping[str, str] = field(default_factory=dict)
    # The ssh aliases this machine's full-run launch records name
    # (launchstamp.full_run_hosts, cassini-2i57.9): a server one names had a
    # run launched on it.
    launched: frozenset[str] = frozenset()
    # The servers a pool's listing returned that its provider witnesses
    # gone (CloudServer.gone: EC2 keeps a terminated instance listed for a
    # while, cassini-2i57.23). No machine: never read, placed on, decided
    # for, or counted toward max_servers.
    gone: tuple[Machine, ...] = ()

    @property
    def free_slots(self) -> int:
        return sum(view.free_slots for view in self.machines)

    @property
    def full_runs(self) -> int:
        return sum(view.full_runs for view in self.machines)

    def pool_named(self, name: str | None) -> Pool | None:
        """The configured pool called `name`; None for None (a permanent
        machine's) or a name no pool has."""
        return next((pool for pool in self.pools if pool.name == name), None)

    def pool_views(self, name: str) -> tuple[MachineView, ...]:
        """The temporary servers of the pool called `name`, as this snapshot
        read them: what its max_servers counts, and what min_idle_servers
        keeps warm."""
        return tuple(view for view in self.machines if view.machine.in_pool(name))

    @property
    def listing(self) -> Listing:
        """What the look that took this snapshot listed."""
        return Listing(self.pools, tuple(view.machine for view in self.machines), self.pool_errors)


def observe(probe: MachineProbe, machine: Machine) -> Observation:
    """One reading of `machine`, never an exception: a probe that raises,
    or returns something other than an Observation, against its port's
    promise, reads the machine incomplete naming what it did, and failed in
    the controller (cassini-2i57.9): a probe that cannot run here says nothing
    about the machine."""
    try:
        reading = probe.observe(machine)
    except Exception as exc:  # noqa: BLE001 -- the reading that names it is the report
        return Observation(complete=False, error=f"the probe raised {describe(exc)}", failed_at=FailedAt.CONTROLLER)
    if not isinstance(reading, Observation):
        return Observation(
            complete=False,
            error=f"the probe returned {type(reading).__name__}, not a reading",
            failed_at=FailedAt.CONTROLLER,
        )
    return reading


def pool_machines(
    pool: Pool, providers: ProviderFor, listing: Callable[[Pool], list[CloudServer]] | None = None
) -> tuple[tuple[Machine, ...], str | None]:
    """The pool's servers, or () and why its provider could not list them:
    every one the provider listed, those it lists as gone included
    (CloudServer.gone), which status() sets apart. An ssm: token that cannot
    be read is not the pool's error: it stops the command
    (ParameterUnreadable, cassini-2i57.31)."""
    try:
        servers = (
            listing(pool)
            if listing is not None
            else providers(pool).list_servers(Selector.of(FleetValue.EPHEMERAL, pool.name))
        )
    except ParameterUnreadable:
        raise
    except Exception as exc:  # noqa: BLE001 -- reported, never swallowed
        return (), describe(exc)
    return tuple(ephemeral_machine(server, pool) for server in sorted(servers, key=lambda s: s.name)), None


@dataclass(frozen=True)
class OrphanScan:
    """Provider-wide observations for reporting removed pools."""

    servers: tuple[tuple[Provider, CloudServer], ...]
    errors: Mapping[str, str]


def _provider_scope(pool: Pool) -> tuple[Provider, str | None, str | None]:
    # Hetzner's endpoint and default token are command-wide. EC2's market,
    # AZ preferences and volume settings do not scope DescribeInstances.
    if pool.aws is not None:
        return pool.provider, pool.aws.profile, pool.aws.region
    return pool.provider, pool.token_file, None


def scan_orphans(pools: tuple[Pool, ...], providers: ProviderFor) -> OrphanScan:
    """List across the scopes the current configuration can still reach.

    A healthy scope needs only one broad listing. A failed representative
    leaves its scope eligible for another pool's reader. Different access
    configurations can reach the same server, so identify it by generation.
    Include terminal witnesses and configured-pool rows to check journal hints.
    """
    listed: set[tuple[Provider, str | None, str | None]] = set()
    servers: dict[tuple[Provider, str, datetime], CloudServer] = {}
    errors: dict[str, str] = {}
    for pool in pools:
        scope = _provider_scope(pool)
        if scope in listed:
            continue
        try:
            found = providers(pool).list_servers(Selector.of(FleetValue.EPHEMERAL))
        except ParameterUnreadable:
            raise
        except Exception as exc:  # noqa: BLE001 -- one failed read leaves the other scopes visible
            errors[pool.name] = describe(exc)
            continue
        listed.add(scope)
        for server in sorted(found, key=lambda s: (s.name, s.id)):
            if labelled(server.labels, FleetValue.EPHEMERAL):
                key = pool.provider, server.id, server.created_at
                if key not in servers or server.gone:
                    servers[key] = server
    return OrphanScan(tuple((provider, server) for (provider, _, _), server in servers.items()), errors)


def status(
    ctx: FleetContext,
    *,
    now: datetime | None = None,
    on_listed: Callable[[Listing], None] | None = None,
    reuse_listings: bool = False,
) -> FleetStatus:
    """Observe every machine once, permanent and temporary, and assess each.

    Each pool is listed through its own provider, `ctx.providers(pool)`,
    in order. Ordinary read-side callers may coalesce Hetzner metadata for
    at most 30 seconds; live probes are always fresh. Mutation planners
    leave `reuse_listings` false, so their provider reads stay fresh.
    `on_listed(listing)` runs once every pool
    is listed and before any machine is read: the probe reaches a temporary
    server by its `fleet-<name>` alias, so a caller writes the ssh file
    there (cassini-9rx5.36), or a server listed for the first time reads
    unreachable.

    A server its provider lists as gone (CloudServer.gone, cassini-2i57.23)
    is set apart in FleetStatus.gone: it is no machine, and no probe reads it.
    """
    cfg = ctx.config
    # Injectable, like every clock that will feed a TTL decision
    # (tests/test_guards_second_reaper_clock.py): the reap step reads this.
    if now is None:
        now = datetime.now(timezone.utc)
    machines = cfg.machines
    gone: tuple[Machine, ...] = ()
    errors: dict[str, str] = {}
    for pool in cfg.pools:
        cached = ctx.inventory_cache if reuse_listings else None
        servers, error = pool_machines(pool, ctx.providers, cached.read if cached is not None else None)
        machines += tuple(m for m in servers if m.server is None or not m.server.gone)
        gone += tuple(m for m in servers if m.server is not None and m.server.gone)
        if error is not None:
            errors[pool.name] = error
    if on_listed is not None:
        on_listed(Listing(cfg.pools, machines, errors))
    if not machines:
        return FleetStatus(cfg.path, now, (), ctx, cfg.pools, errors, launchstamp.full_run_hosts(), gone)
    # The ssh key the probe reads each server with, an ssm: one read now,
    # its first use (cassini-2i57.31). Outside observe(): a key that cannot
    # be read stops the command rather than reading every server incomplete.
    ctx.reach(machines)
    with ThreadPoolExecutor(max_workers=len(machines)) as workers:
        observations = list(workers.map(partial(observe, ctx.probe), machines))
    views = tuple(assess(m, o, now) for m, o in zip(machines, observations, strict=True))
    return FleetStatus(cfg.path, now, views, ctx, cfg.pools, errors, launchstamp.full_run_hosts(), gone)


class SnapshotProbe:
    """A MachineProbe that answers from one snapshot already taken, so
    growing the fleet does not read every machine a second time. A machine
    the snapshot did not read (a server listed since) reads incomplete:
    never a place to put a run on."""

    def __init__(self, snapshot: FleetStatus) -> None:
        self._read = {view.machine.ssh_alias: view.observation for view in snapshot.machines}

    def observe(self, machine: Machine) -> Observation:
        return self._read.get(machine.ssh_alias) or Observation(complete=False, error="not in the placement's reading")
