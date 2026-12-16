"""The fleet's view of the outside world, as Protocols.

The service depends on these and never on an adapter's module, so a test, a
second provider, or a faster probe replaces one adapter without touching the
policy or the service.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from cassini.fleet import policy
from cassini.fleet.billing import Charge, Resource
from cassini.fleet.domain import (
    FLEET_LABEL,
    CloudServer,
    FleetValue,
    Machine,
    Observation,
    ObservedSlot,
    Pool,
    ServerRequest,
)

if TYPE_CHECKING:
    from cassini.slots import Reservation


@dataclass(frozen=True)
class RetainedRuns:
    kept: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    deferred: str | None = None


class RunRetention(Protocol):
    def retain(self, roots: tuple[Path, ...], keep: int, *, apply: bool, alive: frozenset[str]) -> RetainedRuns: ...


class ControlBusy(OSError):
    """Another short controller deadline publication or expiry owns this resource."""


class ControllerObservation(Protocol):
    """One exact instance's durable observation, accessed under its lock."""

    def read(self) -> str | None: ...

    def renew(self, observed_at: datetime) -> None: ...


class ControllerObservations(Protocol):
    """The controller owns this clock; provider label writers cannot erase it."""

    def read(self, pool: Pool, server: CloudServer) -> str | None: ...

    def hold(self, pool: Pool, server: CloudServer) -> AbstractContextManager[ControllerObservation]: ...


@dataclass(frozen=True)
class CloudImage:
    """A provider's disk image of a server, in provider-neutral terms: the
    fleet's baked snapshot (cassini-9rx5.6), or a copy of a server that
    could not be reached (cassini-9rx5.16)."""

    id: str
    description: str
    created_at: datetime
    labels: Mapping[str, str] = field(default_factory=dict)
    # Whether a server can boot from it yet. A snapshot is not ready while
    # the provider is still writing it, and the server it was taken from is
    # locked until then.
    ready: bool = False
    # The provider gave up writing it, so it will never be ready
    # (cassini-9rx5.20). Never set together with `ready`.
    failed: bool = False
    # The provider says it is still writing it: EC2's `pending`, Hetzner's
    # `creating` (cassini-2i57.27). Only such an image ages out. One that is
    # none of the three, an AMI disabled or `transient`, a Hetzner snapshot
    # `unavailable`, or a state the adapter does not know, is kept, however
    # old. Never set together with `ready` or `failed`.
    writing: bool = False
    # Provider-reported physical image size, never allocated root capacity.
    billing_size_gb: str | None = None


def newest(images: Sequence[CloudImage]) -> CloudImage | None:
    """The newest of a provider's `images`, or None when there are none:
    the one ordering rule every adapter applies to them, by creation then
    id, a numeric id ordering as a number (policy.newest_key). The images
    are read as the provider listed them -- `labels` is a read-only Mapping,
    as every field of the record is -- and never written to (DRY-24: the
    fake, aws.py and hetzner.py each ordered images their own way).
    """
    return max(images, key=lambda image: policy.newest_key(image.created_at, image.id)) if images else None


def find(server_id: str, servers: Sequence[CloudServer]) -> CloudServer | None:
    """The server `server_id` names in a provider's listing, or None when
    the listing holds none of it. An absence from a listing is `unknown`,
    never a witness that a server is gone: only the provider's own read by
    id answers that (CloudReader.read_server, docs/architecture/
    fleet-state.md, invariant 3). The one lookup every reader of a listing
    applies (DRY-24: reconcile.py, gate.py and bake.py each held a copy)."""
    return next((server for server in servers if server.id == server_id), None)


class MachineProbe(Protocol):
    """Reads one machine: its live runs and its load."""

    def observe(self, machine: Machine) -> Observation:
        """One reading of `machine`. Never raises for an unreachable machine;
        returns an incomplete Observation that says why."""
        ...


@dataclass(frozen=True)
class FenceRefused:
    """Why a fence was not taken (cassini-2i57.9), and whether the box may
    have made it all the same: a take whose answer was lost after it
    reached the box may have, one that never reached it (ssh could not
    connect) most likely did not, and one another operation's live fence
    refused did not."""

    why: str
    may_hold: bool = False


