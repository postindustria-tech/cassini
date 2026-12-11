"""The fleet's types and vocabulary, as pure functions. No I/O.

Every decision the fleet makes is a function of a snapshot: the configured
machines and one observation of each. The domain derives each machine's state
from that snapshot and stores nothing, so a fresh snapshot is always the whole
truth (docs/architecture/fleet.md, "Sources of truth").

Each word of the fleet's vocabulary has its one definition here
(cassini-2i57.4): the label keys and the values of `cassini.fleet`
(FleetValue), the selectors built from them (Selector, labelled), a
temporary server's ssh alias, and the user every server is reached as
(FLEET_USER). The rules over them are fleet/policy.py's, which reads no
fleet type: the domain builds policy's facts from these types and delegates
(claim_on, assess, taken_by_another, server_facts, pool_facts,
created_facts, image_facts, stale_builder). A server's phase and capacity
are fleet/phases.py's (cassini-2i57.23): assess derives both through it,
from the status the provider's adapter mapped and the probe's reading. No
provider status word is spelled here: each adapter maps its own
(tests/test_guards_fleet_provider_status_words.py). Imports: the standard
library, fleet/policy.py and fleet/phases.py only
(tests/test_import_boundaries.py).
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from types import MappingProxyType
from typing import Protocol

from cassini.fleet import phases, policy
from cassini.fleet.phases import Capacity, Phase, Reported


class Kind(str, Enum):
    """Who owns a machine's lifetime."""

    # Declared in configuration. The fleet never creates or deletes one.
    PERMANENT = "permanent"
    # A cloud server the fleet created and may delete.
    EPHEMERAL = "ephemeral"


class State(str, Enum):
    """The one summary `cassini fleet status` shows for a machine, and the
    `state` key of its JSON: the machine's capacity when it has one, else
    what its phase says (shown_state). Derived from the two fields
    (cassini-2i57.23) and read by no decision: placement reads the capacity,
    scale-up the provisioning window, and the policy its own facts."""

    # A temporary server inside its provisioning grace: booting, or listed
    # active and not readable yet, never read completely. Counts as capacity
    # on its way, never as capacity to place on.
    PROVISIONING = "provisioning"
    READY = "ready"  # reachable, at least one free run slot, something live or a run slot taken
    IDLE = "idle"  # reachable, nothing live of any kind, and no run slot reserved or held
    FULL = "full"  # reachable, every run slot taken
    UNREACHABLE = "unreachable"  # no complete reading, and nothing the provider says explains why
    # The provider's own account of why there is no capacity: the phase of
    # that name (phases.Phase).
    OFF = Phase.OFF.value
    RECLAIMED = Phase.RECLAIMED.value
    FAILED = Phase.FAILED.value
    DELETING = Phase.DELETING.value


# The run phases that hold a machine (cassini.model.Phase values). `failed`
# and `idle` are a finished run's residue: containers can linger until the
# reaper sweeps them, and counting them would keep a slot taken by a run that
# no longer uses any CPU.
LIVE_PHASES = frozenset({"building", "provisioning", "testing"})

# The label kind of a full run (cassini.labels.Kind.RUN). A slice is "test".
FULL_RUN_KIND = "run"


# Labels the fleet writes on every server it creates. The provider's own
# label store is the inventory (docs/architecture/fleet.md, "Sources of truth"): a
# server without FLEET_LABEL=EPHEMERAL_VALUE is never touched by the fleet.
FLEET_LABEL = "cassini.fleet"
CREATOR_LABEL = "cassini.creator"


class FleetValue(str, Enum):
    """What a resource labelled FLEET_LABEL is, and so who may touch it."""

    # A temporary server runs are placed on; reconcile reads and deletes it.
    EPHEMERAL = "ephemeral"
    # A bake's builder (cassini-9rx5.6): never placed on, probed, or reaped;
    # the bake and reconcile's sweep delete it once stale.
    BUILDER = "builder"
    # A baked image a pool's servers boot from.
    IMAGE = "image"
    # The disk snapshot reconcile takes of a server it cannot copy
    # (cassini-9rx5.16): neither an image nor a server, so a bake never
    # prunes one, a server never boots from one, and no listing returns one.
    SNAPSHOT = "snapshot"


EPHEMERAL_VALUE = FleetValue.EPHEMERAL.value
POOL_LABEL = "cassini.pool"
# The idle clock: Unix seconds of the last observation that saw a live run
# on the server, or of its creation. Only fleet/reconcile.py writes it.
BUSY_AT_LABEL = "cassini.busy-at"
# The unreachable clock: Unix seconds of the last complete reading of the
# server. Absent until the first one, so its absence means "never seen", and
# an unreadable server is then timed from its creation instead. Only
# fleet/reconcile.py writes it.
SEEN_AT_LABEL = "cassini.seen-at"
# The claim (cassini-9rx5.34): which waiting `cassini run` a server was
# created for, written once, in the create request, and never rewritten. It
# records identity, not a deadline: how long it holds is derived when it is
# read (claim_on), from the server's creation. Absent on a server `cassini
# fleet up` created, which any run may take.
CLAIM_LABEL = "cassini.claimed-by"
# How long a claim outlasts its server's provisioning window (policy's).
CLAIM_GRACE_S = policy.CLAIM_GRACE_S
# Unix seconds of the bake, on its builder and on the image it made.
CREATED_AT_LABEL = "cassini.created-at"
# Unix seconds after which no live bake can still own a builder: its
# creation plus both of its bake's waits (policy.builder_budget,
# cassini-9rx5.39). Only the bake writes it; the next bake and reconcile's
# sweep read it (stale_builder). One they cannot read gives way to the
# longest budget any bake can have (policy.LONGEST_BAKE, cassini-2i57.27).
DEADLINE_LABEL = "cassini.deadline"
# On a disk snapshot (FleetValue.SNAPSHOT): the server it is a disk of, by
# name and by the provider's id.
SERVER_LABEL = "cassini.server"
SERVER_ID_LABEL = "cassini.server-id"


