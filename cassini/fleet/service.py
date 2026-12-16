"""The fleet's choice of a machine for one full run, on one snapshot.

One of the fleet modules code outside `cassini/fleet/` may import, with
`cli.py` and `placement.py` (FLEET_FACADES, tests/test_import_boundaries.py).
It chooses on one snapshot of the fleet, which inventory.py takes through
one FleetContext (fleet/context.py, cassini-2i57.5): every word it writes (a
selector, an alias, a status) is fleet/domain.py's, and every verdict (the
grow step, a pool's room) fleet/policy.py's (cassini-2i57.4). It holds no
state between calls.

`cassini run`'s placement use case, which lists, reserves, stamps, grows and
waits, is fleet/placement.py (cassini-2i57.11): it calls place() and
choose() for each look's choice, and the readers below for the launch record
and the refusal. The read side, the cloud-init and the growth records live in
inventory.py, cloudinit.py and reconcile.py; their names stay here (status,
Listing, FleetStatus, user_data, Growth, scale_up_plan, the errors)
for fleet/cli.py and cassini/main.py.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from cassini import launchstamp
from cassini.fleet import archive, controller, domain, inventory, launching, policy, sshconfig, transitions
from cassini.fleet import config as config_mod
from cassini.fleet import context as context_mod
from cassini.fleet import journal as journal_mod
from cassini.fleet.archive import ArchivedRun as ArchivedRun
from cassini.fleet.cloudinit import user_data as user_data
from cassini.fleet.config import FleetConfigError, FleetNotConfigured
from cassini.fleet.context import FleetContext, ProviderFor
from cassini.fleet.context import ProviderUnavailable as ProviderUnavailable
from cassini.fleet.controller import ControllerError as ControllerError
from cassini.fleet.domain import POOL_LABEL, Machine, MachineView, Observation, Pool
from cassini.fleet.domain import CloudServer as CloudServer
from cassini.fleet.gate import Deleted
from cassini.fleet.inventory import FleetStatus, Listing
from cassini.fleet.inventory import SnapshotProbe as SnapshotProbe
from cassini.fleet.launching import CancellationPending as CancellationPending
from cassini.fleet.launching import Pending as PendingLaunch
from cassini.fleet.launching import PreparationResult as PreparationResult
from cassini.fleet.ports import MachineProbe
from cassini.fleet.ports import ProviderError as ProviderError
from cassini.fleet.reconcile import Growth, scale_up_plan


def user_billing_identity() -> str | None:
    """Explicit billing identity, else Git's; metadata grants no permissions."""
    from cassini import initiator, repo

    try:
        configured = config_mod.load()
    except FleetConfigError:
        # Explicit-host execution may already have warned and retained the
        # box's cap. Optional billing metadata cannot refuse that launch.
        return None
    if configured is not None and configured.billing_identity:
        return configured.billing_identity
    try:
        found = initiator.of(repo.billing_identity(), source="git-user-email")
    except ValueError:
        return None
    return found.canonical if found is not None else None


def remember_billing_builder(ctx: FleetContext, pool: Pool, server: CloudServer) -> None:
    from cassini.fleet import billing_service

    billing_service.remember_builder(ctx, pool, server)


def remember_billing_builder_deletion(
    ctx: FleetContext, pool: Pool, deletion: Deleted, *, original: CloudServer | None = None
) -> None:
    from cassini.fleet import billing_service

    billing_service.remember_builder_deletion(ctx, pool, deletion, original=original)


def archived_run(
    wid: str, run_id: str, *, controller_fallback: bool = False
) -> AbstractContextManager[ArchivedRun | None]:
    """Open an exact completed run through the fleet's configured archive.

    Configuration is read before returning the context, so a CLI can render
    its refusal separately from failures while copying results.
    """
    configured = config_mod.load()
    if configured is None:
        return nullcontext(None)
    roots = tuple(dict.fromkeys(Path(pool.archive_root).expanduser() for pool in configured.pools if pool.archive_root))
    if configured.results_archive_root is not None:
        roots = tuple(dict.fromkeys((Path(configured.results_archive_root).expanduser(), *roots)))
    remote = controller.configured_host(configured.controller_host) if controller_fallback else None
    return archive.open_run(roots, wid, run_id, controller_host=remote)