@dataclass(frozen=True)
class FenceReading:
    """A deletion's last reading of a fenced machine's box, under its
    admission lock (cassini-2i57.9): the slots held or reserved there, or
    why there is no such reading."""

    taken: tuple[ObservedSlot, ...] = ()
    # The fence no longer holds the deletion's id: whose it holds now. The
    # server is kept, and the fence, not its own, is never removed.
    lost: str | None = None
    # The box could not be asked, or did not answer.
    error: str | None = None
    # The fence still holds the deletion's id, but expired by the box's
    # clock: admission reopened, so the reading cannot vouch for the gap.
    expired: str | None = None


class MachineFence(Protocol):
    """The deletion fence on a machine's box (docs/architecture/fleet-state.md,
    "Delete gate", cassini-2i57.9): taken before a deletion copies, read
    under the box's admission lock at its last step, and removed only by
    the operation that holds it. Never raises: each answer says why it
    failed."""

    def take(self, machine: Machine, op: str, ttl_s: int) -> FenceRefused | None:
        """Fence `machine` for the operation `op` for `ttl_s` seconds by its
        box's clock: None when it holds, else why not (another operation's
        live fence, or a box that could not be asked) and whether the box
        may have made the fence anyway."""
        ...

    def last_reading(self, machine: Machine, op: str) -> FenceReading:
        """Under the box's admission lock: whether the fence still holds
        `op`, and which slots are held or reserved."""
        ...

    def release(self, machine: Machine, op: str) -> str | None:
        """Remove `op`'s own fence from `machine`: None when done or when it
        holds no fence of `op`'s, else why it could not be asked (the fence
        then expires by itself)."""
        ...

    def vacancy(self, machine: Machine) -> str | None:
        """None when `machine`'s box was read and holds nothing: no slot
        held or reserved, no run directory in its run root. Else what it
        holds, or why it could not be read. The no-copy case 2 of a server
        no look ever read completely rests on None alone."""
        ...


class ReconcileBusy(RuntimeError):
    """Another reconcile is applying against this journal; retry later."""


class Journal(Protocol):
    """The fleet's transition journal on this machine
    (docs/architecture/fleet-state.md, "Tracing", cassini-2i57.23): one
    JSON object per line, appended only. fleet/journal.py is the one module
    that appends to it (tests/test_guards_fleet_one_journal_writer.py)."""

    def reconciling(self) -> AbstractContextManager[None]:
        """Exclusively hold this journal's reconciliation across its whole
        apply, before any inventory or decisions. Separate from append and
        rotation locks. Raises ReconcileBusy immediately on contention,
        OSError if the lock cannot be taken. Releases on every exit."""
        ...

    def append(self, lines: Iterable[Mapping[str, Any]]) -> None:
        """Append `lines`, stamped with the writer's clock and host. Raises
        OSError when the journal cannot be written."""
        ...

    def lines(self) -> tuple[dict[str, Any], ...]:
        """Every line, oldest first. Raises OSError when the journal is
        there and cannot be read."""
        ...

    def history(self) -> tuple[dict[str, Any], ...]:
        """Stable bounded current+rotated records, oldest first; raises on
        unreadable, missing or concurrently changing history. No semantics."""
        ...

    def append_billing_set(self, line: Mapping[str, Any]) -> None:
        """Append one whole bounded semantic pricing envelope or raise.
        The file adapter owns serialization and its byte bound."""
        ...

    def rotate(self, carry: Callable[[tuple[dict[str, Any], ...]], Iterable[Mapping[str, Any]]]) -> str | None:
        """Past the journal's size or age bound, start its next file with
        the lines `carry` makes of every line it holds, read under the lock
        appends take, and keep the old file beside it (cassini-2i57.36). An
        append waiting meanwhile lands in the next file. None when inside
        its bounds or rotated; else why it could not be. Never raises."""
        ...


class ProviderError(RuntimeError):
    """The provider refused or failed a call. The message says which call."""


class ProviderRateLimited(ProviderError):
    """A safe provider refusal shared by waiting local listing readers."""

    COOLDOWN_S = 60.0

    def __init__(self) -> None:
        super().__init__("provider API rate limit reached; inventory is unknown; retry after the shared 60s cooldown")


class ProviderCooldown(Protocol):
    """Provider-account quota refusal shared by every local operation."""

    def check(self) -> None: ...

    def limited(self) -> None: ...