@dataclass(frozen=True)
class Selector:
    """The label selector for the fleet's resources of one kind, in one
    pool or in every pool: the one spelling every listing uses, so the
    snapshot's listing and the second reading before a delete judge the same
    servers (cassini-2i57.4). Hetzner's selector syntax, which every adapter
    takes (ports.CloudMutator)."""

    kind: FleetValue
    pool: str | None = None

    @classmethod
    def of(cls, kind: FleetValue, pool: str | None = None) -> str:
        """The selector, as a provider's listing takes it."""
        return str(cls(kind, pool))

    def __str__(self) -> str:
        terms = [(FLEET_LABEL, self.kind.value)]
        if self.pool is not None:
            terms.append((POOL_LABEL, self.pool))
        return ",".join(f"{key}={value}" for key, value in terms)


def labelled(labels: Mapping[str, str], kind: FleetValue, pool: str | None = None) -> bool:
    """Whether a resource carrying `labels` is the fleet's `kind`, and with
    `pool` that pool's: what Selector.of(kind, pool) lists, tested on one
    resource."""
    return labels.get(FLEET_LABEL) == kind.value and (pool is None or labels.get(POOL_LABEL) == pool)


EPHEMERAL_SELECTOR = Selector.of(FleetValue.EPHEMERAL)
# The user every fleet server is reached as: the one the shipped cloud-init
# (cassini/fleet/cloud-init.yaml) creates, and whose home it writes the
# fleet's authorized keys to. A fact of the image, not a setting:
# config.py refuses any other `ssh_user` (cassini-2i57.4, CON-17).
FLEET_USER = "sacirunner"
# What a temporary server's ssh alias is, given its name. sshconfig.py writes
# the matching Host entries from the provider listing.
EPHEMERAL_ALIAS_PREFIX = "fleet-"


def alias_for(name: str) -> str:
    """The ssh alias of the temporary server called `name`."""
    return EPHEMERAL_ALIAS_PREFIX + name


def server_of_alias(alias: str) -> str | None:
    """The temporary server name `alias` points at, or None for an alias
    that is not a fleet server's (a permanent machine's, or any other host)."""
    if not alias.startswith(EPHEMERAL_ALIAS_PREFIX):
        return None
    return alias.removeprefix(EPHEMERAL_ALIAS_PREFIX)


def _frozen(mapping: Mapping[str, str]) -> Mapping[str, str]:
    """A read-only copy of `mapping`, so a frozen record shares nothing a
    caller can change: one machine's env is not every machine's of its pool
    (cassini-2i57.4, PP-07). Mapping fields stay out of the hash, so a record
    can go in a set."""
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True)
class CloudServer:
    """A provider's server, in provider-neutral terms.

    Its adapter maps the provider's status to `reported` and the two
    witnesses beside it (cassini-2i57.23, docs/architecture/fleet-state.md,
    "Provider mapping"), and everything the fleet decides reads those.
    `status` keeps the provider's own words, unmapped, for a person and the
    journal to read: no module outside an adapter compares it to one
    (tests/test_guards_fleet_provider_status_words.py)."""

    id: str
    name: str
    server_type: str
    location: str
    # The provider's own status words, as it answered: shown, never decided on.
    status: str
    created_at: datetime
    labels: Mapping[str, str] = field(default_factory=dict, hash=False)
    ipv4: str | None = None
    hourly_price_eur: float | None = None
    # The adapter's row for `status` (phases.Reported).
    reported: Reported = Reported.UNKNOWN
    # The provider names a reclaim: it took the server back, run and all (an
    # EC2 spot interruption's StateReason). The run on it did not fail; it
    # was stopped with the machine.
    reclaimed: bool = False
    # Off because the machine powered itself off: what a bake waits for
    # before it images its builder (EC2's Client.InstanceInitiatedShutdown;
    # every Hetzner `off`, which nothing else the fleet does causes).
    self_off: bool = False
    # An auxiliary provider read failed for this resource. Keep its known
    # identity visible without inventing a failed-create or power-off witness.
    provider_read_error: str | None = None
    # Opaque immutable provider billing dimensions, captured with this
    # instance rather than reconstructed later from mutable pool settings.
    billing_dimensions: Mapping[str, str] = field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "labels", _frozen(self.labels))
        object.__setattr__(self, "billing_dimensions", _frozen(self.billing_dimensions))

    @property
    def gone(self) -> bool:
        """The provider witnesses it gone (phases.Reported.GONE): listed
        terminated, as EC2 keeps an instance for a while."""
        return self.reported is Reported.GONE


@dataclass(frozen=True)
class ServerRequest:
    """What the service asks a provider to create.

    `server_types` and `locations` are in order of preference. Stock runs
    out per type and location, so the provider tries each pair in turn and
    raises OutOfCapacity only when every pair is refused.
    """

    name: str
    server_types: tuple[str, ...]
    locations: tuple[str, ...]
    image: str
    labels: Mapping[str, str] = field(hash=False)
    ssh_keys: tuple[str, ...] = ()
    firewalls: tuple[str, ...] = ()
    # Cloud-init for the server's first boot. It carries the Tailscale auth
    # key, so it stays out of repr: a traceback or a log line that prints the
    # request must not print the key (cassini-9rx5.11).
    user_data: str | None = field(default=None, repr=False)
    # A public IPv6 address as well as the IPv4 one. Off: each server then
    # takes one of the account's primary IPs, and IPv6 alone would not do
    # because ghcr.io and github.com, which the salesagent build pulls from,
    # have no AAAA records (cassini-9rx5.11).
    ipv6: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "labels", _frozen(self.labels))


class Provider(str, Enum):
    """Which cloud a pool's servers live in, and so which adapter serves it."""

    HETZNER = "hetzner"
    AWS = "aws"


# The providers that bill every started hour of a server, counted from its
# creation, in full (cassini-2i57.62): the idle rule keeps such a server to
# the end of its paid hour (policy.idle_goes_at). Hetzner Cloud bills every
# started hour, rounded up and capped at the monthly price (docs.hetzner.com,
# Cloud billing FAQ, per the owner, 2026-11-25). EC2 bills a Linux instance,
# Ubuntu's included, spot and on-demand, by the second with a 60-second
# minimum (the AWS per-second billing announcement, 2017; the EC2 pricing
# page), so it is not here. A provider not listed is billed by the second,
# which deletes an idle server at its timeout: a wrong entry here would keep
# idle servers billing, a missing one only gives up minutes already paid.
BILLED_BY_THE_HOUR = frozenset({Provider.HETZNER})