def pending_launch(wid: str, run_id: str, *, enabled: bool = True) -> AbstractContextManager[PendingLaunch | None]:
    """Own preparation or attach to the same worktree's active launcher."""
    return launching.hold(wid, run_id, enabled=enabled)


def pending_run(run_id: str | None = None, *, wid: str | None = None) -> PendingLaunch | None:
    """The active local preparation's identity, when its kernel lock is held."""
    return launching.find(run_id, wid=wid)


def preparation_run_id(wid: str) -> str | None:
    """The request ID transferred with the internal worker's lock."""
    return launching.child_run_id(wid)


def preparation_result(run_id: str | None = None, *, wid: str | None = None) -> PreparationResult | None:
    """A completed preparation's exact handoff, attachment alias or failure."""
    return launching.result(run_id, wid=wid)


def cancel_preparation(run_id: str | None = None, *, wid: str | None = None) -> PendingLaunch | None:
    """Cancel the exact local preparation, or leave a handoff to normal kill."""
    return launching.cancel(run_id, wid=wid)


def preparation_server(pending: PendingLaunch) -> str | None:
    """The temporary server that remains to be explicitly cleaned up."""
    return domain.server_of_alias(pending.host or "")


def server_alias(name: str) -> str:
    """The SSH address corresponding to a fleet server's provider name."""
    return domain.alias_for(name)


def status(
    *,
    probe: MachineProbe | None = None,
    providers: ProviderFor | None = None,
    now: datetime | None = None,
    on_listed: Callable[[Listing], None] | None = None,
    context: FleetContext | None = None,
) -> FleetStatus:
    """inventory.status() through `context`, or a context built now
    (context.build()), with the probe or providers a caller hands in
    instead of its own. Raises FleetNotConfigured when no configuration
    file exists and FleetConfigError when one exists but cannot be used.
    `on_listed` is inventory.status()'s: the ssh file is written there."""
    ctx = context_mod.resolve(context, probe=probe, providers=providers)
    return inventory.status(ctx, now=now, on_listed=on_listed, reuse_listings=True)


def write_ssh(
    fleet: FleetStatus | Listing, created: Iterable[CloudServer] = (), deleted: frozenset[str] = frozenset()
) -> sshconfig.SshConfig | None:
    """Rewrite the fleet's ssh configuration from `fleet`'s listing, with
    the `created` servers added and the `deleted` server ids taken out
    (cassini-9rx5.21). A created server the listing already holds is
    written once. A pool that could not be listed keeps the hosts the file
    had. A fleet with no pool writes nothing and returns None.

    The one writer of ~/.ssh/cassini-fleet.conf: every `cassini fleet`
    command that lists servers (fleet/cli.py), and `cassini run`'s placement
    on every look and after every server it creates (cassini-9rx5.25), so a
    server is reachable by `fleet-<name>` before a run is placed on it.
    Placement writes from the look's Listing, before the look reads any
    machine (status's `on_listed`, cassini-9rx5.36).

    Raises OSError when the file cannot be written and ValueError for a
    value it cannot write safely (sshconfig.write), before anything on
    disk changes.
    """
    listed = fleet.listing if isinstance(fleet, FleetStatus) else fleet
    if not listed.pools:
        return None
    servers: dict[str, dict[str, CloudServer]] = {pool.name: {} for pool in listed.pools}
    for pool in listed.pools:
        for machine in listed.pool_machines(pool.name):
            if machine.server is not None:
                servers[pool.name][machine.server.id] = machine.server
    for server in created:
        pool_name = server.labels.get(POOL_LABEL)
        if pool_name in servers:
            servers[pool_name].setdefault(server.id, server)
    listing = [
        (
            pool,
            None
            if pool.name in listed.pool_errors
            else [s for s in servers[pool.name].values() if s.id not in deleted],
        )
        for pool in listed.pools
    ]
    return sshconfig.write(listing, deleted=deleted)


def forget_builder_ssh(server_id: str) -> None:
    """Remove a confirmed-deleted builder without replacing any worker pool."""
    if sshconfig.default_path().exists():
        sshconfig.write((), deleted=frozenset({server_id}))