class Pricer(Protocol):
    """Catalogue facts for an observed closed resource; no mutations."""

    def price_server(self, resource: Resource) -> tuple[Charge, ...]: ...


class ParameterAbsent(ProviderError):
    """The secret store answered that a parameter does not exist. It was
    read, so this is no outage: the parameter may have been taken away on
    purpose (the thin review of cassini-2i57.34)."""


class OutOfCapacity(ProviderError):
    """Every (server type, location) pair in a request was out of stock."""


# The one module that mints a Condemned (cassini-2i57.9).
_MINTER = "cassini.fleet.gate"


class Condemned:
    """A server the delete gate read again and condemned: the one thing
    CloudMutator.delete_server takes (cassini-2i57.9).

    Only fleet/gate.py makes one, right after it listed the server's pool
    and probed the machine again at a fresh clock, and found the deletion
    still due by the rule it was asked about. This class refuses to be
    built, and to be subclassed anywhere but fleet/gate.py, whose own
    subclass refuses any caller without the token it keeps: the pattern of
    `daemon._Reference`. A plain id is not one, so no module can delete a
    server without that reading (tests/test_guards_fleet_one_delete_gate.py).
    It carries the provider's record of the server as the gate listed it,
    the pool, and the rule it goes by.
    """

    __slots__ = ("_server", "_pool", "_rule")

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        if cls.__module__ != _MINTER:
            raise TypeError(f"only fleet/gate.py condemns a server; {cls.__module__}.{cls.__name__} may not")

    def __new__(cls, *args: object, **kwargs: object) -> Condemned:
        if cls is Condemned:
            raise TypeError("a Condemned comes from the delete gate (fleet/gate.py), never built by hand")
        return super().__new__(cls)

    def __init__(self, server: CloudServer, pool: str, rule: str) -> None:
        self._server, self._pool, self._rule = server, pool, rule

    @property
    def server(self) -> CloudServer:
        return self._server

    @property
    def builder(self) -> bool:
        return self._server.labels.get(FLEET_LABEL) == FleetValue.BUILDER.value

    @property
    def server_id(self) -> str:
        return self._server.id

    @property
    def name(self) -> str:
        return self._server.name

    @property
    def created_at(self) -> datetime:
        return self._server.created_at

    @property
    def pool(self) -> str:
        return self._pool

    @property
    def rule(self) -> str:
        return self._rule

    def __repr__(self) -> str:
        return f"Condemned({self._server.name!r}, server {self._server.id}, pool {self._pool}, by {self._rule})"


def condemned_id(condemned: object) -> str:
    """The server id an adapter's delete_server deletes, from what it was
    handed: a Condemned, or a TypeError for anything else, a plain id first
    of all, before any call reaches the provider."""
    if not isinstance(condemned, Condemned):
        raise TypeError(
            f"delete_server takes what the delete gate condemned (fleet/gate.py), not {type(condemned).__name__} "
            f"{condemned!r}"
        )
    return condemned.server_id


@dataclass(frozen=True)
class Gone:
    """A provider's positive witness that a server is gone, from a read of
    it by id (CloudReader.read_server, cassini-2i57.23): Hetzner's
    `GET /servers/{id}` answering 404 `not_found`, or EC2's NotFound for an
    instance over an hour old. Never an absence from a listing, which is
    `unknown` (docs/architecture/fleet-state.md, invariant 3)."""

    server_id: str
    # What the provider answered, in its own words, for the journal.
    witness: str


class CloudReader(Protocol):
    """Lists temporary servers and the images they boot from: all a module
    needs that only decides what is there (the sweep, the bake's plan, the
    read side). It has no delete to call (cassini-2i57.9).

    The provider's listing is the only record of which temporary servers
    and fleet images exist. Implementations hold no cache: every call reads
    the provider itself.
    """

    def list_servers(self, label_selector: str) -> list[CloudServer]:
        """Every server matching `label_selector` (Hetzner selector syntax,
        such as `cassini.fleet=ephemeral`)."""
        ...

    def read_server(self, server_id: str, created_at: datetime | None = None) -> CloudServer | Gone:
        """The server with `server_id`, as the provider answers for it now:
        its record, or Gone when the provider positively says it is gone.
        `created_at` is when it was created, as far as the caller knows: a
        provider whose reads lag its writes (EC2) gives a witness only for
        a server old enough. Raises ProviderError for any other answer: no
        answer is no witness, and the server stays unknown."""
        ...

    def list_images(self, label_selector: str) -> list[CloudImage]:
        """Every snapshot matching `label_selector`: ready, still being
        written, or failed."""
        ...