class Market(str, Enum):
    """How an AWS pool buys its servers: spot is the cheap one AWS can take
    back, on-demand the last resort."""

    SPOT = "spot"
    ON_DEMAND = "on-demand"


@dataclass(frozen=True)
class AwsOptions:
    """What an AWS pool's adapter is built with (fleet/aws.py `connect`).

    Credentials are a profile name, never keys. Every None knob is left to
    the adapter's own default, so there is one default and it lives there.
    """

    profile: str
    market: Market
    region: str | None = None
    root_volume_gb: int | None = None
    root_throughput_mibps: int | None = None
    root_iops: int | None = None


@dataclass(frozen=True)
class Pool:
    """The policy for one pool of temporary servers, from one `[[pool]]` entry.

    Pools are tried in the order the configuration lists them, for
    placement and for scale-up alike.
    """

    name: str
    max_servers: int
    runs_per_server: int
    # Instance types (AWS) or server types (Hetzner), in order of preference.
    server_types: tuple[str, ...]
    # Availability zones (AWS) or locations (Hetzner), in order of preference.
    locations: tuple[str, ...]
    # The snapshot (or image name) temporary servers boot from.
    image: str
    provider: Provider = Provider.HETZNER
    # The file holding a Hetzner pool's API token. A path, never the token:
    # only building the pool's adapter reads it. None: HCLOUD_TOKEN.
    token_file: str | None = None
    # An AWS pool's adapter settings; None for a Hetzner pool.
    aws: AwsOptions | None = None
    ssh_keys: tuple[str, ...] = ()
    firewalls: tuple[str, ...] = ()
    # The idle rule's timeout for a server whose last run carried none from
    # its project's profile (cassini-2i57.62): 30 minutes, the owner's
    # default of 2026-11-25.
    idle_timeout_s: int = 30 * 60
    unreachable_timeout_s: int = 3600
    provision_timeout_s: int = 15 * 60
    # Where a temporary server's run directories are copied before the fleet
    # deletes it, on the machine running the command. None: nowhere, so no
    # deletion that needs a copy can go ahead.
    archive_root: str | None = None
    # How long reconcile keeps the disk snapshot of a server whose copy
    # could not be made before deleting the snapshot too (cassini-9rx5.16).
    snapshot_retention_s: int = 14 * 24 * 3600
    # How cassini logs in to a temporary server: the user the shipped
    # cloud-init (cassini/fleet/cloud-init.yaml) creates, which config.py
    # refuses any other for, and by default the key it authorizes.
    ssh_user: str = FLEET_USER
    identity_file: str = "~/.ssh/cassini-fleet"
    # The tailnet's MagicDNS domain ("tail1234.ts.net"). The generated ssh
    # alias points at `<server name>.<tailnet_domain>`, or at the bare name,
    # resolved through MagicDNS's search domain, when this is None.
    tailnet_domain: str | None = None
    # The file holding the Tailscale auth key the server's cloud-init joins
    # the tailnet with. A path, never the key: only creating a server reads
    # it (cassini-9rx5.11).
    tailscale_authkey_file: str | None = None
    # The images `cassini fleet bake` pulls into the snapshot, so a new
    # server's first build starts from a warm cache (cassini-9rx5.6). The
    # default is the salesagent stack's public base images.
    prepull_images: tuple[str, ...] = (
        "python:3.12-slim",
        "postgres:17-alpine",
        "nginx:stable",
        "node:20-bookworm-slim",
        "ghcr.io/astral-sh/uv",
        "docker/dockerfile:1.4",
    )

    # cassini-9rx5.13: the environment a full run on one of this pool's
    # servers starts with, in place of the box defaults (runenv.choose); a
    # variable the caller exports still wins. Empty:
    # the box defaults.
    env: Mapping[str, str] = field(default_factory=dict, hash=False)

    # cassini-9rx5.22: how many idle servers reconcile keeps past their own
    # idle timeout while the pool has been busy within it, so the next run
    # lands on a warm machine (policy.keep_warm). 0: none.
    min_idle_servers: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "env", _frozen(self.env))

    @property
    def timeouts(self) -> policy.Timeouts:
        """The clocks policy.decide() times this pool's servers by."""
        return policy.Timeouts(
            idle_s=self.idle_timeout_s,
            unreachable_s=self.unreachable_timeout_s,
            provision_s=self.provision_timeout_s,
            hourly=self.provider in BILLED_BY_THE_HOUR,
        )

    @property
    def named(self) -> str:
        """The pool as every fleet message names it, provider and market
        included: `pool spot (aws spot)` (cassini-2i57.13: pools were
        named three ways, the legacy `[pool]` among them, the review's
        CON-13). fleet/render.py's pool_phrase puts it after a server."""
        market = f" {self.aws.market.value}" if self.aws is not None else ""
        return f"pool {self.name} ({self.provider.value}{market})"


@dataclass(frozen=True)
class Machine:
    """One machine a full run can be placed on."""

    name: str
    kind: Kind
    # What REMOTE_TEST_HOST is set to when cassini talks to this machine.
    ssh_alias: str
    # How many full runs it holds at once. A count rather than a memory
    # figure because full runs are CPU-bound: three stacks on worker-a-vm's
    # 40 vCPU already drive the load average past 80.
    max_runs: int
    # The provider's record, for a temporary server; None for a permanent one.
    server: CloudServer | None = None
    # How long after creation an unreadable temporary server still counts as
    # provisioning rather than unreachable.
    provision_timeout_s: int = 0
    # The name of the pool a temporary server belongs to; None for a
    # permanent machine. Its timeouts, archive, and provider are that pool's.
    pool: str | None = None
    # cassini-9rx5.13: the environment a full run placed here starts with, from
    # the machine's own `env` table, or its pool's for a temporary server.
    env: Mapping[str, str] = field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "env", _frozen(self.env))

    def in_pool(self, name: str) -> bool:
        """Whether this is a temporary server of the pool called `name`."""
        return self.kind is Kind.EPHEMERAL and self.pool == name


def ephemeral_machine(server: CloudServer, pool: Pool) -> Machine:
    """The Machine a temporary server becomes, sized by its pool."""
    return Machine(
        name=server.name,
        kind=Kind.EPHEMERAL,
        ssh_alias=alias_for(server.name),
        max_runs=pool.runs_per_server,
        server=server,
        provision_timeout_s=pool.provision_timeout_s,
        pool=pool.name,
        env=pool.env,
    )