def write_ssh_report(
    fleet: FleetStatus | Listing,
    created: Iterable[CloudServer] = (),
    deleted: frozenset[str] = frozenset(),
    *,
    hint: bool = True,
) -> tuple[str, ...]:
    """write_ssh(), and what to say about it: the file that could not be
    written, or, with `hint`, a ~/.ssh/config that does not include it.
    Never raises for the file: the caller's own work stands either way.

    The one rendering of both lines (the review's DRY-07 and CON-07): the
    `cassini fleet` commands print them on stderr (fleet/cli.py), and `cassini
    run`'s placement says each once as it goes (fleet/placement.py)."""
    try:
        written = write_ssh(fleet, created, deleted)
    except (OSError, ValueError) as exc:
        return (f"fleet ssh configuration not written: {exc}",)
    if written is None or not hint or written.included:
        return ()
    return (
        f"{written.path.parent / 'config'} does not include the fleet's ssh configuration; add this line "
        f"above its first Host block to reach fleet servers as fleet-<name>: {written.include_line}",
    )


class _Unprobed:
    """A MachineProbe that reads no machine: a listing is all the ssh
    configuration needs, and a probe takes seconds per machine."""

    def observe(self, machine: Machine) -> Observation:
        return Observation(complete=False, error="not probed")


def relisted(context: FleetContext) -> FleetStatus:
    """The fleet listed again through `context`, reading no machine: what
    `cassini fleet kill` writes the ssh configuration from after its
    deletion."""
    return status(probe=_Unprobed(), context=context)


def configured() -> bool:
    """Whether a fleet configuration is there, without reading a machine
    (config.present: one that cannot be read counts, and load() says why)."""
    return config_mod.present()


@dataclass(frozen=True)
class Placement:
    """Where one full run goes, decided from one snapshot.

    `chosen` is None when nothing fits; `reason` then describes the fleet
    state in one line. `in_flight` is True when `chosen` is where this
    worktree's full run is already live, so the caller attaches there rather
    than launching a second one beside it on another machine.
    """

    status: FleetStatus
    chosen: MachineView | None
    reason: str
    in_flight: bool = False
    # cassini-9rx5.22: what this look did to grow the fleet when nothing
    # fitted; None when it did not try.
    growth: Growth | None = None
    # Every server the wait that returned this placement created, in order.
    created: tuple[str, ...] = ()
    # cassini-9rx5.34: the claim of the wait that took this look, which
    # every server it creates carries (domain.new_claim); None outside a wait.
    claim: str | None = None
    # The pools the wait no longer creates in: a server it created there
    # arrived too small for the run.
    passed_over: tuple[str, ...] = ()
    # cassini-9rx5.43: the run slot reserved for this run on `chosen`, on the
    # box itself, before anything is synced; None when none was.
    slot: int | None = None
    # The machines this look chose first whose reservation the box refused:
    # another run reserved or took their last slot after the snapshot read
    # it free. Counted full for this look.
    refused: tuple[str, ...] = ()

    @property
    def env(self) -> Mapping[str, str]:
        """What a full run on the chosen machine starts with, from its own
        `env` table or its pool's (cassini-9rx5.13); empty when nothing was
        chosen or the machine sets none."""
        return self.chosen.machine.env if self.chosen is not None else {}

    @property
    def mem_total_gb(self) -> float | None:
        """The chosen machine's MemTotal in GB from the reading placement
        took (cassini-9rx5.19), so the run's defaults are sized from the same
        figure that chose it; None when nothing was chosen or that reading
        carried no memory figure."""
        if self.chosen is None:
            return None
        total = self.chosen.observation.mem_total_gb
        return total if total > 0 else None

    @property
    def machine_type(self) -> str | None:
        """What kind of machine was chosen, the key of a profile's measured
        run variables (cassini-9rx5.32): a temporary server's provider type
        (`c7a.24xlarge`, `ccx63`) from its listing, a permanent machine's
        name, which is the only thing that identifies its hardware. None when
        nothing was chosen or the listing gave the server no type."""
        if self.chosen is None:
            return None
        machine = self.chosen.machine
        if machine.server is None:
            return machine.name
        return machine.server.server_type or None


def _slots(view: MachineView) -> str:
    return f"{view.free_slots} of {view.machine.max_runs} run slots free"


def _describe(view: MachineView, mem_gb: float | None, claim: str | None = None, refused: tuple[str, ...] = ()) -> str:
    """One machine's state in a few words, for the line printed while waiting."""
    name, state = view.machine.name, view.state.value
    held = ", claimed by another waiting run" if domain.taken_by_another(view, claim) else ""
    if name in refused:
        held += ", every run slot reserved or taken on the box"
    if view.capacity is domain.Capacity.UNKNOWN:
        return f"{name} {state}{held}"
    if view.free_slots > 0 and not domain.fits(view, mem_gb):
        return f"{name} {view.observation.mem_available_gb:.0f} GB available, needs {mem_gb:.0f}{held}"
    return f"{name} {state} {view.full_runs}/{view.machine.max_runs}{held}"