class ReadListings(Protocol):
    """Coordinated ordinary read-side metadata; never a mutation safety read."""

    def read(self, pool: Pool) -> list[CloudServer]: ...

    def invalidate(self, pool: Pool | None = None) -> None: ...

    def stamping(self, pool: Pool) -> AbstractContextManager[None]: ...

    def mutating(self, pool: Pool) -> AbstractContextManager[None]: ...


@dataclass(frozen=True)
class Termination:
    """Positive terminal evidence for the exact generation a delete condemned."""

    ended_at: datetime
    basis: str
    dimensions: Mapping[str, str] = field(default_factory=dict)


class CloudMutator(CloudReader, Protocol):
    """A CloudReader that also creates, labels, snapshots, and deletes
    temporary servers, and deletes images. A server's deletion takes a
    Condemned, which only the delete gate makes (cassini-2i57.9).

    Implementations hold no cache: every call writes the provider itself.
    """

    def create_server(self, request: ServerRequest) -> CloudServer:
        """Create one server, trying each (type, location) pair in order.
        Raises OutOfCapacity when every pair is refused for stock."""
        ...

    def create_builder(self, request: ServerRequest) -> CloudServer:
        """Create the server a bake images (cassini-9rx5.39): as
        create_server, except that its own power-off leaves it powered off,
        its disk whole, for snapshot_server. Hetzner keeps every server that
        way; EC2 launches it from a template that stops on shutdown, where a
        server's terminates. Raises what create_server raises."""
        ...

    def set_labels(self, server_id: str, labels: Mapping[str, str]) -> CloudServer:
        """Replace the server's labels with `labels` and return the server."""
        ...

    def delete_server(self, condemned: Condemned) -> Termination | None:
        """Delete the server the gate condemned. Deletion, not shutdown:
        Hetzner bills a stopped server. A server the provider positively
        says is gone is not an error; an answer that only fails to find it
        is not a witness on a provider whose reads lag its writes (EC2), and
        is confirmed first. For a builder, returns terminal evidence when
        available. Raises TypeError for anything but a Condemned."""
        ...

    def snapshot_server(self, server_id: str, description: str, labels: Mapping[str, str]) -> CloudImage:
        """Start a disk snapshot of the server and return its image at once,
        usually not yet `ready`. Needs no network access to the server; a
        powered-off server gives a consistent disk."""
        ...

    def delete_image(self, image_id: str) -> None:
        """Delete the image. Deleting one that no longer exists is not an
        error."""
        ...


class ArchiveFailed(RuntimeError):
    """The copy of a server's run directories did not complete. The server
    must not be deleted; the message says what failed."""


class ArchiveBusy(ArchiveFailed):
    """Another copy, reader or retention operation owns this entry's lock."""


class CopyState(Enum):
    """How an archive entry's last copy ended, as the entry's own records
    say (cassini-2i57.26). A copy is complete only when a record written
    after it finished says so: what a stopped copy leaves looks like what a
    finished one leaves."""

    # A completion record names the copy the entry's start record names.
    COMPLETE = "complete"
    # A failure record names that copy.
    FAILED = "failed"
    # Neither does: the copy is still running, or its process stopped
    # midway.
    INCOMPLETE = "incomplete"
    # Written before entries recorded how a copy ended: no start record, or
    # one without a format. Retention keeps its old rule for it.
    LEGACY = "legacy"


@dataclass(frozen=True)
class ArchiveEntry:
    """One server's copy in an archive root (cassini-9rx5.44)."""

    # The entry's own name in the root: `<server name>-<server id>`.
    name: str
    # Where it is.
    path: str
    # The pool the copy came from, as the entry itself records it; None for
    # an entry written before entries named their pool.
    pool: str | None
    # When it was last copied to: the time its record carries, or, with no
    # record, when it last changed.
    copied_at: datetime
    # How that copy ended (cassini-2i57.26). Retention keeps an incomplete
    # one, whatever its age.
    copy: CopyState
    # Canonical exact-instance owner for immutable preservation generations.
    server_entry: str | None = None