@dataclass(frozen=True)
class ObservedRun:
    """One run the probe saw on a machine, live or finished. `id` is the
    run's worktree id, as `cassini top --once` prints it; `run_id` the run's
    own id beside it, the one a slot reservation names (cassini-2i57.25)."""

    id: str
    kind: str | None
    phase: str
    age_s: int | None = None
    run_id: str | None = None
    # When its supervisor exited, by the machine's daemon; None while it
    # runs, or when the reading gave no time (cassini-2i57.62).
    finished_at: datetime | None = None
    # The idle timeout its project's profile set, in seconds; None when it
    # set none (labels.IDLE_TIMEOUT, cassini-2i57.62).
    idle_timeout_s: int | None = None
    started_at: datetime | None = None
    project: str | None = None
    initiator: str | None = None
    canonical_identity: str | None = None

    @property
    def live(self) -> bool:
        return self.phase in LIVE_PHASES

    @property
    def full_run(self) -> bool:
        return self.kind == FULL_RUN_KIND


class SlotPhase(str, Enum):
    """A run slot on a machine's box that is not free
    (docs/architecture/fleet-state.md, "Run slot"). A free one is in no
    reading."""

    # A reservation `cassini run` took before its sync, for a full run that
    # has not started: live until slots.RESERVATION_TTL_S by the box's clock.
    RESERVED = "reserved"
    # A supervisor's flock on the slot file.
    HELD = "held"
    # Its file is missing: counted neither free nor taken, and reported. A
    # slot file the reader cannot open makes the whole reading incomplete
    # instead, since another identity's supervisor may hold it.
    UNUSABLE = "unusable"


@dataclass(frozen=True)
class ObservedSlot:
    """One run slot the box reported not free (cassini-2i57.25), and the run
    that takes it. A reserved slot names its run, and is a full run's: only
    `cassini run`, placing a full run, reserves one. A held slot names the
    run and kind its supervisor recorded, or None for both: a supervisor
    that records nothing, as one does whose slots.py predates feature/fleet's
    merge to main (built from a source cache that could not refresh,
    cassini-2i57.68). An unusable slot names no run,
    and `why` says what is wrong with it."""

    slot: int
    phase: SlotPhase
    run_id: str | None
    kind: str | None
    why: str | None = None

    @property
    def taken(self) -> bool:
        """Reserved or held: an unusable slot is not taken."""
        return self.phase is not SlotPhase.UNUSABLE

    @property
    def full_run(self) -> bool:
        return self.kind == FULL_RUN_KIND


class FailedAt(str, Enum):
    """Where a reading that is not complete failed (cassini-2i57.9)."""

    # Here, in the controller: the probe could not run at all (a fork
    # refused with EAGAIN, a missing ssh binary, a broken venv), or what it
    # printed is not a reading. Says nothing about the machine.
    CONTROLLER = "controller"
    # On the way: ssh could not reach the machine.
    TRANSPORT = "transport"
    # On the machine: it answered, but incomplete (its daemon unreachable,
    # the poll partial), or its box did not answer as the slot script does.
    MACHINE = "machine"


@dataclass(frozen=True)
class Observation:
    """One reading of one machine.

    `complete` is False whenever the probe could not vouch for the whole run
    list: the machine or its daemon was unreachable, or the poll came back
    partial. An incomplete reading never yields free capacity and never shows
    a machine as idle, because both conclusions need the full list.

    `slots` is every run slot its box reported not free (cassini-2i57.25). A
    complete reading includes them: a listing that failed makes the reading
    incomplete, never one with nothing taken.

    `failed_at` says where an incomplete reading failed (cassini-2i57.9):
    a reading that failed in the controller is no evidence about the
    machine, so no rule deletes on it. None for a complete reading, and for
    one whose probe did not say.
    """

    complete: bool
    runs: tuple[ObservedRun, ...] = ()
    cores: int = 0
    load1: float = 0.0
    mem_total_gb: float = 0.0
    mem_available_gb: float | None = None
    error: str | None = None
    slots: tuple[ObservedSlot, ...] = ()
    failed_at: FailedAt | None = None

    @property
    def taken_slots(self) -> tuple[ObservedSlot, ...]:
        """The slots reserved or held, which keep the machine from idle."""
        return tuple(s for s in self.slots if s.taken)


class _Unusable(ValueError):
    """A reading parse_top_once cannot use; its message says which part."""


def _number(host: Mapping[str, object], key: str, kind: type[int] | type[float]) -> int | float:
    """`host[key]` as `kind`; 0 when absent or null, as the single-host poll
    writes a figure it did not get."""
    value = host.get(key)
    if value is None or value == "":
        return kind(0)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise _Unusable(f"host.{key} is not a number: {value!r}")
    try:
        return kind(float(value)) if kind is int else float(value)
    except (TypeError, ValueError, OverflowError):
        raise _Unusable(f"host.{key} is not a number: {value!r}") from None


def _moment(value: object) -> datetime | None:
    """A run's `finished_at` (RFC 3339, cassini-2i57.62), or None for one
    that is absent or not a time: that run's end is then unknown, and it
    sets no machine's idle timeout. One with no zone is the daemon's UTC."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _whole_minutes_s(value: object) -> int | None:
    """A run's `idle_timeout_minutes` in seconds (cassini-2i57.62), or None
    for one that is absent, not a whole number, or not from 1 minute to
    policy.CARRIED_IDLE_TIMEOUT_MAX_S, which says nothing, as an absent one
    does: the pool's own timeout then applies. So a reading that carries a
    huge one times no server past what a datetime holds."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= policy.CARRIED_IDLE_TIMEOUT_MAX_S // 60
    ):
        return None
    return value * 60


def last_idle_timeout(runs: Iterable[ObservedRun]) -> int | None:
    """The idle timeout, in seconds, that the run which ended last among
    `runs` carried (cassini-2i57.62): the owner's rule that a machine's idle
    clock uses the timeout of the run that ended last on it. None when that
    run carried none, or no run in the reading has a known end: the pool's
    own timeout then applies. A run whose end is unknown never decides."""
    ended = [r for r in runs if r.finished_at is not None]
    if not ended:
        return None
    return max(ended, key=lambda r: r.finished_at or datetime.min.replace(tzinfo=timezone.utc)).idle_timeout_s