def fleet_line(
    snapshot: FleetStatus, mem_gb: float | None = None, claim: str | None = None, refused: tuple[str, ...] = ()
) -> str:
    """Every machine's state on one line, for a person deciding whether to
    wait. A server another waiting run's claim holds says so, and so does a
    machine whose box refused this run a reservation (`refused`): each is why
    a free slot there does not take this run."""
    parts = [_describe(view, mem_gb, claim, refused) for view in snapshot.machines] or ["no machines configured"]
    parts += [f"pool {name} not listed: {error}" for name, error in snapshot.pool_errors.items()]
    return " · ".join(parts)


def place(
    *,
    wid: str | None = None,
    mem_gb: float | None = None,
    probe: MachineProbe | None = None,
    providers: ProviderFor | None = None,
    now: datetime | None = None,
    on_listed: Callable[[Listing], None] | None = None,
    claim: str | None = None,
    context: FleetContext | None = None,
    prefer: str | None = None,
) -> Placement:
    """Choose a machine for one full run from one fresh snapshot.

    A machine already running `wid`'s live full run comes first, whatever its
    free slots: `cassini run` attaches to a run in flight instead of launching
    a second one, and only the machine holding it can answer that check.
    Otherwise the domain chooses (domain.place): the machine `prefer` names,
    the one `wid`'s last full run went to, when the run fits it
    (cassini-2i57.11), then temporary servers in pool order, leaving out a
    server another waiting run's claim holds; `claim` is this run's own
    (cassini-9rx5.34). Raises what status() raises; `on_listed` and
    `context` are status()'s.
    """
    snapshot = status(probe=probe, providers=providers, now=now, on_listed=on_listed, context=context)
    return choose(snapshot, wid, mem_gb, claim, prefer=prefer)


def choose(
    snapshot: FleetStatus,
    wid: str | None,
    mem_gb: float | None,
    claim: str | None,
    refused: tuple[str, ...] = (),
    prefer: str | None = None,
) -> Placement:
    """place()'s choice on a snapshot already taken, leaving out the
    machines in `refused` (cassini-9rx5.43: their box refused this run a
    reservation since the snapshot read them)."""
    if wid:
        for view in snapshot.machines:
            if any(run.id == wid and run.full_run for run in view.live_runs):
                return Placement(
                    snapshot, view, "this worktree's full run is already in flight there", in_flight=True, claim=claim
                )
    open_ = [view for view in snapshot.machines if view.machine.name not in refused]
    chosen = domain.place(open_, mem_gb, [pool.name for pool in snapshot.pools], claim, prefer)
    if chosen is None:
        return Placement(snapshot, None, fleet_line(snapshot, mem_gb, claim, refused), claim=claim, refused=refused)
    if prefer is not None and chosen.machine.ssh_alias == prefer:
        reason = f"this worktree's last full run went to {chosen.machine.name}, and it has room ({_slots(chosen)})"
    elif chosen.machine.kind is domain.Kind.PERMANENT:
        reason = f"the permanent machine with the most room ({_slots(chosen)})"
    else:
        reason = (
            f"no permanent machine has room; pool {chosen.machine.pool} is the first pool in order with a ready "
            f"server, and this is its server with the fewest free slots ({_slots(chosen)})"
        )
    return Placement(snapshot, chosen, reason, claim=claim, refused=refused)


def undersized(snapshot: FleetStatus, names: Iterable[str], mem_gb: float | None) -> tuple[str, ...]:
    """The servers called `names` (the ones a wait created) that arrived
    too small for one run of `mem_gb`, each described in a few words, in
    the snapshot's order (policy.too_small: by the server's size, never by
    what other runs leave free; an unread server is never judged)."""
    wanted = set(names)
    return policy.undersized(
        [
            domain.created_facts(view.machine.name, None, view.machine.server, view, at)
            for at, view in enumerate(snapshot.machines)
            if view.machine.name in wanted
        ],
        mem_gb,
    )