@dataclass(frozen=True)
class RecoveredIngestion:
    published: tuple[str, ...] = ()
    discarded: tuple[str, ...] = ()
    busy: tuple[str, ...] = ()
    pending: int = 0
    errors: tuple[str, ...] = ()


class CompletedRuns(Protocol):
    def preservation_location(self, machine: Machine) -> str:
        """The authoritative archive location, after successful final ingestion."""
        ...

    def ingest(self, machine: Machine, now: datetime, *, final: bool = False) -> tuple[str, ...]:
        """Publish full, finalized exact runs, independently of client pulls.

        Return newly published run IDs. Retries are idempotent, including after
        payload retention; raise ArchiveFailed for an incomplete transfer.
        A fenced final copy of an exact temporary instance may separately
        preserve provisional payloads without finalizing their verdicts.
        """
        ...


class Archiver(CompletedRuns, Protocol):
    """Copies a temporary server's run directories to the archive before the
    fleet deletes it (docs/architecture/fleet.md, "Deletion"), and lists and
    removes what it copied, for reconcile's retention.

    One contract, whichever adapter copies (cassini-2i57.16): the entry the
    archive writes for one server is named the same way, so retention, which
    reads the name through the port, never matches a live server's results
    by the wrong name and prunes them (the review's A11/DRY-16)."""

    def recover_staging(self, now: datetime) -> RecoveredIngestion:
        """Recover completed transfers or account/discard inactive partial stages."""
        ...

    def entry_name(self, machine: Machine) -> str:
        """The name of the entry `archive` writes `machine`'s results into,
        `<server name>-<server id>` (the name alone for a machine whose
        server is gone), without copying anything."""
        ...

    def archive(self, machine: Machine, now: datetime) -> str:
        """Copy the results of every run directory on `machine` to the
        archive, recording `machine`'s pool and `now` with them, and return
        where they landed. Raises ArchiveFailed when any part of the copy
        did not complete; the caller then keeps the server."""
        ...

    def entries(self) -> tuple[ArchiveEntry, ...]:
        """Every entry this archive wrote, and nothing else its root holds.
        Raises OSError when the root cannot be read; a root that does not
        exist yet holds none."""
        ...

    def remove(self, entry: ArchiveEntry) -> bool:
        """Delete `entry`, unless it was copied to again since it was
        listed: then keep it and return False."""
        ...

    def last_failure(self, machine: Machine) -> str | None:
        """Why the last copy of `machine` failed, or None when it did not
        fail or was never tried."""
        ...


class BoxSlots(Protocol):
    """The run slots on a machine's box, as `cassini run`'s placement takes
    and hands back one (docs/architecture/fleet-state.md, "Run slot";
    fleet/placement.py, cassini-2i57.11). cassini/boxslots.py is the adapter,
    whose verbs pipe cassini/slots.py to the machine they name (`host`, its
    ssh alias), never to the process's REMOTE_TEST_HOST.

    Every call names the box's run root (`base`) and the machine. A refusal
    the caller acts on is slots.SlotsBusy; any other exception is a box that
    could not be asked, or that did not answer as the script does
    (boxslots.SlotScriptFailed), and the caller says why."""

    def reserve(self, base: str, run_id: str, *, host: str, limit: int, count: int) -> Reservation:
        """Reserve one of `host`'s run slots for `run_id`, refused once
        `limit` are taken (the machine's own max_runs). `count` provisions a
        box that records no cap. Raises slots.SlotsBusy when the box refuses."""
        ...

    def renew(self, base: str, run_id: str, *, host: str, until: float) -> Reservation:
        """Extend this run's live reservation only; refuse expired or adopted reservations."""
        ...

    def release(self, base: str, run_id: str, *, host: str) -> None:
        """Hand `run_id`'s reservation on `host` back, for a run that will
        not start. One that is not handed back frees its slot at its TTL."""
        ...