def parse_top_once(payload: str) -> Observation:
    """An Observation from `cassini top --once` JSON (cassini.top.as_json),
    the reading every MachineProbe returns: the real probe's child prints it,
    and the fake world holds it.

    Complete only when the single-host poll itself says so: the box answered
    (`error` is null), the daemon was reachable, and the container poll was
    complete. Any other reading is incomplete, and the domain then offers no
    capacity on that machine and never calls it idle. Never raises
    (ports.MachineProbe's promise, cassini-2i57.5): a payload that is not
    JSON, not an object, or holds a figure that is not a number is an
    incomplete reading that says which. So is one holding a number of more
    digits than Python's int() takes, which the JSON parser raises as a
    plain ValueError, not a JSONDecodeError (cassini-2i57.62).

    It also says where it failed (cassini-2i57.9): a box the poll could not
    reach (`error`) on the way; a daemon it could not reach or a partial
    poll on the machine; a payload that is no reading in the controller,
    which printed it.
    """
    try:
        data = json.loads(payload)
    except ValueError as exc:  # JSONDecodeError is one, and so is an oversized number
        return Observation(complete=False, error=f"unparseable reading: {exc}", failed_at=FailedAt.CONTROLLER)
    try:
        return _observation(data)
    except _Unusable as exc:
        return Observation(complete=False, error=f"unusable reading: {exc}", failed_at=FailedAt.CONTROLLER)


def _observation(data: object) -> Observation:
    if not isinstance(data, dict):
        raise _Unusable(f"not a JSON object but {type(data).__name__}")
    host = data.get("host") or {}
    if not isinstance(host, dict):
        raise _Unusable(f"host is not an object but {type(host).__name__}")
    raw_runs = data.get("runs") or []
    if not isinstance(raw_runs, list) or not all(isinstance(r, dict) for r in raw_runs):
        raise _Unusable("runs is not a list of objects")
    total = float(_number(host, "mem_total_gb", float))
    used = float(_number(host, "mem_used_gb", float))
    runs = tuple(
        ObservedRun(
            id=str(r.get("id")),
            kind=r.get("kind"),
            phase=str(r.get("phase")),
            age_s=r.get("age_s"),
            run_id=r["run_id"] if isinstance(r.get("run_id"), str) and r["run_id"] else None,
            finished_at=_moment(r.get("finished_at")),
            idle_timeout_s=_whole_minutes_s(r.get("idle_timeout_minutes")),
            started_at=_moment(r.get("billing_started_at")),
            project=r.get("project") if isinstance(r.get("project"), str) else None,
            initiator=r.get("initiator") if isinstance(r.get("initiator"), str) else None,
            canonical_identity=r.get("billing_identity") if isinstance(r.get("billing_identity"), str) else None,
        )
        for r in raw_runs
    )
    problems = []
    if data.get("error"):
        problems.append(str(data["error"]))
    if data.get("reachable") != "yes":
        problems.append(f"daemon reachable: {data.get('reachable')}")
    if data.get("poll_complete") != "yes":
        problems.append(f"poll complete: {data.get('poll_complete')}")
    return Observation(
        complete=not problems,
        runs=runs,
        cores=int(_number(host, "cores", int)),
        load1=float(_number(host, "load1", float)),
        mem_total_gb=total,
        mem_available_gb=round(total - used, 1) if total > 0 else None,
        error="; ".join(problems) or None,
        failed_at=None if not problems else FailedAt.TRANSPORT if data.get("error") else FailedAt.MACHINE,
    )


@dataclass(frozen=True)
class MachineView:
    """A machine, its observation, and what the domain concludes from both:
    its phase and its capacity, two fields (phases.py, cassini-2i57.23)."""

    machine: Machine
    observation: Observation
    # The observed phase (phases.observed); None for a permanent machine,
    # which has capacity and no phase.
    phase: Phase | None
    capacity: Capacity
    live_runs: tuple[ObservedRun, ...]
    full_runs: int
    free_slots: int
    # The claim that holds on the server at the reading's time (claim_on),
    # or None: a run whose wait made no such claim does not place on it.
    claimed_by: str | None = None
    # A temporary server that may still be capacity on its way: coming
    # (phases.coming) and inside its provisioning window, never read
    # completely (policy.provisioning). Scale-up counts it toward a request;
    # nothing is placed on it.
    provisioning: bool = False

    @property
    def state(self) -> State:
        """What `fleet status` shows (shown_state)."""
        return shown_state(self.phase, self.capacity, self.provisioning)


def shown_state(phase: Phase | None, capacity: Capacity, provisioning: bool) -> State:
    """The summary State of a machine: its capacity when it has one; else
    provisioning while it is on its way; else the phase that explains why it
    has none (off, reclaimed, failed, deleting); else unreachable."""
    if capacity is not Capacity.UNKNOWN:
        return State(capacity.value)
    if provisioning:
        return State.PROVISIONING
    if phase in (Phase.OFF, Phase.RECLAIMED, Phase.FAILED, Phase.DELETING):
        return State(phase.value)
    return State.UNREACHABLE


# A claim's value: the worktree id, or a random value when the id would not fit (new_claim()).
# Within what a Hetzner label value may hold: at most 63 characters of
# letters, digits, `-`, `_` and `.`, starting and ending with a letter or digit.
_CLAIM_VALUE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?")


def new_claim(wid: str | None, nonce: str) -> str:
    """The claim one waiting run writes on every server it creates: its
    worktree id, so every wait of that worktree, a rerun included, owns the
    servers any of them created, and a reading that shows that worktree's full
    run there releases it. A worktree id that would not make a valid label
    value is replaced by `nonce`, which only this wait holds. Two waits of one
    worktree at once share a claim; the per-worktree launch lock and the
    in-flight check keep two full runs of one worktree apart."""
    if wid and _CLAIM_VALUE.fullmatch(wid):
        return wid
    return nonce