def growable(placement: Placement) -> tuple[str, ...]:
    """The pools a waiting run's growth would create a server in on
    `placement`'s snapshot, in order; none when it would create none
    (policy.growable, cassini-2i57.4). It asks what
    reconcile.grow_for_run() asks: one server, under the placement's claim,
    and not in a pool the wait passed over. Placement has already found
    that no free run slot fits the run, so a free slot the run does not fit
    in is not capacity, and a server provisioning under the run's own claim
    is one its wait would wait for."""
    return policy.growable(scale_up_plan(placement.status, 1, placement.claim, placement.passed_over))


# --- A server its provider took back (cassini-9rx5.22) -----------------------


def _recorded_server_reclaim(
    lines: tuple[dict, ...], *, alias: str, server: str, pool: str, wid: str, run_id: str
) -> str | None:
    record = launchstamp.complete(wid, run_id)
    if record is None or record.host != alias or record.run_id != run_id:
        return None
    return transitions.reclaimed_after_launch(
        lines, server=server, pool=pool, wid=wid, run_id=run_id, launched_at=record.launched_at
    )


def reclaimed(
    alias: str, *, wid: str | None = None, run_id: str | None = None, providers: ProviderFor | None = None
) -> str | None:
    """Why the temporary server `alias` names will never report its run: its
    provider reclaimed it. None when it was not, or that cannot be told.

    Reads the provider listing or positive journal evidence on this machine
    or the configured controller; never the lost machine. A legacy server
    witness must enclose the immutable recorded launch in its own lifetime
    and says explicitly that the run's completion was not observed.
    Missing configuration or unavailable provider credentials return None.
    An explicitly configured controller that cannot answer raises
    ControllerError for the CLI to render alongside an unknown result.
    """
    name = domain.server_of_alias(alias)
    if name is None:
        return None
    try:
        ctx = context_mod.resolve(providers=providers)
    except (FleetNotConfigured, FleetConfigError):
        return None
    for pool in ctx.config.pools:
        if policy.server_number(pool.name, name) is None:
            continue
        if wid is not None and run_id is not None:
            try:
                local_lines = ctx.journal.lines()
                sid = transitions.reclaimed_run(local_lines, server=name, pool=pool.name, wid=wid, run_id=run_id)
            except OSError:
                local_lines = ()
                sid = None
            if sid is not None:
                return (
                    f"{name} in {pool.named}, server {sid}, was reclaimed by its provider "
                    f"with run {run_id} on it, as this machine's fleet journal witnessed"
                )
            sid = _recorded_server_reclaim(
                local_lines, alias=alias, server=name, pool=pool.name, wid=wid, run_id=run_id
            )
            if sid is not None:
                return (
                    f"{name} in {pool.named}, server {sid}, was reclaimed after run {run_id} launched there, "
                    "as this machine's journal witnessed; the run's completion before reclaim was not recorded"
                )
        try:
            servers, error = inventory.pool_machines(pool, ctx.providers)
        except FleetConfigError:  # an ssm: token, read for this listing (cassini-2i57.31)
            servers, error = (), "the provider listing could not be read"
        for machine in servers:
            server = machine.server
            if machine.name == name and server is not None and server.reclaimed:
                return (
                    f"{name} in {pool.named}, server {server.id}, was reclaimed by its provider "
                    "(a spot interruption): the machine was taken back with the run on it"
                )
            if machine.name == name and error is None:
                # The provider still names a live machine. Its ordinary poll
                # will answer; never add controller SSH to every live status.
                return None
        if wid is not None and run_id is not None:
            endpoint = controller.configured_host(ctx.config.controller_host)
            if endpoint is not None:
                lines = journal_mod.controller_lines(endpoint, server=name, pool=pool.name, wid=wid, run_id=run_id)
                sid = transitions.reclaimed_run(lines, server=name, pool=pool.name, wid=wid, run_id=run_id)
                if sid is not None:
                    return (
                        f"{name} in {pool.named}, server {sid}, was reclaimed by its provider with run {run_id} "
                        f"on it, as controller {endpoint}'s fleet journal witnessed"
                    )
                sid = _recorded_server_reclaim(lines, alias=alias, server=name, pool=pool.name, wid=wid, run_id=run_id)
                if sid is not None:
                    return (
                        f"{name} in {pool.named}, server {sid}, was reclaimed after run {run_id} launched there, "
                        f"as controller {endpoint}'s journal witnessed; its completion before reclaim was not recorded"
                    )
    return None