class NameLedger(Protocol):
    """The record of the highest server number handed out for each pool
    (docs/architecture/fleet.md, "Server names"), one file per pool on this
    machine: the machine's own, kept beside the provider's listing, so no
    name is handed out twice (a deleted server's Tailscale node lingers,
    and a node under a reused hostname gets a suffixed MagicDNS name).
    fleet/ledger.py is the file adapter, real whichever world the providers
    serve, as the journal is (cassini-2i57.16; the review's LR-06: reconcile
    kept the store with no port)."""

    def names(self, pool: str, listed: Sequence[str], count: int, now: datetime, *, reserve: bool) -> tuple[str, ...]:
        """`count` new names for servers of `pool`, `<pool>-<n>` past every
        number the pool's own `listed` names use, past the record's highest,
        and no lower than the Unix second `now` names (policy.next_names).
        With `reserve`, the record is moved past them first, under its lock,
        so a command that runs beside this one, or one that follows a create
        the provider refused, never hands them out again. Raises OSError
        when the record's directory cannot be made or read or written, and
        ValueError when a record holds no number."""
        ...


@dataclass(frozen=True)
class SourceTree:
    """A repository's branch as this machine read it for a bake
    (cassini-2i57.17): the commit at its head, and the object id at that
    commit of each path asked about that names an entry of its tree, as
    `git rev-parse <commit>:<path>` gives it. A path that names nothing is
    absent from `objects`."""

    commit: str
    objects: Mapping[str, str] = field(default_factory=dict)


class SourceUnreadable(RuntimeError):
    """The repository a bake pre-builds could not be read: unreachable, no
    such branch, or no git to read it with. The message names the
    repository."""


class SourceReader(Protocol):
    """The repository a bake pre-builds, read on this machine
    (fleet/source.py: a trees-only git mirror, cassini-2i57.17)."""

    def read(self, name: str, repo: str, branch: str, paths: tuple[str, ...]) -> SourceTree:
        """The head of `branch` in `repo` now, and the object ids of
        `paths` at it. `name` (the profile's) keys this machine's copy.
        Raises SourceUnreadable."""
        ...


class BakeAttempts(Protocol):
    """The bakes of a pool that failed, by the inputs digest they tried
    (cassini-2i57.17): what `cassini fleet bake --if-changed` holds back
    until the inputs change or a bake without it tries them again. Kept on
    the machine that bakes, where scripts/fleet-cron.sh kept the same
    record before."""

    def failed_at(self, pool: str, inputs: str) -> datetime | None:
        """When a bake of `inputs` in `pool` failed, or None."""
        ...

    def record(self, pool: str, inputs: str, at: datetime) -> None:
        """A bake of `inputs` in `pool` failed at `at`."""
        ...

    def clear(self, pool: str) -> None:
        """`pool` holds an image of its inputs now: forget its failures,
        and no other pool's."""
        ...


@dataclass(frozen=True)
class SupervisorSource:
    """cassini's own source as this machine resolved it for a bake
    (cassini-2i57.19): the checkout of main its source cache holds
    (srccache.py) and the image fingerprint of that tree -- read the same
    way a launch's own fingerprint check reads it, so an image pre-built
    from them is current for every client whose cache holds the same main,
    and stale for any other, which the launch's own check rebuilds (the
    reuse must never serve a supervisor from the wrong source)."""

    root: str
    fingerprint: str


class SupervisorReader(Protocol):
    """cassini's own source, read on this machine for a bake
    (fleet/source.py: srccache's clone of origin/main)."""

    def read(self) -> SupervisorSource:
        """The checkout and its image fingerprint now. Raises
        SourceUnreadable when the clone can be neither refreshed nor
        read."""
        ...


class SupervisorBuild(Protocol):
    """The supervisor image, built on a builder's rootless daemon from the
    source this machine's cache holds (cassini-2i57.19): the repository is
    private, so the builder cannot fetch the commit itself -- the tree is
    shipped to it over ssh and built there by the launch's own build, which
    the builder's cloud-init step then waits for and checks."""

    def build(
        self,
        host: str,
        source: SupervisorSource,
        *,
        timeout_s: float,
        check_builder: Callable[[], None] | None = None,
    ) -> str | None:
        """Ship `source`'s checkout to the builder reached as `host` (its
        ssh alias) and build cassini-supervisor on its rootless daemon,
        stamped with the source's fingerprint, waiting for the daemon up to
        `timeout_s`. `check_builder` may raise when the current builder
        cannot proceed. None when the image is built and carries the stamp;
        else why it did not."""
        ...