def claim_on(machine: Machine, runs: Iterable[ObservedRun], now: datetime | None) -> str | None:
    """The claim that holds on `machine` at `now`, or None (cassini-9rx5.34).

    A claim holds from its server's creation until the server's provisioning
    window and CLAIM_GRACE_S have passed: by then the run it was made for has
    either placed there or is not coming. It holds no longer once a complete
    reading shows that worktree's full run there, live or finished (`runs` is
    every run the reading saw): the claim has done its work, and the server is
    anyone's, so a run that finished early leaves no idle server that every
    other wait passes over to buy its own. Derived, never stamped, so a claim
    whose run never arrives lapses by itself. Without `now` no claim holds."""
    server = machine.server
    if server is None or now is None:
        return None
    claim = server.labels.get(CLAIM_LABEL)
    if not claim:
        return None
    if not policy.claim_window_open(server.created_at, machine.provision_timeout_s, now):
        return None
    if any(run.full_run and run.id == claim for run in runs):
        return None
    return claim


def taken_by_another(view: MachineView, claim: str | None) -> bool:
    """Whether a claim other than `claim` holds on the machine: a server
    created for another waiting run, which this one neither places on nor
    counts as capacity on its way. A claim is its worktree's id (new_claim),
    so a rerun of that worktree takes the server its earlier wait created
    rather than buying one more (policy.held_by_another)."""
    return policy.held_by_another(view.claimed_by, claim)


def _full_runs(live: Iterable[ObservedRun], slots: Iterable[ObservedSlot]) -> int:
    """How many full runs take a machine's slots, each counted once by its
    run id (cassini-2i57.25): the live full runs the reading shows, the runs
    a reservation names, which have not started, and the full runs a held
    slot names that the reading does not show live. A live run whose id the
    reading lacks counts on its own. A held slot that names no run adds
    nothing: its run is one the reading already shows, or none that can be
    counted; the box counts it against a full run's limit instead."""
    shown = [run for run in live if run.full_run]
    named = {run.run_id for run in shown if run.run_id is not None}
    unnamed = sum(1 for run in shown if run.run_id is None)
    named |= {s.run_id for s in slots if s.run_id is not None and (s.phase is SlotPhase.RESERVED or s.full_run)}
    return len(named) + unnamed


def observed_phase(server: CloudServer | None, observation: Observation) -> Phase | None:
    """A machine's observed phase (phases.observed): from its provider's
    mapped status, the reclaim witness, and whether `observation` is
    complete. None for a permanent machine. Reads no label."""
    if server is None:
        return None
    return phases.observed(server.reported, reclaimed=server.reclaimed, complete=observation.complete)


def assess(machine: Machine, observation: Observation, now: datetime | None = None) -> MachineView:
    """Derive a machine's phase, capacity and free run slots from one
    observation (cassini-2i57.23).

    The phase is phases.observed() of the provider's mapped status and the
    reading's completeness. Capacity and free slots come only from a
    complete reading of an active server, or of a permanent machine
    (phases.readable): a server its provider is booting, deleting, has
    powered off, or took back has none, whatever its probe says. The live
    runs and full runs of any complete reading are still counted, for the
    deletion rules: a reading that shows a run is never idle.

    `now` decides whether an unreadable temporary server is still in its
    provisioning grace, and which claim holds on it (claim_on). Without it,
    nothing is provisioning and no claim holds. A server carrying
    SEEN_AT_LABEL is never provisioning, whatever its age: it has given a
    complete reading, the rule reconcile deletes by (policy.decide). Nor is
    one whose phase is not coming (phases.coming): a young server its
    provider is deleting is not capacity on its way.

    cassini-2i57.25: the box's taken slots count as well as the live runs
    (_full_runs), and a machine with any slot reserved or held is never
    idle.
    """
    server = machine.server
    phase = observed_phase(server, observation)
    readable = phases.readable(phase, observation.complete)
    provisioning = (
        server is not None
        and not readable
        and now is not None
        and phases.coming(phase)
        and policy.provisioning(
            server.created_at, machine.provision_timeout_s, now, seen=SEEN_AT_LABEL in server.labels
        )
    )
    if not observation.complete:
        unread = Capacity.UNKNOWN
        return MachineView(machine, observation, phase, unread, (), 0, 0, claim_on(machine, (), now), provisioning)
    live = tuple(run for run in observation.runs if run.live)
    full_runs = _full_runs(live, observation.taken_slots)
    free = max(machine.max_runs - full_runs, 0) if readable else 0
    occupied = bool(live or observation.taken_slots)
    capacity = phases.capacity(readable=readable, occupied=occupied, free_slots=free)
    claim = claim_on(machine, observation.runs, now)
    return MachineView(machine, observation, phase, capacity, live, full_runs, free, claim, provisioning)


def fits(view: MachineView, mem_gb: float | None = None) -> bool:
    """Whether one more full run fits on this machine right now.

    Idle or ready capacity (phases.placeable: full has no free slot, and
    unknown capacity, an unreadable machine's or a server that is not
    active, cannot vouch for one), a free run slot, and, when `mem_gb` is
    given, at least that much available memory. An observation that reports no memory figure fits: the measured
    `MemAvailable` check at launch (`lifecycle.start_run`) is the last word on
    the chosen host, and it already admits an unreadable figure rather than
    blocking on it.
    """
    if not phases.placeable(view.capacity) or view.free_slots <= 0:
        return False
    available = view.observation.mem_available_gb
    return mem_gb is None or available is None or available >= mem_gb


def place(
    views: Iterable[MachineView],
    mem_gb: float | None = None,
    pools: Sequence[str] = (),
    claim: str | None = None,
    prefer: str | None = None,
) -> MachineView | None:
    """The machine one more full run goes on, or None when none fits.

    A server another waiting run's claim holds is never one (cassini-9rx5.34):
    it was created for that run. `claim` is this run's own, whose servers it
    may take.

    In order (docs/architecture/fleet.md, "Placement"):

    1. The machine whose ssh alias is `prefer`, the one this worktree's last
       full run went to (its launch record), when it is one the run fits
       (cassini-2i57.11, the owner's rerun affinity: keep a warm machine for
       one worktree's reruns rather than run in parallel on another).
    2. A permanent machine, most free slots first. It costs nothing extra.
    3. A temporary server, in the order of `pools` (the configured order,
       cheapest first), then fewest free slots first within a pool, so the
       others empty out, go idle, and are deleted. A server of a pool not in
       `pools` comes last.
    4. None: the caller waits for capacity.

    Ties break by name, so one snapshot always yields the same choice.
    """
    candidates = [view for view in views if fits(view, mem_gb) and not taken_by_another(view, claim)]
    if prefer is not None:
        again = [view for view in candidates if view.machine.ssh_alias == prefer]
        if again:
            return again[0]
    permanent = sorted(
        (v for v in candidates if v.machine.kind is Kind.PERMANENT), key=lambda v: (-v.free_slots, v.machine.name)
    )
    if permanent:
        return permanent[0]
    rank = {name: index for index, name in enumerate(pools)}
    ephemeral = sorted(
        (v for v in candidates if v.machine.kind is Kind.EPHEMERAL),
        key=lambda v: (rank.get(v.machine.pool or "", len(rank)), v.free_slots, v.machine.name),
    )
    return ephemeral[0] if ephemeral else None