# --- A host its caller pinned (cassini-2i57.59) ------------------------------
#
# A full run started with REMOTE_TEST_HOST set is not placed, and used to carry
# no limit, so its box's `.cap` alone admitted it: a pinned run started beside
# a placed one on worker-a-vm, whose limit is one (2026-11-25). The owner's
# decision: such a run takes its slot against its machine's own limit, as a
# placed run does, and is refused, never queued, once that limit is reached.
# The limit is the configuration's; the box decides under its admission lock.


@dataclass(frozen=True)
class Pinned:
    """The machine of the fleet configuration that a caller's REMOTE_TEST_HOST
    names, and how many full runs it takes at once."""

    # The machine's name, or the temporary server's, as fleet messages say it.
    name: str
    # The ssh alias the caller pinned.
    alias: str
    # Its max_runs, or its pool's runs_per_server.
    limit: int
    # Where that limit is set, in words.
    source: str


def pinned(alias: str) -> Pinned | None:
    """The configured machine `alias` names: a [[machine]] whose ssh_alias it
    is, or a temporary server's `fleet-<pool>-<n>` alias, `<pool>` a
    configured pool (the mapping reclaimed() reads). None when no fleet is
    configured or it names no such machine: that host's box cap alone limits
    a run there.

    Reads the configuration only, never a provider or a machine. Raises
    FleetConfigError when the configuration is there and cannot be used."""
    cfg = config_mod.load()
    if cfg is None:
        return None
    where = str(cfg.path)
    for machine in cfg.machines:
        if machine.ssh_alias == alias:
            return Pinned(machine.name, alias, machine.max_runs, f"its max_runs in {where}")
    name = domain.server_of_alias(alias)
    if name is None:
        return None
    for pool in cfg.pools:
        if policy.server_number(pool.name, name) is not None:
            return Pinned(name, alias, pool.runs_per_server, f"{pool.named}'s runs_per_server in {where}")
    return None


# --- Which machine a worktree's run went to (cassini-9rx5.12) ----------------
#
# `cassini run` pins the placed machine for its own process only. The launch
# record (cassini/launchstamp.py) is what survives into the next command: the
# real `lifecycle.launch()` stamps `runtime.host()`, which placement has just
# set to the chosen machine's ssh alias.


def launch_host(wid: str) -> str | None:
    """The ssh alias `wid`'s newest full run launched to, as this machine recorded it, or None.

    What placement's refusal asks about: the run of this worktree that may
    still be live where the fleet cannot see it. None means this machine has
    no record of a full run: the worktree never ran one from here, or the id
    belongs to someone else's machine.

    Full runs only (cassini-9rx5.14). Only a full run is placed, and a slice
    launched afterwards, on whatever host its own process resolved, must not
    move the answer. Newest by launch, out of a record kept per run id
    (cassini-9rx5.35), so an older run of the worktree keeps its own machine
    for the per-run commands that name it.
    """
    newest = next(iter(launchstamp.full_runs(wid)), None)
    return newest.host if newest is not None else None


def launch_host_unreadable(snapshot: FleetStatus, wid: str) -> str | None:
    """Why `wid`'s recorded machine cannot vouch that no run of it is live, or None.

    An unreadable machine reports no live runs, so place()'s in-flight check
    cannot see a run there. The answer is None when the record names no
    machine, a machine the snapshot read completely, a temporary server its
    pool's listing no longer has (a deleted server holds no run), one its
    provider reclaimed (cassini-9rx5.22: taken back, run and all), or a host
    outside the fleet, which placement cannot speak for either way. A
    temporary server whose own pool could not be listed is unreadable; any
    other pool's listing says nothing about it (cassini-9rx5.18).
    """
    alias = launch_host(wid)
    if alias is None:
        return None
    for view in snapshot.machines:
        if view.machine.ssh_alias != alias:
            continue
        if view.observation.complete:
            return None
        if view.machine.server is not None and view.machine.server.reclaimed:
            # cassini-9rx5.22: its provider took it back, run and all, so it
            # holds no live run, like a server that no longer exists.
            return None
        detail = f": {view.observation.error}" if view.observation.error else ""
        return f"{view.machine.name} {view.state.value}{detail}"
    name = domain.server_of_alias(alias)
    if name is None:
        return None
    for pool, error in snapshot.pool_errors.items():
        if policy.server_number(pool, name) is not None:
            return f"{alias} not listed: {error}"
    return None