# --- Policy's facts, built from fleet types (cassini-2i57.4) ----------------
#
# fleet/policy.py reads no fleet type, so each rule's facts are built here,
# once, from the types above: no caller reads a pool's limits or a server's
# labels to restate a rule.


def server_facts(view: MachineView, launched: Collection[str] = ()) -> policy.ServerFacts:
    """What the policy knows about one machine, from its view. `launched`
    is the ssh aliases this controller's launch records name (the look's
    FleetStatus.launched, cassini-2i57.9): a record that names the machine
    blocks the provisioning rule's deletion with no copy. The provider's
    account, from the observed phase (cassini-2i57.23): reclaimed, failed,
    or off, with since when it has been off as recorded. The idle timeout
    the run that ended last on it carried (last_idle_timeout,
    cassini-2i57.62), from the same reading."""
    server = view.machine.server
    labels = server.labels if server is not None else {}
    off_since = labels.get(PHASE_SINCE_LABEL) if labels.get(PHASE_LABEL) == Phase.OFF.value else None
    # A recorded phase but booting or failed, or one this version cannot
    # read (recorded() gives None for it), may show a past complete reading
    # (phases.BEFORE_ANY_READING, cassini-2i57.37).
    shows_a_reading = PHASE_LABEL in labels and recorded(labels).phase not in phases.BEFORE_ANY_READING
    return policy.ServerFacts(
        name=view.machine.name,
        permanent=view.machine.kind is Kind.PERMANENT or server is None,
        fleet_labelled=labelled(labels, FleetValue.EPHEMERAL),
        created_at=server.created_at if server is not None else None,
        busy_at_label=labels.get(BUSY_AT_LABEL),
        complete=view.observation.complete,
        provisioning=view.provisioning,
        live_runs=len(view.live_runs),
        seen_at_label=labels.get(SEEN_AT_LABEL),
        claimed_by=view.claimed_by,
        reserved=sum(1 for s in view.observation.slots if s.phase is SlotPhase.RESERVED),
        held=sum(1 for s in view.observation.slots if s.phase is SlotPhase.HELD),
        failed_in_controller=view.observation.failed_at is FailedAt.CONTROLLER,
        launch_recorded=view.machine.ssh_alias in launched,
        phase_shows_a_reading=shows_a_reading,
        reclaimed=view.phase is Phase.RECLAIMED,
        failed=view.phase is Phase.FAILED,
        off=view.phase is Phase.OFF,
        off_since_label=off_since,
        idle_timeout_s=last_idle_timeout(view.observation.runs),
    )


def pool_facts(pool: Pool, views: Iterable[MachineView], error: str | None = None) -> policy.PoolFacts:
    """One pool as scale-up sees it: every listed server of it (`views`),
    or, when it could not be listed, why (`error`)."""
    if error is not None:
        return policy.PoolFacts(pool.name, pool.max_servers, None, error)
    return policy.PoolFacts(pool.name, pool.max_servers, [server_facts(v) for v in views])


def created_facts(
    name: str, pool: Pool | None, created: CloudServer | None, view: MachineView | None, listed_at: int | None
) -> policy.CreatedFacts:
    """One server a waiting run created, as one look read it: `created` is
    the provider's record from the create, `view` the look's reading of it
    and `listed_at` its place in the look's listing (both None when the
    listing does not have it yet). Completeness, creation, and the provider's
    mapped status only (phases.going: reclaimed, deleting, off, failed, or
    gone, cassini-2i57.23): never the state the reading is assessed to
    (tests/test_guards_fleet_wait_coming.py, cassini-9rx5.46)."""
    listed = view.machine.server if view is not None and view.machine.server is not None else created
    observation = view.observation if view is not None else None
    return policy.CreatedFacts(
        name=name,
        created_at=listed.created_at if listed is not None else None,
        provision_s=pool.provision_timeout_s if pool is not None else 0,
        listed_at=listed_at if view is not None else None,
        complete=observation is not None and observation.complete,
        down=listed is not None and phases.going(listed.reported, reclaimed=listed.reclaimed),
        mem_total_gb=observation.mem_total_gb if observation is not None else 0.0,
        mem_available_gb=observation.mem_available_gb if observation is not None else None,
        live_runs=len(view.live_runs) if view is not None else 0,
    )


class Imaged(Protocol):
    """A provider's image or disk snapshot (ports.CloudImage), as far as the
    policy reads one."""

    @property
    def id(self) -> str: ...
    @property
    def labels(self) -> Mapping[str, str]: ...
    @property
    def created_at(self) -> datetime: ...
    @property
    def ready(self) -> bool: ...
    @property
    def failed(self) -> bool: ...
    @property
    def writing(self) -> bool: ...


def image_facts(image: Imaged, kind: FleetValue, pool: str) -> policy.SnapshotFacts:
    """What the policy knows about one of `pool`'s images (FleetValue.IMAGE)
    or disk snapshots (FleetValue.SNAPSHOT), from one listing."""
    labels = image.labels
    return policy.SnapshotFacts(
        id=image.id,
        fleet_labelled=labelled(labels, kind, pool),
        server_id=labels.get(SERVER_ID_LABEL),
        created_at=image.created_at,
        ready=image.ready,
        failed=image.failed,
        writing=image.writing,
    )


def stale_builder(server: CloudServer, pool: str, now: datetime) -> bool:
    """Whether `server` is a builder of `pool` no live bake can still own at
    `now` (policy.stale_builder): the one judge the next bake and reconcile's
    sweep both ask, by the builder's own deadline, or without one it can
    read, by the longest budget any bake can have (cassini-2i57.27). One its
    provider witnesses gone (EC2 lists a terminated instance for a while,
    cassini-2i57.23) has nothing left to delete."""
    if server.gone:
        return False
    return policy.stale_builder(
        of_pool=labelled(server.labels, FleetValue.BUILDER, pool),
        deadline_label=server.labels.get(DEADLINE_LABEL),
        created_at=server.created_at,
        now=now,
    )


# --- What a server records (cassini-2i57.23) ---------------------------------
#
# docs/architecture/fleet-state.md, "The fields of a server": the last phase
# a look observed, since when, and the intent open on it. Advisory: no
# deletion rule reads them, except the off server's deadline the page times
# from cassini.phase-since (policy.decide), which falls back to the
# unreachable rule's clock when it cannot be read.

# The last phase a look recorded (phases.Phase, never unread or unknown).
PHASE_LABEL = "cassini.phase"
# Unix seconds of the look that recorded it.
PHASE_SINCE_LABEL = "cassini.phase-since"
# The intent open on the server, `<intent>.<op id>` (phases.Intent).
INTENT_LABEL = "cassini.intent"
# The idle guard's operation id, always the same (docs/architecture/
# fleet-state.md, "Delete gate"): the id its fence on the box holds, and its
# draining intent's (cloud-init.yaml's guard, rendered by cloudinit.py).
GUARD_OP = "guard"
# An operation's id: 12 hexadecimal characters, or the idle guard's own.
_OP = re.compile(rf"[0-9a-f]{{12}}|{GUARD_OP}")


@dataclass(frozen=True)
class Recorded:
    """What a server's labels record, read: its phase and since when, and
    its open intent with the operation's id. `unreadable` names each label
    whose value this version cannot read: the anomaly unreadable-record, and
    nothing is written over it."""

    phase: Phase | None = None
    since: str | None = None
    intent: phases.Intent | None = None
    op: str | None = None
    unreadable: tuple[str, ...] = ()


def recorded(labels: Mapping[str, str]) -> Recorded:
    """What `labels` record (Recorded)."""
    bad: list[str] = []
    phase = None
    raw = labels.get(PHASE_LABEL)
    if raw is not None:
        try:
            phase = Phase(raw)
        except ValueError:
            phase = None
        if phase is None or phase in phases.UNRECORDED:
            phase = None
            bad.append(PHASE_LABEL)
    since = labels.get(PHASE_SINCE_LABEL)
    intent = op = None
    raw = labels.get(INTENT_LABEL)
    if raw is not None:
        word, _, op_id = raw.partition(".")
        try:
            intent = phases.Intent(word)
        except ValueError:
            intent = None
        if intent is None or not _OP.fullmatch(op_id):
            intent = None
            bad.append(INTENT_LABEL)
        else:
            op = op_id
    return Recorded(phase, since, intent, op, tuple(bad))


def recorded_labels(listed: Mapping[str, str], phase: Phase, at: datetime) -> dict[str, str]:
    """The phase labels a look at `at` that observed `phase` writes over a
    server carrying `listed`: cassini.phase and cassini.phase-since.
    Nothing over a phase or intent this version cannot read, nothing over a
    phase recorded later than `at` (phase-since never moves back: a
    phase-since that cannot be read gives way, as an unreadable clock does,
    policy.later_stamp), and nothing at all for a phase a look never
    records."""
    if phase in phases.UNRECORDED:
        return {}
    now = recorded(listed)
    if now.unreadable:
        return {}
    since = policy.stamp_label(at)
    if policy.later_stamp(listed.get(PHASE_SINCE_LABEL), since, at) != since:
        return {}
    labels = {PHASE_LABEL: phase.value, PHASE_SINCE_LABEL: since}
    return labels


def intent_label(intent: phases.Intent, op: str) -> str:
    """cassini.intent's value for `intent` opened by the operation `op`:
    `<intent>.<op id>`, which fits every provider's label limits."""
    return f"{intent.value}.{op}"


@dataclass(frozen=True)
class IntentChange:
    """What one label write does to a server's cassini.intent
    (docs/architecture/fleet-state.md, "The fields of a server", invariant
    12): open `write`'s draining intent, and withdraw `withdraw`'s own.
    Both leave a value this version cannot read as it is.

    Another operation's draining intent is written over only past its
    deadline: when its op is in `over`, the ops this command's look found
    past theirs (open-intent, or the controller's own deletion that waits
    for a snapshot), or once the gate has taken the fence itself (`fenced`:
    a fence is live until its expiry, which is its intent's deadline). An
    operator's `cassini fleet kill --force` (`force`) writes over it on a
    machine it cannot fence as well, and says so: a kill reads no journal,
    so it cannot tell whether that operation still runs (the lead,
    2026-11-24)."""

    write: str | None = None
    withdraw: str | None = None
    over: frozenset[str] = frozenset()
    fenced: bool = False
    force: bool = False


def changed_intent(listed: Mapping[str, str], change: IntentChange) -> tuple[str | None, str | None]:
    """cassini.intent's value once `change` is made over a server carrying
    `listed` (None: no intent label), and why the intent `change` writes
    cannot be, else None. Nothing is written over a value this version
    cannot read (the page's unreadable-record): it stays, the write's intent
    is on record in its journal line alone, and the deletion rules, which
    never read it, still apply."""
    now = recorded(listed)
    value = listed.get(INTENT_LABEL)
    if INTENT_LABEL in now.unreadable:
        return value, None
    if change.withdraw is not None and now.op == change.withdraw:
        value, now = None, Recorded(now.phase, now.since)
    if change.write is None:
        return value, None
    if held_by_another(now, change.write) and not (change.fenced or change.force or now.op in change.over):
        return (
            value,
            f"another operation's draining intent, {value}, is on it, and this deletion did not fence its machine",
        )
    return intent_label(phases.Intent.DRAINING, change.write), None


def held_by_another(now: Recorded, op: str) -> bool:
    """Whether `now` records a draining intent of an operation other than `op`."""
    return now.intent is phases.Intent.DRAINING and now.op != op
