"""The fleet controller: observe, stamp busy servers, decide, and act.

`reconcile()` is what `cassini fleet reconcile [--apply]` runs, and what
cron on example runs every two minutes (docs/architecture/fleet.md, "Controller").
`up()` creates servers and `kill()` deletes one by name. Each takes one
`inventory.status()` snapshot through the command's FleetContext
(fleet/context.py, cassini-2i57.5), asks fleet/policy.py what to do, and acts
only through a `ports.CloudMutator` (tests/test_import_boundaries.py): for
each server, the one that serves its own pool, from the `providers` it is
handed or the context's. Every server it deletes goes through the delete
gate (fleet/gate.py, cassini-2i57.9). Every pool is its own provider, timeouts, and
archive (cassini-9rx5.18); `up()` tries the pools in order and moves to the
next one when a pool refuses. This module reads the fleet through
inventory.py and never imports service.py, so placement can call the
scale-up path directly (the cycle that made `grow` a hook is gone).

Before a deletion it copies the server's run directories to the archive
through a `ports.Archiver` (cassini-9rx5.5): the one it is handed, or the
one the context picks for the server's pool's archive_root.
A copy that does not complete blocks the deletion; only `kill(force=True,
no_archive=True)` deletes without one. The one exception is a server past
its unreachable timeout (cassini-9rx5.16): when its copy fails, reconcile
takes a provider snapshot of its disk, which needs no network path to the
server, and deletes the server once the snapshot is ready. The snapshot
carries the fleet, pool, and server labels, and the provider's listing of
them is the only record of it: the next run finds it there, waits for it,
and never takes a second one. A snapshot still being written 3 hours after
it was taken is stuck: every run reports it and exits nonzero, and the
server still waits for it, since a deletion while it is written loses the
results it stands in for (cassini-2i57.27). A snapshot the provider fails is
retried once with a fresh one; when that fails too, the server is deleted
without its results and the outcome says so (cassini-9rx5.20). Reconcile
deletes each snapshot, failed ones included, the pool's snapshot retention
after it was taken.

Reconcile also lists each pool's images, the bakes' output. One still being
written past the longest budget any bake can have after its creation is no
bake's any more: reconcile reports it stuck, exits nonzero, and with
`apply=True` deletes it, once a listing taken just before the delete still
finds it so (policy.image_verdict, cassini-2i57.27). Being written is the
provider's own state, never inferred: an image it calls neither ready,
being written, nor failed is kept and reported. A ready or failed image is
the next bake's to prune.

The copy holds each run directory's results only, every run's whether or
not its client pulled them (archive.py, cassini-9rx5.44), and each entry
records its pool. Reconcile removes an archive entry the same retention
after its last copy: its own pool's, or for an entry that names no pool
configured, the longest among the pools that share its archive_root.

Every deletion reads its server again first, in the delete gate
(fleet/gate.py, cassini-9rx5.28, cassini-2i57.9): the pool's listing, for
labels a placement wrote since, and one probe of that machine, for a run
placed since, at a fresh clock. A copy takes minutes, and `cassini run` can
place a run on the server meanwhile; the server goes only when the second
reading still deletes it by the same rule, and the clocks that reading
restarts carry its own time, not the first reading's (cassini-9rx5.37). A
kill reads it again too, `--force --no-archive` included, and refuses a
busy-at younger than the time a placed run may take to go live. The sweep
only lists the builders a killed bake left, and reconcile deletes each
through the gate. Every label write comes before any deletion's copy, so
none lands minutes after the reading it was made from.

Every label write goes through _write_stamps() (cassini-9rx5.37,
tests/test_guards_fleet_label_writes.py): a provider replaces a server's
whole label map, so a write made from the first listing would put back a
busy-at that `cassini run` stamped since, and the next run would delete the
server under the run placed on it. The writer lists the server's pool again
and starts from the labels it carries then (a placement look lists each pool
once for all its writes, cassini-9rx5.40); each clock keeps the later of its
listed and new value (policy.later_stamp), unless the listed one is more
than ten minutes ahead of the writer's clock, and a server no longer listed
as the fleet's is left alone.

Each entry point takes `on_listed`, which inventory.status() runs between the
listing and the probe: `cassini fleet` writes the ssh aliases there, or a
server this machine never listed reads unreachable (cassini-9rx5.36).

Every mutation is a dry run unless the caller passes `apply=True`, except
`kill()`, whose caller names the target. The snapshot's own clock decides
every timeout, and a second reading's own time the timeouts it re-decides;
each entry point takes `now` so a test can set it.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from cassini.fleet import cloudinit, domain, gate, inventory, outcome, policy, sweep, transitions
from cassini.fleet import context as context_mod
from cassini.fleet.context import FleetContext, ProviderFor
from cassini.fleet.credentials import Credentials, ParameterUnreadable
from cassini.fleet.domain import (
    BUSY_AT_LABEL,
    CLAIM_LABEL,
    EPHEMERAL_VALUE,
    FLEET_LABEL,
    POOL_LABEL,
    SEEN_AT_LABEL,
    SERVER_ID_LABEL,
    SERVER_LABEL,
    CloudServer,
    FleetValue,
    Kind,
    MachineView,
    Pool,
    Selector,
    ServerRequest,
    image_facts,
    labelled,
    server_facts,
    taken_by_another,
)
from cassini.fleet.inventory import FleetStatus, Listing, SnapshotProbe
from cassini.fleet.outcome import DONE, SNAPSHOT_RETRIED, SNAPSHOTTING, Code, Outcome, Reason, describe
from cassini.fleet.ports import (
    ArchiveEntry,
    ArchiveFailed,
    Archiver,
    CloudImage,
    CloudMutator,
    CloudReader,
    ControllerObservations,
    CopyState,
    Journal,
    MachineFence,
    MachineProbe,
    RecoveredIngestion,
    RetainedRuns,
    find,
)
from cassini.fleet.ports import ReconcileBusy as ReconcileBusy
from cassini.fleet.transitions import Look as Comparison
from cassini.fleet.transitions import Seen as Seen

# What came of each mutation is an outcome.Outcome (cassini-2i57.13): DONE;
# SNAPSHOTTING, or SNAPSHOT_RETRIED after a failed snapshot, for a deletion
# waiting on the snapshot that stands in for its copy; kept, for a deletion
# the server's second reading called off (cassini-9rx5.28), which the next
# run judges afresh; blocked, for a copy that did not complete;
# deleted-unpreserved, for a deletion that went ahead without the server's
# results (cassini-9rx5.20), a failure; and failed, with describe()'s words
# for what the provider said.

# The disk snapshot reconcile takes of a server it cannot copy
# (cassini-9rx5.16) is labelled FleetValue.SNAPSHOT, its pool, and the
# server it is a disk of (domain.SERVER_LABEL, domain.SERVER_ID_LABEL).


class NotListed(outcome.Said, Exception):
    """A label write found its server no longer listed as its pool's fleet
    server, deleted or relabelled since it was read, and wrote nothing."""


class IntentRefused(outcome.Said, Exception):
    """A label write could not open its draining intent: another
    operation's is open on the server and has not passed its deadline. It
    wrote nothing."""


def _failed(exc: Exception) -> Outcome:
    """The outcome of a call that raised `exc` (outcome.failure): a write to
    a server no longer listed, or one another operation's intent holds,
    named as such."""
    if isinstance(exc, NotListed):
        return outcome.failed(describe(exc), Reason.NOT_LISTED)
    if isinstance(exc, IntentRefused):
        return outcome.failed(describe(exc), Reason.INTENT_OPEN)
    return outcome.failure(exc)


def _wall_clock() -> datetime:
    """The time now, in UTC: when a reading taken now was taken."""
    return datetime.now(timezone.utc)


def _pool_listing(provider: CloudReader, pool: Pool) -> list[CloudServer]:
    """The pool's fleet servers as the provider lists them now: what a label
    write starts from, and what a second reading before a delete reads, by
    the same selector as the snapshot's (inventory.pool_machines)."""
    return provider.list_servers(Selector.of(FleetValue.EPHEMERAL, pool.name))


def _write_stamps(
    provider: CloudMutator,
    server: CloudServer,
    pool: Pool,
    stamps: Mapping[str, str],
    now: datetime,
    listed: list[CloudServer] | None = None,
    *,
    phase: domain.Phase | None = None,
    intent: domain.IntentChange | None = None,
    seen_interval_s: float = 0,
) -> str | None:
    """Stamp `stamps` (busy-at, seen-at), the clocks of a reading at `now`,
    on `server`, and with `phase` the phase that reading observed
    (cassini.phase and cassini.phase-since, cassini-2i57.23): the one way
    the fleet writes a server's labels (cassini-9rx5.37). The phase rides
    the clocks' write, so recording it adds no call.

    The phase labels follow domain.recorded_labels() over the labels
    listed now: phase-since never moves back, so a phase another look
    recorded later stays, and nothing is written over a phase or intent
    this version cannot read. A phase written clears a `requested` intent:
    the look that records the server's first phase has listed it. `intent`
    opens the delete gate's draining intent or withdraws one
    (domain.changed_intent): another operation's is written over only past
    its deadline or under `kill --force`, and one that cannot be raises
    IntentRefused, writing nothing. Returns the other operation's draining
    intent it wrote over, else None.

    set_labels replaces every label, so the write starts from the labels
    the pool lists for the server now, not from the reading `server` came
    from, and each clock keeps the later of the listed value and the new
    one (policy.later_stamp, read at `now`): whatever a placement or another
    controller wrote since stays, unless it is unreadable, far ahead of
    `now` included (cassini-9rx5.40). `listed` is the pool's listing taken
    for this write by the caller, who writes several servers of one pool at
    once (stamp_placement); None lists it here. Only a server listed as the
    pool's fleet server is written; one that is not raises NotListed, and
    one already carrying every stamp is not written at all. Raises what the
    provider raises."""
    listed = _pool_listing(provider, pool) if listed is None else listed
    fresh = find(server.id, listed)
    if fresh is None or fresh.gone:
        raise NotListed(f"server {server.id} is no longer listed as pool {pool.name}'s, so it was left alone")
    labels = dict(fresh.labels)
    for key, value in stamps.items():
        if key == SEEN_AT_LABEL and seen_interval_s > 0:
            previous = policy.readable_stamp(labels.get(key), now)
            if previous is not None and (now - previous).total_seconds() < seen_interval_s:
                continue
        labels[key] = policy.later_stamp(labels.get(key), value, now)
    if phase is not None:
        written = domain.recorded_labels(fresh.labels, phase, now)
        labels.update(written)
        if written and domain.recorded(fresh.labels).intent is domain.phases.Intent.REQUESTED:
            labels.pop(domain.INTENT_LABEL, None)
    over = None
    if intent is not None:
        opened, refused = domain.changed_intent(labels, intent)
        if refused is not None:
            raise IntentRefused(f"server {server.id}: {refused}")
        if intent.write is not None and domain.held_by_another(domain.recorded(labels), intent.write):
            over = labels.get(domain.INTENT_LABEL)
        if opened is None:
            labels.pop(domain.INTENT_LABEL, None)
        else:
            labels[domain.INTENT_LABEL] = opened
    if labels != dict(fresh.labels):
        provider.set_labels(server.id, labels)
    return over


@dataclass(frozen=True)
class Decision:
    view: MachineView
    verdict: policy.Verdict
    # None when nothing was done (a dry run, or a machine kept with no label
    # to write); else what came of the verdict (outcome.Code).
    outcome: Outcome | None = None
    # Why a deletion that copies first did not go ahead, or on a plan is
    # already known not to: no archive root, or the last copy failed.
    blocked: str | None = None
    # Where the server's run directories were copied, when they were.
    archived: str | None = None
    # The snapshot of its disk that stands in for the copy (cassini-9rx5.16):
    # the one the listing already holds, or the one this run took.
    snapshot: CloudImage | None = None
    # What the listed snapshots say happens next (policy.snapshot_cover);
    # None when no snapshot can stand in for the copy, or none was listed.
    snapshot_step: policy.SnapshotStep | None = None
    # The server's snapshots the provider failed, oldest first.
    failed_snapshots: tuple[CloudImage, ...] = ()
    # The record of a deletion that went ahead without the server's results.
    unpreserved: str | None = None
    # Why the server's second reading, just before the delete, kept it
    # (outcome kept, cassini-9rx5.28).
    recheck: str | None = None
    # Why the clocks, or the phase, that a kept, blocked or waiting deletion
    # writes were not written: a failure beside the outcome, which stands.
    labels_error: str | None = None
    # Why the delete gate could not remove its own fence from the box: it
    # stays until it expires, and the box admits no run until then
    # (cassini-2i57.9).
    fence_left: str | None = None
    # Why the fence's state on the box could not be confirmed: its take most
    # likely made none, and its removal failed too; no fence is said to be
    # left (the thin review of cassini-2i57.9).
    fence_unconfirmed: str | None = None


@dataclass(frozen=True)
class Snapshots:
    """Every pool's disk snapshots, or every pool's images
    (cassini-2i57.27), from one listing per pool."""

    # By pool name, for each pool that could be listed.
    by_pool: Mapping[str, tuple[CloudImage, ...]] = field(default_factory=dict)
    # Why a pool's snapshots are unknown, by pool name.
    errors: Mapping[str, str] = field(default_factory=dict)


def _list_kind(fleet: FleetStatus, providers: ProviderFor, kind: FleetValue) -> Snapshots:
    """Each pool's images of `kind`, through its own provider, oldest first.
    A pool that cannot be listed does not raise; `errors` says why."""
    by_pool: dict[str, tuple[CloudImage, ...]] = {}
    errors: dict[str, str] = {}
    for pool in fleet.pools:
        try:
            images = providers(pool).list_images(Selector.of(kind, pool.name))
        except Exception as exc:  # noqa: BLE001 -- reported, never swallowed
            errors[pool.name] = describe(exc)
            continue
        by_pool[pool.name] = tuple(sorted(images, key=lambda i: policy.newest_key(i.created_at, i.id)))
    return Snapshots(by_pool, errors)


def list_snapshots(fleet: FleetStatus, providers: ProviderFor | None = None) -> Snapshots:
    """Each pool's disk snapshots, through its own provider. A pool that
    cannot be listed does not raise; `errors` says why. `providers` None
    is the context the snapshot was read through."""
    return _list_kind(fleet, providers or fleet.context.providers, FleetValue.SNAPSHOT)


def list_images(fleet: FleetStatus, providers: ProviderFor | None = None) -> Snapshots:
    """Each pool's images, the bakes' output (cassini-2i57.27), as
    list_snapshots() lists its disk snapshots."""
    return _list_kind(fleet, providers or fleet.context.providers, FleetValue.IMAGE)


def _snapshot_facts(image: CloudImage, pool: str) -> policy.SnapshotFacts:
    return image_facts(image, FleetValue.SNAPSHOT, pool)


def retention_verdict(image: CloudImage, pool: Pool, now: datetime) -> policy.Verdict:
    """Whether retention deletes the snapshot at `now`, and when it will."""
    return policy.snapshot_verdict(_snapshot_facts(image, pool.name), pool.snapshot_retention_s, now)


def snapshot_stuck_at(image: CloudImage) -> datetime | None:
    """When the disk snapshot, still being written, is stuck: 3 hours after
    it was taken (policy.snapshot_stuck_at, cassini-2i57.27). None for one
    ready or failed."""
    return policy.snapshot_stuck_at(_snapshot_facts(image, image.labels.get(POOL_LABEL) or ""))


def image_stuck_at(image: CloudImage) -> datetime | None:
    """When the image, still being written, is stuck: the longest budget
    any bake can have after its creation (policy.image_stuck_at,
    cassini-2i57.27). None for one ready or failed."""
    return policy.image_stuck_at(image_facts(image, FleetValue.IMAGE, image.labels.get(POOL_LABEL) or ""))


def stuck(stuck_at: datetime | None, now: datetime) -> bool:
    """Whether a write with that deadline is past it at `now` (policy.stuck)."""
    return policy.stuck(stuck_at, now)


def _cover(
    view: MachineView, images: tuple[CloudImage, ...], now: datetime
) -> tuple[policy.SnapshotStep | None, CloudImage | None, tuple[CloudImage, ...]]:
    """What the listed snapshots of the server since its last complete
    reading, its seen-at read at `now`, say happens next, the snapshot that
    rests on, and the failed ones (policy.snapshot_cover)."""
    server = view.machine.server
    if server is None or view.machine.pool is None:
        return None, None, ()
    by_id = {image.id: image for image in images}
    # A server never stamped seen-at reaches the snapshot path past its
    # unreachable timeout, timed from its creation (policy.decide): every
    # snapshot since then counts.
    seen = server.labels.get(SEEN_AT_LABEL) or policy.stamp_label(server.created_at)
    cover = policy.snapshot_cover([_snapshot_facts(image, view.machine.pool) for image in images], server.id, seen, now)
    found = by_id[cover.snapshot.id] if cover.snapshot is not None else None
    return cover.step, found, tuple(by_id[f.id] for f in cover.failed)


def _unpreserved(view: MachineView, failed: tuple[CloudImage, ...], copy_failed: str) -> str:
    """The loud record of a server deleted without its results."""
    server = view.machine.server
    sid = server.id if server is not None else "?"
    ids = ", ".join(image.id for image in failed)
    return (
        f"results of {view.machine.name} (server {sid}) NOT preserved: {copy_failed}; "
        f"snapshots {ids} of its disk failed, the first and its one retry"
    )


def _snapshot_labels(view: MachineView) -> dict[str, str]:
    server = view.machine.server
    return {
        FLEET_LABEL: FleetValue.SNAPSHOT.value,
        POOL_LABEL: view.machine.pool or "",
        SERVER_LABEL: view.machine.name,
        SERVER_ID_LABEL: server.id if server is not None else "",
    }


def _snapshot_description(view: MachineView, now: datetime) -> str:
    """What the snapshot says it is. Unique per server and second, since an
    AMI's name is taken from it and must be unique; never a pool's `image`,
    so no server boots from it."""
    server = view.machine.server
    sid = server.id if server is not None else "?"
    taken = now.astimezone(timezone.utc).strftime("%Y-%m-%d %H.%M.%S")
    return f"cassini fleet snapshot of {view.machine.name} (server {sid}) taken {taken} UTC"


def _no_archive(pool: Pool | None) -> str:
    return f"pool {pool.name if pool else ''} sets no archive_root, so there is nowhere to copy its results to"


def _blocked(view: MachineView, verdict: policy.Verdict, pool: Pool | None, archiver: Archiver | None) -> str | None:
    """Why a deletion that copies first cannot go ahead, as far as is known
    without copying: no archive, or the archive's record of a failed copy.
    None for one that may go with no copy (policy.Verdict.shortcut): only
    the gate's reading of its box decides that (cassini-2i57.9)."""
    if verdict.action is not policy.Action.DELETE or not verdict.archive or verdict.shortcut:
        return None
    if archiver is None:
        return _no_archive(pool)
    return archiver.last_failure(view.machine)


def _timeouts(pool: Pool | None) -> policy.Timeouts | None:
    return pool.timeouts if pool is not None else None


class _Archives:
    """Each pool's archive, made once per command: the one a caller handed
    in for every pool, or the context's for the pool's archive_root; None
    for a pool that names none."""

    def __init__(self, given: Archiver | None, ctx: FleetContext) -> None:
        self._given = given
        self._ctx = ctx
        self._made: dict[str, Archiver | None] = {}

    def __call__(self, pool: Pool | None) -> Archiver | None:
        if pool is None:
            return self._given
        if pool.name not in self._made:
            self._made[pool.name] = self._ctx.deletion_archive(pool.archive_root, self._given)
        return self._made[pool.name]


def _incomplete_look(fleet: FleetStatus) -> tuple[str, str] | None:
    """When every machine in this look read incomplete
    (policy.controller_suspect, cassini-2i57.9): how many, where each
    failed, and the first error among them, as two phrases; else None."""
    if not policy.controller_suspect([server_facts(view) for view in fleet.machines]):
        return None
    where = sorted({(v.observation.failed_at.value if v.observation.failed_at else "unsaid") for v in fleet.machines})
    first = next((v.observation.error for v in fleet.machines if v.observation.error), None)
    return f"({len(fleet.machines)}, failed: {', '.join(where)})", f"; the first error: {first}" if first else ""


def controller_suspect(fleet: FleetStatus) -> str | None:
    """Why the controller itself is suspect in this look, or None: every
    machine read incomplete (policy.controller_suspect, cassini-2i57.9).
    Says where each reading failed, the first error among them, and what
    the look holds back."""
    look = _incomplete_look(fleet)
    if look is None:
        return None
    counted, first = look
    return (
        f"every machine in this look read incomplete {counted}, so the controller itself is suspect: its "
        f"network or its probe; no server is deleted on an incomplete reading{first}"
    )


def _forced_past_a_suspect_controller(fleet: FleetStatus, name: str) -> str | None:
    """What a forced kill that deleted `name` says of a look in which every
    machine read incomplete, or None: what happened, in the past tense, and
    why it matters (the thin review of cassini-2i57.9)."""
    look = _incomplete_look(fleet)
    if look is None:
        return None
    counted, first = look
    return (
        f"deleted {name} although every machine in this look read incomplete {counted}: the controller itself "
        f"may be at fault, its network or its probe, so check it before trusting what this look read{first}"
    )


def decisions(
    fleet: FleetStatus, archiver: Archiver | None = None, snapshots: Snapshots | None = None
) -> tuple[Decision, ...]:
    """The policy's verdict on every machine in one snapshot, none applied.

    Each temporary server is judged by its own pool's timeouts. `archiver`
    is the archive every deletion would copy to; None means each pool's own,
    as the snapshot's context picks it, and a pool without an archive_root
    has none, so each of its deletions that copies first is already blocked.

    With `snapshots`, a deletion a snapshot can stand in for
    (policy.Verdict.snapshot) is not blocked by a failed copy, and carries
    what the listed snapshots of the server say happens next: the ready or
    still-written one that covers it, or the failed ones. With
    its pool's snapshots unlisted, a failed copy still blocks it: no
    snapshot is taken without knowing whether one exists.

    In a look where every machine read incomplete, the controller itself is
    suspect (controller_suspect()), and no server is deleted on an
    incomplete reading (policy.held_for_a_suspect_controller,
    cassini-2i57.9).
    """
    archives = _Archives(archiver, fleet.context)
    suspect = controller_suspect(fleet) is not None
    planned = []
    for view in fleet.machines:
        pool = fleet.pool_named(view.machine.pool)
        verdict = policy.decide(server_facts(view, fleet.launched), _timeouts(pool), fleet.observed_at)
        if suspect:
            verdict = policy.held_for_a_suspect_controller(verdict)
        blocked = _blocked(view, verdict, pool, archives(pool))
        cover: tuple[policy.SnapshotStep | None, CloudImage | None, tuple[CloudImage, ...]] = (None, None, ())
        if snapshots is not None and verdict.snapshot and pool is not None:
            images = snapshots.by_pool.get(pool.name)
            if images is not None:
                cover, blocked = _cover(view, images, fleet.observed_at), None
            elif blocked is not None:
                blocked = _unlisted_snapshots(blocked, snapshots.errors.get(pool.name))
        step, covering, failed = cover
        planned.append(
            Decision(view, verdict, blocked=blocked, snapshot=covering, snapshot_step=step, failed_snapshots=failed)
        )
    return _keep_warm(fleet, tuple(planned))


def _keep_warm(fleet: FleetStatus, planned: tuple[Decision, ...]) -> tuple[Decision, ...]:
    """Each pool's idle deletions that its min_idle_servers keeps instead
    (cassini-9rx5.22, policy.keep_warm), judged on the same snapshot."""
    kept: dict[tuple[str, str], policy.Verdict] = {}
    for pool in fleet.pools:
        mine = [(server_facts(d.view), d.verdict) for d in planned if d.view.machine.in_pool(pool.name)]
        warm = policy.keep_warm(
            mine, pool.min_idle_servers, pool.idle_timeout_s, fleet.observed_at, hourly=pool.timeouts.hourly
        )
        kept.update({(pool.name, name): verdict for name, verdict in warm.items()})
    return tuple(
        replace(d, verdict=kept[key], blocked=None)
        if (key := (d.view.machine.pool or "", d.view.machine.name)) in kept
        else d
        for d in planned
    )


def _unlisted_snapshots(blocked: str, error: str | None) -> str:
    return f"{blocked}; no snapshot taken instead, since the pool's snapshots cannot be listed: {error}"


@dataclass(frozen=True)
class SnapshotDecision:
    """The retention verdict on one listed snapshot, or reconcile's verdict
    on one of a pool's images (image_decisions(), cassini-2i57.27)."""

    pool: Pool
    image: CloudImage
    verdict: policy.Verdict
    # None when nothing was done; DONE; kept for an image read again just
    # before its delete and no longer deleted by it; or failed: the provider
    # refused, or the second reading failed.
    outcome: Outcome | None = None
    # Still being written past its deadline (cassini-2i57.27): reported on
    # every look, and the command exits nonzero. A snapshot's server is
    # kept; an image is deleted by its verdict.
    stuck: bool = False


def snapshot_decisions(fleet: FleetStatus, snapshots: Snapshots) -> tuple[SnapshotDecision, ...]:
    """Each listed snapshot's retention verdict, by its pool's retention,
    and whether it is stuck in writing."""
    now = fleet.observed_at
    judged = []
    for pool in fleet.pools:
        for image in snapshots.by_pool.get(pool.name, ()):
            late = stuck(snapshot_stuck_at(image), now)
            judged.append(SnapshotDecision(pool, image, retention_verdict(image, pool, now), stuck=late))
    return tuple(judged)


def image_verdict(image: CloudImage, pool: Pool, now: datetime) -> policy.Verdict:
    """Whether reconcile deletes one of the pool's images at `now`: only one
    stuck in writing (policy.image_verdict, cassini-2i57.27)."""
    return policy.image_verdict(image_facts(image, FleetValue.IMAGE, pool.name), now)


def image_decisions(fleet: FleetStatus, images: Snapshots) -> tuple[SnapshotDecision, ...]:
    """Each listed image's verdict, and whether it is stuck in writing
    (cassini-2i57.27)."""
    now = fleet.observed_at
    judged = []
    for pool in fleet.pools:
        for image in images.by_pool.get(pool.name, ()):
            late = policy.stuck_image(image_facts(image, FleetValue.IMAGE, pool.name), now)
            judged.append(SnapshotDecision(pool, image, image_verdict(image, pool, now), stuck=late))
    return tuple(judged)


def _unlisted(fleet: FleetStatus) -> str | None:
    """Every pool the snapshot could not list, and why, in one line."""
    return "; ".join(f"pool {name} not listed: {error}" for name, error in fleet.pool_errors.items()) or None


@dataclass(frozen=True)
class ArchiveDecision:
    """One archive entry's retention verdict (cassini-9rx5.44)."""

    entry: ArchiveEntry
    # The pool whose snapshot_retention_days keep it: the one the entry
    # names, or, when it names none configured, the longest-kept of the
    # pools that share its archive_root.
    pool: Pool
    verdict: policy.Verdict
    # None on a dry run or a kept entry; DONE; kept when it was copied to
    # again after it was listed; or failed: why it could not be removed.
    outcome: Outcome | None = None
    # The archive that listed it, and removes it.
    archiver: Archiver | None = field(default=None, repr=False, compare=False)
    # Whether this look lists the entry's server: while it does, a later
    # copy of the server can still complete an incomplete entry.
    listed: bool = False

    @property
    def incomplete(self) -> bool:
        """Its last copy recorded neither completion nor failure
        (cassini-2i57.26): still running, or stopped midway."""
        return self.entry.copy is CopyState.INCOMPLETE

    @property
    def stranded(self) -> bool:
        """Incomplete, and its server is not listed: no copy will run to
        complete it. Retention keeps it, reconcile reports it and exits 1,
        and an operator decides (the review of efee8c1)."""
        return self.incomplete and not self.listed


@dataclass(frozen=True)
class ArchiveRetention:
    """Every archive entry's retention verdict, from one listing per root."""

    decisions: tuple[ArchiveDecision, ...] = ()
    # Why an archive root could not be listed, by root.
    errors: Mapping[str, str] = field(default_factory=dict)


def archive_verdict(entry: ArchiveEntry, pool: Pool, now: datetime, *, named: bool) -> policy.Verdict:
    """Whether reconcile removes one archive entry at `now`: once `pool`'s
    snapshot retention has passed since the entry's last copy. `named`: the
    entry names `pool` itself.

    Retention counts only a copy whose end is on record (cassini-2i57.26):
    an entry whose last copy recorded neither its completion nor its failure
    is kept, never due. That copy is still running, or it stopped midway and
    holds part of the results; the server's next copy, if one comes, copies
    again in full and completes it."""
    if entry.copy is CopyState.INCOMPLETE:
        return policy.Verdict(
            policy.Action.KEEP,
            policy.Rule.ARCHIVE_RETENTION,
            f"its last copy, started {policy.at(entry.copied_at)}, recorded no completion and no failure, and "
            "its server is not listed, so no copy can complete it; kept for an operator to decide, as retention "
            "counts only a copy that ended",
            None,
        )
    due = entry.copied_at + timedelta(seconds=pool.snapshot_retention_s)
    retention = f"the {policy.span(pool.snapshot_retention_s)} retention of pool {pool.name}"
    if named:
        copied = f"copied {policy.at(entry.copied_at)}"
    else:
        names = f"names pool {entry.pool}, not configured" if entry.pool else "names no pool"
        copied = f"{names}, last changed {policy.at(entry.copied_at)}, kept for the longest retention on its root"
    if now >= due:
        return policy.Verdict(policy.Action.DELETE, policy.Rule.ARCHIVE_RETENTION, f"{copied}; past {retention}", due)
    return policy.Verdict(
        policy.Action.KEEP, policy.Rule.ARCHIVE_RETENTION, f"{copied}; removed {policy.at(due)} by {retention}", due
    )


def _archive_roots(fleet: FleetStatus) -> dict[str, list[Pool]]:
    """The pools that share each archive root, in the order they are listed."""
    roots: dict[str, list[Pool]] = {}
    if fleet.context.config.results_archive_root is not None:
        roots[str(Path(fleet.context.config.results_archive_root).expanduser())] = list(fleet.pools)
    for pool in fleet.pools:
        if pool.archive_root is not None:
            roots.setdefault(str(Path(pool.archive_root).expanduser()), []).append(pool)
    return roots


def archive_retention(fleet: FleetStatus, archiver: Archiver | None = None) -> ArchiveRetention:
    """Each archive entry's retention verdict, at the snapshot's time.

    `archiver` is the archive every pool copies to; None means each root's
    own, as the snapshot's context picks it. An entry is kept for the retention of the pool
    it names. One that names no configured pool, an entry copied before
    entries named their pool above all, is kept for the longest retention
    among the pools that share its root, so no pool's results go sooner
    than that pool asks.
    """
    roots = {"archive": list(fleet.pools)} if archiver is not None else _archive_roots(fleet)
    judged = []
    errors = {}
    for root, pools in roots.items():
        if not pools:
            continue
        store = archiver if archiver is not None else fleet.context.archiver(root)
        # The entries of servers the snapshot still lists. Their entry stays
        # while the server does: a `cassini fleet kill` or a delete may be
        # copying into it again right now, outside this command's lock, and
        # removing it under that copy could leave the server's results
        # nowhere (cassini-9rx5.44 review). The archiver names the entry
        # itself (ports.Archiver.entry_name, cassini-2i57.16): the layout is
        # the adapter's promise, not this module's to compute, so retention
        # never matches a live server's results by the wrong name.
        alive = {store.entry_name(view.machine) for view in fleet.machines if view.machine.server}
        try:
            listed = store.entries()
        except Exception as exc:  # noqa: BLE001 -- reported per root, never swallowed
            errors[root] = describe(exc)
            continue
        longest = max(pools, key=lambda pool: pool.snapshot_retention_s)
        for entry in listed:
            named = fleet.pool_named(entry.pool) if entry.pool else None
            pool = named or longest
            if entry.name in alive or entry.server_entry in alive:
                verdict = policy.Verdict(
                    policy.Action.KEEP,
                    policy.Rule.ARCHIVE_RETENTION,
                    "its server is still listed; kept while it is",
                    None,
                )
            else:
                try:
                    verdict = (
                        policy.Verdict(
                            policy.Action.KEEP,
                            policy.Rule.ARCHIVE_RETENTION,
                            f"results kept by global last-{fleet.context.config.archive_keep_runs}-runs retention",
                            None,
                        )
                        if fleet.context.config.archive_keep_runs is not None
                        else archive_verdict(entry, pool, fleet.observed_at, named=named is not None)
                    )
                except (OverflowError, ValueError) as exc:
                    # A copy time no clock can add a retention to: keep the
                    # entry and say so, rather than stop every reconcile.
                    verdict = policy.Verdict(
                        policy.Action.KEEP,
                        policy.Rule.ARCHIVE_RETENTION,
                        f"its copy time cannot be read ({exc}); kept",
                        None,
                    )
            judged.append(
                ArchiveDecision(
                    entry, pool, verdict, archiver=store, listed=entry.name in alive or entry.server_entry in alive
                )
            )
    return ArchiveRetention(tuple(judged), errors)


def _prune(judgment: ArchiveDecision) -> ArchiveDecision:
    """Remove one archive entry past its retention, unless it was copied to
    again since it was listed."""
    if judgment.verdict.action is not policy.Action.DELETE or judgment.archiver is None:
        return judgment
    try:
        removed = judgment.archiver.remove(judgment.entry)
    except Exception as exc:  # noqa: BLE001 -- reported per entry, never swallowed
        return replace(judgment, outcome=_failed(exc))
    return replace(judgment, outcome=DONE if removed else outcome.kept("copied to again since it was listed"))


class _Providers:
    """Each pool's provider, built once per command and only when used."""

    def __init__(self, providers: ProviderFor) -> None:
        self._for = providers
        self._made: dict[str, CloudMutator] = {}

    def __call__(self, pool: Pool) -> CloudMutator:
        if pool.name not in self._made:
            self._made[pool.name] = self._for(pool)
        return self._made[pool.name]


@dataclass(frozen=True)
class Reconciled:
    fleet: FleetStatus
    applied: bool
    decisions: tuple[Decision, ...]
    # Which pools nothing was decided for, and why: they could not be listed.
    error: str | None = None
    # Every listed snapshot's retention verdict, and why a pool's snapshots
    # could not be listed.
    snapshots: tuple[SnapshotDecision, ...] = ()
    snapshot_errors: Mapping[str, str] = field(default_factory=dict)
    # The builders a killed bake left behind (cassini-9rx5.23).
    builders: sweep.Swept = field(default_factory=sweep.Swept)
    # Every archive entry's retention verdict, and why an archive root
    # could not be listed, by root (cassini-9rx5.44).
    archive: tuple[ArchiveDecision, ...] = ()
    archive_errors: Mapping[str, str] = field(default_factory=dict)
    # Every pool's images, each with reconcile's verdict, and why a pool's
    # images could not be listed (cassini-2i57.27).
    images: tuple[SnapshotDecision, ...] = ()
    image_errors: Mapping[str, str] = field(default_factory=dict)
    # Why the controller itself is suspect: every machine in the look read
    # incomplete (controller_suspect(), cassini-2i57.9). A refusal: the
    # command exits 2 (exits.REFUSED), which cron logs.
    suspect: str | None = None
    # This look's comparison of each server's recorded phase with the
    # observed one: its steps, anomalies and journal lines (cassini-2i57.23).
    look: Comparison | None = None
    # Why the journal could not be read or written. A failure: what the
    # look observed is not on record.
    journal_error: str | None = None
    run_retention: RetainedRuns | None = None
    ingested: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    ingestion_errors: Mapping[str, str] = field(default_factory=dict)
    controller_observation_errors: Mapping[str, str] = field(default_factory=dict)
    ingestion_recovery: RecoveredIngestion | None = None
    pricing_errors: tuple[str, ...] = ()

    @property
    def failed(self) -> bool:
        return (
            self.error is not None
            or self.journal_error is not None
            # A deadline passed without its exit (the page's `stuck`).
            or (self.look is not None and self.look.stuck)
            or bool(self.snapshot_errors)
            or bool(self.image_errors)
            or bool(self.builders.errors)
            or bool(self.archive_errors)
            or bool(self.ingestion_errors)
            or bool(self.controller_observation_errors)
            or any(o is not None and o.failed for o in self.outcomes)
            or any(d.labels_error is not None for d in self.decisions)
            # An incomplete copy whose server is gone: nothing will complete
            # it, so an operator must look (the review of efee8c1).
            or any(a.stranded for a in self.archive)
            # A write past its deadline is an anomaly every look reports
            # with a nonzero exit, whether or not this run's delete cleared it.
            or any(s.stuck for s in (*self.snapshots, *self.images))
        )

    @property
    def refused(self) -> bool:
        """It refused to delete on an incomplete reading: every machine read
        incomplete, so the controller itself is suspect (exits.REFUSED)."""
        return self.suspect is not None

    @property
    def deleted(self) -> frozenset[str]:
        """The ids of the servers this run deleted, with or without their
        results."""
        return frozenset(
            d.view.machine.server.id
            for d in self.decisions
            if d.view.machine.server is not None
            and d.verdict.action is policy.Action.DELETE
            and d.outcome is not None
            and d.outcome.code in (Code.DONE, Code.UNPRESERVED)
        ) | frozenset(
            builder.server.id
            for builder in self.builders.builders
            if builder.outcome is not None and builder.outcome.code is Code.DONE
        )

    @property
    def outcomes(self) -> tuple[Outcome | None, ...]:
        """What came of every mutation this run made or planned."""
        return (
            *(d.outcome for d in self.decisions),
            *(s.outcome for s in self.snapshots),
            *(i.outcome for i in self.images),
            *(b.outcome for b in self.builders.builders),
            *(a.outcome for a in self.archive),
        )


def _stamps(verdict: policy.Verdict, now: datetime) -> dict[str, str]:
    """The clock labels a verdict restarts at `now`, written in one call."""
    stamps = {}
    if verdict.action is policy.Action.MARK_BUSY:
        stamps[BUSY_AT_LABEL] = policy.stamp_label(now)
    if verdict.mark_seen:
        stamps[SEEN_AT_LABEL] = policy.stamp_label(now)
    return stamps


def _copy(archiver: Archiver, view: MachineView, now: datetime) -> tuple[str | None, str | None]:
    """Copy the server's run directories: (where they landed, None), or
    (None, why the copy did not complete)."""
    try:
        return archiver.archive(view.machine, now), None
    except ArchiveFailed as exc:
        return None, f"archive failed: {exc}"
    except Exception as exc:  # noqa: BLE001 -- a copy that raised did not complete
        return None, f"archive failed: {describe(exc)}"


def _gated(decision: Decision, said: gate.Outcome) -> tuple[Decision, dict[str, str], datetime | None]:
    """The decision a delete gate's outcome makes of `decision`
    (cassini-2i57.9), the labels a kept server's fresh reading restarts,
    and that reading's own time, which they are stamped at
    (cassini-9rx5.37). A keep the gate made without a fresh verdict, a
    fence it could not take above all, writes no label."""
    if isinstance(said, gate.Deleted):
        return replace(decision, outcome=DONE), {}, None
    if isinstance(said, gate.Failed):
        return replace(decision, outcome=outcome.failed(said.why)), {}, None
    kept = replace(
        decision,
        view=said.view or decision.view,
        # The gate's own reason for this keep (cassini-2i57.50).
        outcome=outcome.kept(said.why, said.reason),
        recheck=said.why,
    )
    if said.verdict is None or said.at is None:
        return kept, {}, None
    return kept, _stamps(said.verdict, said.at), said.at


def _journalled(journal: Journal, lines: list[dict[str, Any]], errors: list[str]) -> None:
    """Append `lines`; a journal that cannot be written is said in `errors`."""
    try:
        journal.append(lines)
    except OSError as exc:
        errors.append(f"the journal could not be written, so an operation's intent or result is not on record: {exc}")


class _Marks:
    """gate.Marks over one server (cassini-2i57.23): its draining intent
    through _write_stamps(), with the phase this look records riding the
    intent's write, and its intent and result lines through the command's
    journal, each said in `errors` when it cannot be written. `over` names
    the op of another operation's draining intent this command's look found
    past its deadline (transitions.Look.over); `force`, an operator's
    `kill --force`, writes over any other operation's. `held` says why
    another operation's intent that cannot be written over keeps the
    server, as this caller knows it: reconcile judged its deadline, and a
    kill reads no journal. `overwrote` is the intent written over, if any."""

    def __init__(
        self,
        provider: Callable[[], CloudMutator],
        view: MachineView,
        pool: Pool,
        now: datetime,
        journal: Journal,
        *,
        writer: str,
        rule: str,
        errors: list[str],
        held: str,
        phase: domain.Phase | None = None,
        over: frozenset[str] = frozenset(),
        force: bool = False,
    ) -> None:
        self._provider, self._view, self._pool, self._now, self._journal = provider, view, pool, now, journal
        self._writer, self._rule, self._errors, self._phase, self._over = writer, rule, errors, phase, over
        self._held, self._force = held, force
        self.overwrote: str | None = None

    def _line(self, op: str, event: str, **fields: Any) -> None:
        server = self._view.machine.server
        ids = transitions.server_ids(self._view.machine.name, server.id if server is not None else None, self._pool)
        line = transitions.line(op, self._writer, event, transitions.SERVER, ids, verb=transitions.DELETE, **fields)
        _journalled(self._journal, [{**line, "rule": self._rule}], self._errors)

    def intent(self, op: str, *, fenced: bool) -> gate.Unrecorded | None:
        server = self._view.machine.server
        if server is None:
            return gate.Unrecorded(f"{self._view.machine.name} has no provider record", Reason.NOT_LISTED)
        change = domain.IntentChange(write=op, over=self._over, fenced=fenced, force=self._force)
        try:
            over = _write_stamps(self._provider(), server, self._pool, {}, self._now, phase=self._phase, intent=change)
        except IntentRefused as exc:
            return gate.Unrecorded(f"{exc}: {self._held}", Reason.INTENT_OPEN)
        except Exception as exc:  # noqa: BLE001 -- the gate keeps the server and says why
            # A server no longer listed is not-listed; any other, the
            # write's own failure (_failed).
            return gate.Unrecorded(describe(exc), _failed(exc).reason or Reason.PROVIDER_ERROR)
        self.overwrote = over
        recorded = domain.recorded(server.labels)
        reading: dict[str, Any] = {"fenced": fenced, "over": over}
        if domain.INTENT_LABEL in recorded.unreadable:
            # Nothing is written over it: this line alone records the intent.
            reading["label"] = f"not written over {server.labels.get(domain.INTENT_LABEL)!r}, which is unreadable"
        self._line(
            op,
            transitions.INTENT,
            **{
                "from": recorded.phase.value if recorded.phase is not None else None,
                "intent": domain.phases.Intent.DRAINING.value,
                "reading": reading,
            },
        )
        return None

    def result(self, op: str, outcome: domain.phases.Outcome, why: str | None = None, *, withdraw: bool) -> None:
        reading: dict[str, Any] = {"why": why}
        intent: str | None = domain.phases.Intent.DRAINING.value
        server = self._view.machine.server
        if withdraw and server is not None:
            change = domain.IntentChange(withdraw=op)
            try:
                _write_stamps(self._provider(), server, self._pool, {}, self._now, intent=change)
                intent = None
            except Exception as exc:  # noqa: BLE001 -- on record: the next look finds the intent open
                reading["withdraw_failed"] = describe(exc)
        self._line(op, transitions.RESULT, intent=intent, outcome=outcome.value, reading=reading)


def _labelled(
    decision: Decision,
    provider: Callable[[], CloudMutator],
    pool: Pool,
    stamps: dict[str, str],
    now: datetime | None,
    phase: domain.Phase | None = None,
) -> Decision:
    """`decision` once its server carries `stamps`, the clocks of a reading
    at `now`, and the phase this look records (_write_stamps()), or with the
    outcome saying why the write failed. Only on a write the gate's keep
    makes: a keep that wrote nothing, a fence another operation holds above
    all, records nothing either."""
    server = decision.view.machine.server
    if server is None or (not stamps and phase is None) or now is None:
        return decision
    try:
        _write_stamps(provider(), server, pool, stamps, now, phase=phase)
    except Exception as exc:  # noqa: BLE001 -- reported per server, never swallowed
        return replace(decision, labels_error=f"labels not written: {describe(exc)}")
    return decision


def _act(
    decision: Decision,
    provider: Callable[[], CloudMutator],
    archiver: Archiver | None,
    pool: Pool,
    now: datetime,
    snapshots: Snapshots | None,
    probe: MachineProbe,
    fence: MachineFence,
    clock: gate.Clock,
    phase: domain.Phase | None = None,
    marks: gate.Marks | None = None,
    stale: str | None = None,
) -> Decision:
    """Carry out one verdict on a server of `pool`. `provider` builds that
    pool's provider, and is called only when there is something to do.
    `phase` is the phase this look records on the server, None for none
    (transitions.Look.records, cassini-2i57.23): it rides the clocks' label
    write, and for a deletion the intent's write, a keep's or a block's, so
    a fence another operation holds records nothing.

    `marks` records a deletion's draining intent and its journal lines
    (gate.Marks); `stale` is the op of a draining intent this look found
    past its deadline, which a verdict that keeps the server reverts
    (gate.revert), and which a deletion's gate writes over.

    A deletion goes through the delete gate (gate.deletion, cassini-2i57.9):
    on a machine read completely, the gate fences it (`fence`) before the
    copy, reads it again, and at its last step reads its box under the
    fence; it reads the server again through `probe` at `clock()`, the wall
    clock by default, and keeps it unless that reading deletes it too. A
    deletion that copies first goes ahead once the copy completes. One a
    snapshot can stand in for goes ahead without a copy once the snapshot
    covering the server is ready, and waits while it is being written: past
    3 hours the snapshot is reported stuck (snapshot_decisions()), and the
    server still waits (cassini-2i57.27). Otherwise it copies, and when the
    copy fails: with no snapshot yet, it takes one; with one failed, it
    takes one fresh snapshot; with the retry failed too, it deletes the
    server anyway and records that its results were not preserved
    (cassini-9rx5.20).

    A deletion that does not go ahead still stamps the seen-at its verdict
    carries (cassini-9rx5.28): the reading was complete. Every label goes on
    through _write_stamps().
    """
    server = decision.view.machine.server
    verdict = decision.verdict
    stamps = _stamps(verdict, now)
    if server is not None and verdict.action is not policy.Action.DELETE and stale is not None and marks is not None:
        # The gate decided again from this look's reading, and keeps it.
        gate.revert(marks, stale, f"decided again, it is kept: {verdict.reason}")
    if server is None or (verdict.action is not policy.Action.DELETE and not stamps and phase is None):
        return decision
    if verdict.action is not policy.Action.DELETE:
        try:
            _write_stamps(provider(), server, pool, stamps, now, phase=phase)
        except Exception as exc:  # noqa: BLE001 -- reported per server, never swallowed
            return replace(decision, outcome=_failed(exc))
        return replace(decision, outcome=DONE)
    if verdict.archive and decision.snapshot_step is policy.SnapshotStep.WAIT:
        return _labelled(replace(decision, outcome=SNAPSHOTTING, blocked=None), provider, pool, {}, now, phase)
    try:
        mutator = provider()
    except Exception as exc:  # noqa: BLE001 -- reported per server, never swallowed
        return replace(decision, outcome=_failed(exc))
    with gate.deletion(decision.view, pool, mutator, probe, fence, clock, rule=verdict.rule, marks=marks) as deleting:
        early = deleting.begin()
        if early is not None:
            kept, restamps, read_at = _gated(decision, early)
            done = _labelled(kept, provider, pool, restamps, read_at, phase)
        else:
            done = _preserve_then_delete(decision, deleting, provider, archiver, pool, now, snapshots, stamps, phase)
    # Leaving the gate removed its own fence, or said why it could not.
    if deleting.unfenced is None and deleting.unconfirmed is None:
        return done
    return replace(done, fence_left=deleting.unfenced, fence_unconfirmed=deleting.unconfirmed)


def _preserve_then_delete(
    decision: Decision,
    deleting: gate.Deletion,
    provider: Callable[[], CloudMutator],
    archiver: Archiver | None,
    pool: Pool,
    now: datetime,
    snapshots: Snapshots | None,
    stamps: dict[str, str],
    phase: domain.Phase | None = None,
) -> Decision:
    """The rest of _act()'s deletion, once the gate has fenced and read the
    server: its copy, or the snapshot that stands in for it, then the gate's
    last step and call (deleting.finish()).

    The provisioning rule's deletion skips both only when the gate reads the
    machine's box and finds it holding nothing (policy.Verdict.shortcut,
    the page's no-copy case 2, cassini-2i57.9): a box that holds a slot or
    a run directory, or that cannot be read, has the server copied, or
    snapshotted, first."""
    verdict = decision.verdict
    archived = None
    snapshot = decision.snapshot
    step = decision.snapshot_step
    unpreserved = None
    vacant = verdict.shortcut and step is not policy.SnapshotStep.USE and deleting.vacancy() is None
    if verdict.archive and step is not policy.SnapshotStep.USE and not vacant:
        if archiver is None:
            blocked: str | None = _no_archive(pool)
        else:
            archived, blocked = _copy(archiver, decision.view, now)
        if blocked is not None and verdict.snapshot and snapshots is not None:
            if step is policy.SnapshotStep.GIVE_UP:
                unpreserved, blocked = _unpreserved(decision.view, decision.failed_snapshots, blocked), None
            else:
                snapshot, blocked = _take_snapshot(decision.view, provider, blocked, snapshots, pool, now)
                if snapshot is not None and not snapshot.ready:
                    waiting = SNAPSHOT_RETRIED if step is policy.SnapshotStep.RETRY else SNAPSHOTTING
                    waited = replace(decision, outcome=waiting, blocked=None, snapshot=snapshot)
                    # Its draining intent stays while the snapshot is written.
                    deleting.waits()
                    return _labelled(waited, provider, pool, {}, now, phase)
        if blocked is not None:
            deleting.blocked(blocked)
            blocked_now = replace(decision, outcome=outcome.blocked(blocked), blocked=blocked)
            return _labelled(blocked_now, provider, pool, stamps, now, phase)
    done = replace(decision, blocked=None, archived=archived, snapshot=snapshot)
    gone, restamps, read_at = _gated(done, deleting.finish())
    if gone.outcome != DONE:
        return _labelled(gone, provider, pool, restamps, read_at, phase)
    gone_with = DONE if unpreserved is None else outcome.unpreserved(unpreserved)
    return replace(done, outcome=gone_with, unpreserved=unpreserved)


def _take_snapshot(
    view: MachineView,
    provider: Callable[[], CloudMutator],
    copy_failed: str,
    snapshots: Snapshots,
    pool: Pool,
    now: datetime,
) -> tuple[CloudImage | None, str | None]:
    """Snapshot the disk of a server whose copy failed: (the snapshot,
    None), or (None, why the server stays). Only when the pool's snapshots
    were listed, so the fleet knows none covers the server already."""
    server = view.machine.server
    if server is None:
        return None, copy_failed
    if pool.name not in snapshots.by_pool:
        return None, _unlisted_snapshots(copy_failed, snapshots.errors.get(pool.name))
    try:
        image = provider().snapshot_server(server.id, _snapshot_description(view, now), _snapshot_labels(view))
    except Exception as exc:  # noqa: BLE001 -- reported per server, never swallowed
        return None, f"{copy_failed}; snapshot failed: {describe(exc)}"
    return image, None


def _retain_runs(
    ctx: FleetContext, fleet: FleetStatus, retention: ArchiveRetention, *, apply: bool
) -> tuple[RetainedRuns | None, dict[str, str]]:
    retained = None
    errors = dict(retention.errors)
    if ctx.config.archive_keep_runs is not None:
        roots = tuple(Path(root) for root in _archive_roots(fleet))
        alive = frozenset(a.entry.name for a in retention.decisions if a.listed)
        try:
            retained = ctx.run_retention.retain(roots, ctx.config.archive_keep_runs, apply=apply, alive=alive)
        except (ArchiveFailed, OSError, ValueError) as exc:
            errors["run retention"] = describe(exc)
    return retained, errors


def reconcile(
    *,
    apply: bool = False,
    probe: MachineProbe | None = None,
    providers: ProviderFor | None = None,
    archiver: Archiver | None = None,
    now: datetime | None = None,
    on_listed: Callable[[Listing], None] | None = None,
    context: FleetContext | None = None,
) -> Reconciled:
    """Observe every machine once and carry out the policy's verdicts, each
    server through its own pool's provider. `on_listed` is
    inventory.status()'s; `context` the command's (one is built when None),
    whose probe and providers `probe` and `providers` replace.
    Each second reading before a delete is taken at `now` when that is
    given, else at the time it is taken (cassini-9rx5.37).

    When a pool cannot be listed, the fleet does not know which of its
    servers exist, so nothing is decided for them and `error` says why; the
    pools that were listed are acted on all the same, since each verdict
    rests on its own server's reading alone. A deletion that copies first
    goes ahead only once the copy has completed, or, for a server past its
    unreachable timeout, once a ready snapshot of its disk stands in for
    it. Each pool's snapshots past its retention are deleted, and so are the
    images stuck in writing (image_decisions()), the builders a killed bake
    left (sweep.py) and, last, the archive entries past their pool's
    retention (archive_retention()). A snapshot or an image stuck in writing
    fails the command, on a dry run too (cassini-2i57.27).

    Every verdict that only writes labels is carried out before any
    deletion copies, and each deletion reads its server again just before
    it (the delete gate, gate.read_again()): a copy takes minutes, and neither a label written
    from the first reading nor a deletion decided on it may come that late.
    """
    ctx = context_mod.resolve(context, probe=probe, providers=providers)
    with ExitStack() as locks:
        lock_error = None
        if apply:
            try:
                locks.enter_context(ctx.journal.reconciling())
            except OSError as exc:
                # Without the lock we may only plan. Keep the usual report
                # and its provider/journal errors, rather than masking them
                # with a traceback or treating an I/O failure as contention.
                lock_error = f"the journal's reconcile lock could not be taken; nothing applied: {exc}"
        done = _reconcile(ctx, apply=apply and lock_error is None, archiver=archiver, now=now, on_listed=on_listed)
        if lock_error is not None:
            done = replace(done, journal_error="; ".join(e for e in (lock_error, done.journal_error) if e))
        return done


def _renew_control_observations(
    fleet: FleetStatus, providers: ProviderFor, control_observations: ControllerObservations
) -> dict[str, str]:
    """Publish complete observations before any potentially long copy/wait.

    Placement and status readers never call this. Each short publication
    shares coordination with the provider-only expiry gate, not with copies.
    """
    if fleet.context.remote_controller:
        return {}  # Client recovery configurations do not own controller clocks.
    errors = {}
    for view in fleet.machines:
        machine = view.machine
        server = machine.server
        pool = fleet.pool_named(machine.pool)
        if server is None or pool is None or not view.observation.complete:
            continue
        try:
            with control_observations.hold(pool, server) as observation:
                fresh = find(server.id, _pool_listing(providers(pool), pool))
                if (
                    fresh is None
                    or fresh.gone
                    or fresh.created_at != server.created_at
                    or not domain.labelled(fresh.labels, FleetValue.EPHEMERAL, pool.name)
                ):
                    raise NotListed(
                        f"{server.name}: provider identity changed before controller observation publication"
                    )
                observation.renew(fleet.observed_at)
        except Exception as exc:  # noqa: BLE001 -- a failed renewal never fakes a complete observation
            errors[machine.name] = describe(exc)

    return errors


def _reconcile(
    ctx: FleetContext,
    *,
    apply: bool,
    archiver: Archiver | None,
    now: datetime | None,
    on_listed: Callable[[Listing], None] | None,
) -> Reconciled:
    """Plan, and with apply act under the journal's reconcile lock.

    The public entry point holds it from before inventory through the last
    archive prune, including empty-fleet returns and exceptions.
    """
    fleet = inventory.status(ctx, now=now, on_listed=on_listed)
    built = _Providers(ctx.providers)
    control_errors = _renew_control_observations(fleet, built, ctx.control_observations) if apply else {}
    snapshots = list_snapshots(fleet, built)
    planned = decisions(fleet, archiver, snapshots)
    judged = snapshot_decisions(fleet, snapshots)
    images = list_images(fleet, built)
    pictured = image_decisions(fleet, images)
    error = _unlisted(fleet)
    builders = sweep.sweep(fleet.pools, built, fleet.observed_at, skip=fleet.pool_errors)
    # Listed before any copy: an entry copied to during this run is then
    # newer than its listing, and remove() keeps it.
    retention = archive_retention(fleet, archiver)
    # Steps 2 to 4 of the page's one look: compare, then journal what changed.
    compared, journal_error = look(fleet, built, writer=transitions.CONTROLLER)
    if not apply or (not fleet.pools and ctx.config.results_archive_root is None):
        retained, archive_errors = _retain_runs(ctx, fleet, retention, apply=False)
        return Reconciled(
            fleet,
            apply,
            planned,
            error,
            judged,
            snapshots.errors,
            builders,
            retention.decisions,
            archive_errors,
            images=pictured,
            image_errors=images.errors,
            suspect=controller_suspect(fleet),
            look=compared,
            journal_error=journal_error,
            run_retention=retained,
            controller_observation_errors=control_errors,
        )
    try:
        ctx.journal.append(compared.lines)
    except OSError as exc:
        journal_error = f"the journal could not be written, so this look's changes are not on record: {exc}"
    from cassini.fleet import billing_service

    listed_images = tuple(
        (pool, image)
        for listed in (snapshots, images)
        for name, entries in listed.by_pool.items()
        for pool in fleet.pools
        if pool.name == name
        for image in entries
    )
    # Past its size or age bound the journal starts its next file with this
    # look's carried lines of every open server (cassini-2i57.36).
    journal_error = journal_error or ctx.journal.rotate(compared.carry)
    archives = _Archives(archiver, ctx)
    # The gate's clock: `now` given is the snapshot's own time, fleet.observed_at.
    clock: gate.Clock = _wall_clock if now is None else lambda: fleet.observed_at
    acted = list(planned)
    unjournalled: list[str] = []
    ingested: dict[str, tuple[str, ...]] = {}
    ingestion_errors: dict[str, str] = {}
    ingestion_started = False
    ingestion_recovery = None
    # The label writes first, in the seconds after the reading; then the
    # deletions, each of which may copy for minutes.
    for i in sorted(range(len(planned)), key=lambda i: planned[i].verdict.action is policy.Action.DELETE):
        decision = planned[i]
        if decision.verdict.action is policy.Action.DELETE and not ingestion_started:
            ingested, ingestion_errors, ingestion_recovery = _ingest_completed(fleet)
            ingestion_started = True
        pool = fleet.pool_named(decision.view.machine.pool)
        server = decision.view.machine.server
        if pool is None or server is None:
            # A permanent machine: there is nothing the fleet does to one.
            continue
        over = compared.over(server.id)
        phase = compared.records(server.id)
        marks = _Marks(
            partial(built, pool),
            decision.view,
            pool,
            fleet.observed_at,
            ctx.journal,
            writer=transitions.CONTROLLER,
            rule=decision.verdict.rule.value,
            errors=unjournalled,
            held="this look found it not past its deadline",
            phase=phase,
            over=over,
        )
        held = domain.recorded(server.labels).op
        acted[i] = _act(
            decision,
            partial(built, pool),
            archives(pool),
            pool,
            fleet.observed_at,
            snapshots,
            ctx.probe,
            ctx.fence,
            clock,
            phase,
            marks,
            held if held in over else None,
        )
    if unjournalled and journal_error is None:
        journal_error = unjournalled[0]
    if not ingestion_started:
        ingested, ingestion_errors, ingestion_recovery = _ingest_completed(fleet)
    builders = _sweep_through_the_gate(
        builders, fleet, built, clock, on_deleted=partial(billing_service.remember_builder_deletion, ctx)
    )
    swept = tuple(_retire(judgment, built) for judgment in judged)
    retired = tuple(_retire_image(judgment, built, clock) for judgment in pictured)
    pruned = tuple(_prune(judgment) for judgment in retention.decisions)
    retained, archive_errors = _retain_runs(ctx, fleet, retention, apply=True)
    # Publish observations and finish all cleanup before bounded pricing.
    pricing_errors = billing_service.settle(ctx, fleet, listed_images)
    return Reconciled(
        fleet,
        True,
        tuple(acted),
        error,
        swept,
        snapshots.errors,
        builders,
        pruned,
        archive_errors,
        images=retired,
        image_errors=images.errors,
        suspect=controller_suspect(fleet),
        look=compared,
        journal_error=journal_error,
        run_retention=retained,
        ingested=ingested,
        ingestion_errors=ingestion_errors,
        controller_observation_errors=control_errors,
        ingestion_recovery=ingestion_recovery,
        pricing_errors=pricing_errors,
    )


@dataclass(frozen=True)
class Ingested:
    machine: str
    server_id: str
    run_ids: tuple[str, ...] = ()
    outcome: Outcome = DONE
    preserved_at: str | None = None


def ingest(
    name: str,
    server_id: str,
    *,
    final: bool = False,
    context: FleetContext | None = None,
    on_listed: Callable[[Listing], None] | None = None,
) -> Ingested:
    """Controller-side ingestion for one exact worker, without deleting anything."""
    ctx = context_mod.resolve(context)
    root = ctx.config.results_archive_root
    if root is None:
        return Ingested(
            name, server_id, outcome=outcome.refused("this controller has no results_archive_root", Reason.NO_ARCHIVE)
        )
    fleet = inventory.status(ctx, on_listed=on_listed)
    matched = [
        view.machine
        for view in fleet.machines
        if view.machine.name == name and view.machine.server is not None and view.machine.server.id == server_id
    ]
    if len(matched) != 1:
        return Ingested(
            name,
            server_id,
            outcome=outcome.refused("the controller did not list this exact provider server ID", Reason.NOT_LISTED),
        )
    try:
        store = ctx.archiver(str(Path(root).expanduser()))
        recovered = store.recover_staging(fleet.observed_at)
        if recovered.errors:
            raise ArchiveFailed("; ".join(recovered.errors))
        ids = store.ingest(matched[0], fleet.observed_at, final=final)
    except Exception as exc:  # noqa: BLE001 -- no successful acknowledgement on a partial copy
        return Ingested(name, server_id, outcome=outcome.failed(describe(exc), Reason.COPY_FAILED))
    return Ingested(name, server_id, ids, preserved_at=store.preservation_location(matched[0]))


def _ingest_completed(
    fleet: FleetStatus,
) -> tuple[dict[str, tuple[str, ...]], dict[str, str], RecoveredIngestion | None]:
    root = fleet.context.config.results_archive_root
    if root is None:
        return {}, {}, None
    ingested, errors = {}, {}
    store = fleet.context.archiver(str(Path(root).expanduser()))
    recovered = None
    try:
        recovered = store.recover_staging(fleet.observed_at)
        if recovered.errors:
            errors["staging"] = "; ".join(recovered.errors)
    except Exception as exc:  # noqa: BLE001 -- retain failed stages and report failed accounting/recovery
        errors["staging"] = describe(exc)
    for view in fleet.machines:
        try:
            ingested[view.machine.name] = store.ingest(view.machine, fleet.observed_at)
        except Exception as exc:  # noqa: BLE001 -- every failed worker is reported and retried
            errors[view.machine.name] = describe(exc)
    return ingested, errors, recovered


def look(
    fleet: FleetStatus, providers: ProviderFor | None = None, *, writer: str = "cassini fleet status"
) -> tuple[Comparison, str | None]:
    """This look's comparison of every server's recorded phase with the
    observed one (transitions.compare, cassini-2i57.23), read against the
    journal on this machine, and why the journal could not be read, if it
    could not. Writes nothing: `cassini fleet status` reports it, and
    reconcile() with `apply` journals its lines and records its phases.
    `providers` checks open journal servers and scans for removed pools in
    the scopes the current configuration can reach. None uses the
    context the snapshot was read through."""
    try:
        lines, error = fleet.context.journal.lines(), None
    except OSError as exc:
        lines, error = (), f"the journal could not be read, so no server it names is compared: {exc}"
    readers = providers or fleet.context.providers
    scan = inventory.scan_orphans(fleet.pools, readers)
    return transitions.compare(fleet, lines, readers, writer=writer, orphan_scan=scan), error


def status_decisions(fleet: FleetStatus, snapshots: Snapshots) -> tuple[tuple[Decision, ...], str | None]:
    """Attach the last exact-instance deletion failure, without any mutation."""
    planned = decisions(fleet, snapshots=snapshots)
    if not any(item.verdict.action is policy.Action.DELETE for item in planned):
        return planned, None
    try:
        records, skipped = fleet.context.history()
    except (OSError, ValueError) as exc:
        return planned, f"deletion history unavailable: {describe(exc)}"
    failures, malformed = transitions.deletion_failures(records)
    skipped += malformed
    found = []
    for item in planned:
        server = item.view.machine.server
        pool = fleet.pool_named(item.view.machine.pool)
        if item.verdict.action is not policy.Action.DELETE or server is None or pool is None:
            found.append(item)
            continue
        last = failures.get((pool.provider.value, pool.name, server.id))
        if last is not None:
            reason = f"last deletion attempt at {last.at} failed: {last.why}"
            if item.verdict.due_at is not None:
                reason += f"; deletion overdue since {policy.at(item.verdict.due_at)}"
            item = replace(item, blocked=item.blocked or reason)
        found.append(item)
    return tuple(found), (f"deletion history contains {skipped} malformed records" if skipped else None)


def _sweep_through_the_gate(
    found: sweep.Swept,
    fleet: FleetStatus,
    built: _Providers,
    clock: gate.Clock,
    *,
    on_deleted: Callable[[Pool, gate.Deleted], None] | None = None,
) -> sweep.Swept:
    """Delete each stale builder the sweep found through the delete gate
    (gate.delete_builder, cassini-2i57.9), which lists the pool's builders
    again at `clock()`: one a bake owns again by then is kept."""
    done = []
    errors = dict(found.errors)
    for stale in found.builders:
        pool = fleet.pool_named(stale.pool)
        if pool is None:  # the sweep lists configured pools only, so only a defect gets here
            done.append(replace(stale, outcome=outcome.failed(f"pool {stale.pool} is not configured", None)))
            continue
        said = gate.delete_builder(stale.server, pool, built(pool), clock, own=False)
        if isinstance(said, gate.Deleted):
            done.append(replace(stale, outcome=DONE))
            if on_deleted is not None:
                try:
                    on_deleted(pool, said)
                except (OSError, ValueError) as exc:
                    errors[pool.name] = (
                        f"deleted builder {stale.server.name}, but its billing evidence was not journalled: {exc}"
                    )
        elif isinstance(said, gate.Kept):
            done.append(replace(stale, outcome=outcome.kept(said.why, said.reason)))
        else:
            done.append(replace(stale, outcome=outcome.failed(said.why)))
    return replace(found, builders=tuple(done), errors=errors)


def _retire(judgment: SnapshotDecision, built: _Providers) -> SnapshotDecision:
    """Delete one snapshot past its pool's retention, or one image stuck in
    writing: whatever its verdict deletes."""
    if judgment.verdict.action is not policy.Action.DELETE:
        return judgment
    try:
        built(judgment.pool).delete_image(judgment.image.id)
    except Exception as exc:  # noqa: BLE001 -- reported per snapshot, never swallowed
        return replace(judgment, outcome=_failed(exc))
    return replace(judgment, outcome=DONE)


def _retire_image(judgment: SnapshotDecision, built: _Providers, clock: Callable[[], datetime]) -> SnapshotDecision:
    """Delete one image stuck in writing once it is read again
    (cassini-2i57.27). Reconcile retires images after every server's copy,
    minutes to hours after the listing that judged it, and the provider may
    have finished it since, or changed it. Its pool's images are listed
    again at `clock`'s time, and the image goes only when that reading still
    deletes it: still being written, and past its deadline. Otherwise it is
    kept, with the verdict of the reading that kept it; a listing
    that fails keeps it too, and says so."""
    if judgment.verdict.action is not policy.Action.DELETE:
        return judgment
    pool = judgment.pool
    try:
        listed = built(pool).list_images(Selector.of(FleetValue.IMAGE, pool.name))
    except Exception as exc:  # noqa: BLE001 -- reported per image, never swallowed
        return replace(judgment, outcome=outcome.failed(f"not read again before the delete, so kept: {describe(exc)}"))
    fresh = next((image for image in listed if image.id == judgment.image.id), None)
    if fresh is None:
        gone = policy.Verdict(
            policy.Action.KEEP, policy.Rule.STUCK, "no longer listed when read again before the delete"
        )
        return replace(judgment, verdict=gone, stuck=False, outcome=outcome.kept(gone.reason, Reason.NOT_LISTED))
    now = clock()
    again = replace(
        judgment,
        image=fresh,
        verdict=image_verdict(fresh, pool, now),
        stuck=policy.stuck_image(image_facts(fresh, FleetValue.IMAGE, pool.name), now),
    )
    if again.verdict.action is not policy.Action.DELETE:
        return replace(again, outcome=outcome.kept(again.verdict.reason, Reason.READ_AGAIN))
    return _retire(again, built)


@dataclass(frozen=True)
class Creation:
    name: str
    # None on a dry run; DONE; or failed: why the provider refused, or the
    # name could not be reserved.
    outcome: Outcome | None = None
    server: CloudServer | None = None
    # The pool it was asked of.
    pool: Pool | None = None
    # The operation's id, in the request's `requested` intent and its
    # journal lines (cassini-2i57.23); None on a dry run.
    op: str | None = None


@dataclass(frozen=True)
class ScaledUp:
    fleet: FleetStatus
    applied: bool
    requested: int | None
    reason: str
    # Every create asked for, in order, refused ones included: a refusal
    # moves the request on to the next pool.
    servers: tuple[Creation, ...] = ()
    # Why no server could be asked for at all.
    error: str | None = None
    # How many servers the plan creates, and how many the request needed
    # (policy.ScaleUp): fewer planned than needed means the listed pools ran
    # out of room.
    planned: int = 0
    needed: int = 0
    # Why a create's intent or result line could not be journalled. Not a
    # failure: the `requested` label on the server is its intent.
    journal_error: str | None = None

    @property
    def created(self) -> int:
        return sum(1 for c in self.servers if c.outcome == DONE)

    @property
    def refused(self) -> bool:
        """No server can be asked of a fleet with no pool: exits.REFUSED."""
        return not self.fleet.pools

    @property
    def failed(self) -> bool:
        """No server could be asked for, though pools are configured; an
        applied request was not met because pools refused; or the listed
        pools had too little room while an unlisted one might have had it."""
        if self.error is not None:
            return not self.refused
        if self.applied and self.created < self.planned:
            return True
        return self.planned < self.needed and bool(self.fleet.pool_errors)


def _request(
    pool: Pool,
    name: str,
    now: datetime,
    claim: str | None = None,
    credentials: Credentials | None = None,
    op: str | None = None,
    creator: str | None = None,
) -> ServerRequest:
    """What a new server of `pool` called `name` is created with, claimed
    for the waiting run `claim` names when one is given (cassini-9rx5.34),
    its credentials read through `credentials` (the command's reader), and
    with `op` the create's `requested` intent, which the first look that
    lists it clears (cassini-2i57.23). Raises what cloudinit.user_data()
    raises: a pool whose cloud-init cannot be rendered gets no server, since
    one without it never joins the tailnet."""
    labels = {FLEET_LABEL: EPHEMERAL_VALUE, POOL_LABEL: pool.name, BUSY_AT_LABEL: policy.stamp_label(now)}
    if creator is not None:
        labels[domain.CREATOR_LABEL] = creator
    if op is not None:
        labels[domain.INTENT_LABEL] = domain.intent_label(domain.phases.Intent.REQUESTED, op)
    if claim is not None:
        # Written here, once, and never again: no label write adds, moves,
        # or drops it, and _write_stamps() keeps it with every listed label.
        labels[CLAIM_LABEL] = claim
    return ServerRequest(
        name=name,
        server_types=pool.server_types,
        locations=pool.locations,
        image=pool.image,
        # The labels are the only record that the server is the fleet's. A
        # new server's idle clock starts at its creation. It carries no
        # seen-at: that is written at its first complete reading, and its
        # absence is what times an unreadable server from its creation.
        labels=labels,
        ssh_keys=pool.ssh_keys,
        firewalls=pool.firewalls,
        # The cloud-init that joins the server to the tailnet under its own
        # name (cassini-9rx5.21). It holds the Tailscale auth key, which goes
        # nowhere but this create: the request's repr leaves it out.
        user_data=cloudinit.user_data(pool, name, credentials),
    )


# --- Server names (cassini-9rx5.21) -------------------------------------------
#
# A name is never handed out twice within a pool. A deleted server's
# ephemeral Tailscale node lingers for a while, and a new node under the same
# hostname gets a suffixed MagicDNS name the fleet's alias does not point at.
# Every name is `<pool>-<n>` (policy.next_names), and which numbers this
# machine has handed out is the NameLedger's to say (fleet/ledger.py, the
# record the context hands on): reconcile asks the port and never touches
# the record's directory, lock, or atomic write itself (cassini-2i57.16).


def _listed_names(fleet: FleetStatus, pool: str) -> list[str]:
    return [v.machine.name for v in fleet.pool_views(pool)]


def _peek(fleet: FleetStatus, pool: str, names: tuple[str, ...], now: datetime) -> tuple[str, ...]:
    """The names a dry run says it would create, reserving nothing. A record
    that cannot be read shows policy's names; the create itself reports it."""
    try:
        return fleet.context.ledger.names(pool, _listed_names(fleet, pool), len(names), now, reserve=False)
    except (OSError, ValueError):
        return names


def up(
    count: int | None = None,
    *,
    apply: bool = False,
    probe: MachineProbe | None = None,
    providers: ProviderFor | None = None,
    now: datetime | None = None,
    on_listed: Callable[[Listing], None] | None = None,
    claim: str | None = None,
    skip_pools: tuple[str, ...] = (),
    context: FleetContext | None = None,
    writer: str = "cassini fleet up",
) -> ScaledUp:
    """Create `count` servers, or with `count` None one server only when no
    machine has a free run slot (cassini-9rx5.18).

    Each create records its `requested` intent (cassini-2i57.23): in its
    request's labels, and in an intent line this machine's journal holds
    before the call, with a result line after it; `writer` names the
    command on both.

    The pools are tried in order. A pool takes servers up to its
    max_servers; at its first refusal, out of stock or any other provider
    error, the rest of the request moves on to the next pool. An unlisted
    pool is never created in, nor is one in `skip_pools`, and a server still
    provisioning in any pool counts toward the request. `on_listed` and
    `context` are reconcile()'s.

    cassini-9rx5.34: `claim` is the waiting run this request is for. Each
    server it creates carries it, so another waiting run neither waits for
    nor takes that server; `cassini fleet up` passes none, and its servers
    are anyone's. A server or free slot another waiting run's claim holds
    is not capacity for this request.
    """
    ctx = context_mod.resolve(context, probe=probe, providers=providers)
    fleet = inventory.status(ctx, now=now, on_listed=on_listed)
    if not fleet.pools:
        return ScaledUp(fleet, apply, count, "", error=f"{fleet.config_path} declares no [[pool]]")
    if len(fleet.pool_errors) == len(fleet.pools):
        return ScaledUp(fleet, apply, count, "", error=_unlisted(fleet))
    plan = scale_up_plan(fleet, count, claim, skip_pools)
    now = fleet.observed_at
    if not apply:
        candidates = [(pool, name) for pool, names in plan.candidates for name in _peek(fleet, pool, names, now)]
        planned = tuple(Creation(name, pool=fleet.pool_named(pool)) for pool, name in candidates[: plan.count])
        return ScaledUp(fleet, False, count, plan.reason, planned, planned=plan.count, needed=plan.need)
    built = _Providers(ctx.providers)
    asked: list[Creation] = []
    unjournalled: list[str] = []
    remaining = plan.count
    for pool_name, names in plan.candidates:
        pool = fleet.pool_named(pool_name)
        if pool is None or remaining <= 0:
            continue
        # policy.scale_up decides how many; the names are reserved here, just
        # before the creates, so a refused pool takes none.
        try:
            fresh = ctx.ledger.names(
                pool_name, _listed_names(fleet, pool_name), len(names[:remaining]), now, reserve=True
            )
        except (OSError, ValueError) as exc:
            asked.append(Creation(names[0], _failed(exc), pool=pool))
            continue
        for name in fresh:
            op = secrets.token_hex(6)
            user = ctx.creator(writer)
            mapping = (
                {"creator": user.identifier, "canonical_identity": user.canonical, "identity_source": user.source}
                if user is not None
                else {}
            )
            asking = _Asking(ctx.journal, writer, op, name, pool, claim, unjournalled, mapping)
            try:
                # Every secret is read before the intent line: one that
                # cannot be stops the command with no create asked.
                request = _request(
                    pool, name, now, claim, ctx.credentials, op, user.identifier if user is not None else None
                )
                creator = built(pool)
                asking.intent()
                server = creator.create_server(request)
            except ParameterUnreadable:
                raise  # an ssm: secret first read for this create stops the command (cassini-2i57.31)
            except Exception as exc:  # noqa: BLE001 -- OutOfCapacity included: reported, and the next pool tried
                came = _failed(exc)
                asking.result(None, came.why)
                asked.append(Creation(name, came, pool=pool, op=op))
                break
            asking.result(server, None)
            asked.append(Creation(name, DONE, server, pool=pool, op=op))
            remaining -= 1
    return ScaledUp(
        fleet,
        True,
        count,
        plan.reason,
        tuple(asked),
        planned=plan.count,
        needed=plan.need,
        journal_error=unjournalled[0] if unjournalled else None,
    )


class _Asking:
    """One create's journal lines (cassini-2i57.23): its `requested` intent
    before the call, and the call's result after it, by the create's op.
    A create the provider answered names its server; one it refused closes
    the intent, so it never reads as never-arrived. Nothing raises: a line
    that cannot be written is said in `errors`, and the create still goes,
    since the label on the server is its intent."""

    def __init__(
        self,
        journal: Journal,
        writer: str,
        op: str,
        name: str,
        pool: Pool,
        claim: str | None,
        errors: list[str],
        identity: dict[str, str] | None = None,
    ) -> None:
        self._journal, self._writer, self._op, self._name, self._pool = journal, writer, op, name, pool
        self._claim, self._errors, self._asked = claim, errors, False
        self._identity = identity or {}

    def _line(self, event: str, sid: str | None, **fields: Any) -> dict[str, Any]:
        ids = {**transitions.server_ids(self._name, sid, self._pool), "wid": self._claim}
        fields["reading"] = {**self._identity, **(fields.get("reading") or {})}
        return transitions.line(
            self._op, self._writer, event, transitions.SERVER, ids, verb=transitions.CREATE, **fields
        )

    def intent(self) -> None:
        self._asked = True
        line = self._line(transitions.INTENT, None, intent=domain.phases.Intent.REQUESTED.value)
        _journalled(self._journal, [line], self._errors)

    def result(self, server: CloudServer | None, failed: str | None) -> None:
        """The call's answer: `server`, or why it `failed`. Only after the
        intent line: a create never asked journals nothing."""
        if not self._asked:
            return
        said = domain.phases.Outcome.DONE if failed is None else domain.phases.Outcome.FAILED
        reading = (
            {"error": failed}
            if failed is not None
            else {
                "created_at": server.created_at.isoformat(),
                "billing_created_at": server.created_at.isoformat(),
                "server_type": server.server_type,
                "location": server.location,
                "billing_dimensions": dict(server.billing_dimensions),
                "kind": server.labels.get(domain.FLEET_LABEL, "server"),
            }
            if server is not None
            else {}
        )
        line = self._line(
            transitions.RESULT,
            server.id if server is not None else None,
            intent=domain.phases.Intent.REQUESTED.value,
            outcome=said.value,
            reading=reading,
        )
        lines = [line]
        if server is not None and failed is None:
            try:
                receipt = transitions.billing_create_receipt(self._pool, server, self._identity.get("creator"))
                if receipt is not None:
                    lines.append(receipt)
            except ValueError as exc:
                self._errors.append(f"create billing metadata unavailable: {exc}")
        _journalled(self._journal, lines, self._errors)


class Look(Protocol):
    """What growth and stamping read of one placement look
    (service.Placement): its snapshot, the server it chose, its wait's
    claim, and the pools that wait passed over."""

    @property
    def status(self) -> FleetStatus: ...

    @property
    def chosen(self) -> MachineView | None: ...

    @property
    def claim(self) -> str | None: ...

    @property
    def passed_over(self) -> tuple[str, ...]: ...


def grow_for_run(placement: Look, providers: ProviderFor | None = None) -> Growth:
    """Create one server for a full run nothing has room for (cassini-9rx5.22):
    `up(1, apply=True)`, judged on the placement's own snapshot through the
    context it was read with, so the machines are not read twice. What
    placement's wait calls when no machine has room (placement._grow,
    cassini-2i57.11), a plain call.

    One, not `up(None)`'s "only when no machine has a free run slot":
    placement has already found that no free slot fits the run's memory.

    cassini-9rx5.34: the server is claimed for the placement's wait
    (`placement.claim`), and a server another waiting run's claim holds is
    neither counted toward the request nor waited for. The pools the wait
    passes over (`placement.passed_over`: one made a server too small for
    the run) are not created in.
    """
    snapshot = placement.status
    done = up(
        1,
        apply=True,
        probe=SnapshotProbe(snapshot),
        providers=providers,
        claim=placement.claim,
        skip_pools=placement.passed_over,
        context=snapshot.context,
        writer="cassini run",
    )
    if done.error is not None:
        return Growth(error=done.error)
    created = tuple(
        Created(c.name, c.pool, c.server) for c in done.servers if c.outcome == DONE and c.server is not None
    )
    provisioning = tuple(
        v.machine.name for v in snapshot.machines if v.provisioning and not taken_by_another(v, placement.claim)
    )
    return Growth(
        created=created,
        waiting_for=provisioning + tuple(c.name for c in created),
        refused=tuple(c for c in done.servers if c.outcome != DONE),
        reason=done.reason,
        full=done.planned == 0 and done.needed > 0,
    )


# How long one pool listing serves a placement look's later label writes
# (stamp_placement): past it, the next write lists the pool again.
LISTING_REUSE_S = 5.0


def stamp_placement(placement: Look, providers: ProviderFor | None = None) -> tuple[str, ...]:
    """Stamp what one placement look read (cassini-9rx5.28): cassini.seen-at
    on every temporary server whose recorded heartbeat is due, and
    cassini.busy-at on the one it chose, at the look's own time. A heartbeat
    is due after at most 60 seconds (or a tenth of the unreachable timeout
    for shorter policies); missing or unreadable values are repaired now.
    The chosen busy clock is never coalesced. Returns why each write
    that failed did, for the caller to say; none is raised, since the run
    can go ahead without it.

    `cassini run`'s placement reads servers the controller may never have
    read, a server it created first of all. Without seen-at such a server
    is timed as one that never came up, and one bad reading at the
    controller deletes it without a copy (policy.decide). The chosen
    server's run is not live until it has synced, and busy-at is what keeps
    the controller's second reading before a delete from finding it idle.
    Each write goes through _write_stamps(), so a later clock another
    writer stamped since the look stays (cassini-9rx5.37). The writes of one
    pool start from one listing of it, taken at its first write: the look
    runs before the run launches, so it lists each pool once, not once per
    server (cassini-9rx5.40). A listing serves later writes only while it is
    under LISTING_REUSE_S old: a provider slow to answer one write
    must not let the next start from labels another writer has replaced
    since (cassini-9rx5.40 review).
    """
    built = _Providers(providers or placement.status.context.providers)
    at = placement.status.observed_at
    when = policy.stamp_label(at)
    listings: dict[str, tuple[float, list[CloudServer] | Exception]] = {}
    failures = []
    locked: set[str] = set()
    with ExitStack() as locks:
        for view in placement.status.machines:
            server = view.machine.server
            pool = placement.status.pool_named(view.machine.pool)
            if view.machine.kind is not Kind.EPHEMERAL or server is None or pool is None:
                continue
            if not view.observation.complete or not labelled(server.labels, FleetValue.EPHEMERAL):
                continue
            interval = min(60.0, pool.unreachable_timeout_s / 10)
            previous = policy.readable_stamp(server.labels.get(SEEN_AT_LABEL), at)
            stamps = {}
            if previous is None or (at - previous).total_seconds() >= interval:
                stamps[SEEN_AT_LABEL] = when
            if placement.chosen is not None and placement.chosen.machine.name == view.machine.name:
                stamps[BUSY_AT_LABEL] = when
            if not stamps:
                continue
            try:
                cache = placement.status.context.inventory_cache
                if cache is not None and pool.name not in locked:
                    locks.enter_context(cache.stamping(pool))
                    locked.add(pool.name)
                taken = listings.get(pool.name)
                if taken is None or time.monotonic() - taken[0] > LISTING_REUSE_S:
                    try:
                        taken = (time.monotonic(), _pool_listing(built(pool), pool))
                    except Exception as exc:  # noqa: BLE001 -- said for each server of the pool, below
                        taken = (time.monotonic(), exc)
                    listings[pool.name] = taken
                listed = taken[1]
                if isinstance(listed, Exception):
                    raise listed
                # Every waiting launcher observes the same busy workers. Share their
                # heartbeat instead of replacing all labels on every minute look.
                _write_stamps(built(pool), server, pool, stamps, at, listed, seen_interval_s=interval)

            except Exception as exc:  # noqa: BLE001 -- returned to the caller, never swallowed
                failures.append(f"{view.machine.name} in {pool.named}: labels not written: {describe(exc)}")
    return tuple(failures)


@dataclass(frozen=True)
class ServerKill:
    """What `cassini fleet kill` came to on one server: deleted, or why not.
    Not kill.py's Killed, which is a run's (tests/test_guards_one_kill_verdict.py)."""

    name: str
    # DONE when it was deleted; refused (the policy's code, or the delete
    # gate's keep with its own reason: the policy's code on a fresh reading,
    # read-again on the box read under the fence, not-listed, not-fenced,
    # fence-lost, fence-expired, or an intent not recorded), blocked (its copy
    # did not complete), or failed (the provider's delete) when it was not.
    outcome: Outcome
    view: MachineView | None = None
    # Where the server's run directories were copied; None when they were
    # not, which on a deletion means `no_archive` was given.
    archived: str | None = None
    # What the operator is told before the outcome: a --force kill in a look
    # that suspects the controller (controller_suspect, cassini-2i57.9).
    warning: str | None = None
    # Why the delete gate could not remove its own fence from the box.
    fence_left: str | None = None
    # Why the fence's state on the box could not be confirmed (Decision's).
    fence_unconfirmed: str | None = None
    # Why --force deleted past the gate's own fence expired by its last
    # reading, which then never looked at the box (cassini-2i57.9).
    expired_fence: str | None = None
    # Why the kill's intent or result line could not be journalled
    # (cassini-2i57.23): the draining label on the server is its intent.
    journal_error: str | None = None
    # Another operation's draining intent the kill wrote over, under its
    # fence or with --force on a machine it could not fence: that operation
    # may still run (the lead, 2026-11-24).
    overwrote_intent: str | None = None

    # The look the kill read the server in, for what the command reports
    # beside it (its pools, its time).
    fleet: FleetStatus | None = None

    @property
    def deleted(self) -> bool:
        return self.outcome == DONE


# How an operator deletes a server whose results cannot be copied.
NO_ARCHIVE_HINT = "pass --force --no-archive to delete it without a copy"


def kill(
    name: str,
    *,
    force: bool = False,
    no_archive: bool = False,
    probe: MachineProbe | None = None,
    providers: ProviderFor | None = None,
    archiver: Archiver | None = None,
    now: datetime | None = None,
    on_listed: Callable[[Listing], None] | None = None,
    context: FleetContext | None = None,
) -> ServerKill:
    """Copy the temporary server called `name` to its pool's archive, then
    delete it through the delete gate (gate.killing, cassini-2i57.9), which
    fences a machine read completely before the copy.

    Refuses a permanent machine always, and without `force` a server with a
    live run, a run slot reserved or held, no complete reading, or a busy-at
    younger than the time a placed run may take to go live
    (gate.PLACEMENT_WINDOW_S). A copy that does not complete keeps the
    server, `force` or not: only `force` with `no_archive` deletes without
    one. Then the gate reads the server again at its own fresh clock, the
    wall clock unless `now` is given, and refuses on that reading as on the
    first: a run can be placed on it while the copy runs. It reads it again
    with `no_archive` too. `on_listed` and `context` are reconcile()'s.
    """
    ctx = context_mod.resolve(context, probe=probe, providers=providers)
    fleet = inventory.status(ctx, now=now, on_listed=on_listed)
    done = _kill(name, fleet, ctx, archiver, force=force, no_archive=no_archive, now=now)
    return replace(done, fleet=fleet)


def _kill(
    name: str,
    fleet: FleetStatus,
    ctx: FleetContext,
    archiver: Archiver | None,
    *,
    force: bool,
    no_archive: bool,
    now: datetime | None,
) -> ServerKill:
    """kill() on the look it took."""
    if no_archive and not force:
        return ServerKill(
            name, outcome.refused("--no-archive deletes without copying the server's results, so it needs --force too")
        )
    # A permanent machine first: a temporary server that shares its name
    # must not turn a refusal into a deletion.
    matches = sorted(
        (v for v in fleet.machines if v.machine.name == name), key=lambda v: v.machine.kind is not Kind.PERMANENT
    )
    if not matches:
        unlisted = _unlisted(fleet)
        if unlisted is not None:
            return ServerKill(name, outcome.refused(f"cannot look {name} up: {unlisted}"))
        temporary = sorted(v.machine.name for v in fleet.machines if v.machine.kind is Kind.EPHEMERAL)
        listed = ", ".join(temporary) or "none"
        return ServerKill(name, outcome.refused(f"no temporary server named {name}; the pools list: {listed}"))
    view = matches[0]
    refusal = policy.kill_refusal(server_facts(view), force, fleet.observed_at, gate.PLACEMENT_WINDOW_S)
    server = view.machine.server
    pool = fleet.pool_named(view.machine.pool)
    if refusal is not None:
        return ServerKill(name, outcome.refused(refusal.why, refusal.code), view)
    if server is None or pool is None:
        return ServerKill(name, outcome.refused(f"{name} has no provider record"), view)
    clock: gate.Clock = _wall_clock if now is None else lambda: fleet.observed_at
    unjournalled: list[str] = []
    rule = "kill --force" if force else "kill"
    provider = ctx.providers(pool)
    # A kill reads no journal, so it cannot tell whether another operation
    # whose draining intent is on the server still runs: it writes over one
    # once it has taken the fence itself, and with --force on a machine it
    # cannot fence too, and says which (the lead, 2026-11-24).
    marks = _Marks(
        lambda: provider,
        view,
        pool,
        fleet.observed_at,
        ctx.journal,
        writer="cassini fleet kill",
        rule=rule,
        errors=unjournalled,
        held="kill reads no journal, so it cannot tell whether that operation still runs; --force writes over it",
        force=force,
    )
    with gate.killing(view, pool, provider, ctx.probe, ctx.fence, clock, force=force, marks=marks) as deleting:
        done = _kill_through(name, deleting, view, pool, ctx, archiver, fleet.observed_at, no_archive=no_archive)
    # --force is the operator's explicit call, so a suspect controller does
    # not stop it; a kill that deleted is told so (the reviews of
    # cassini-2i57.9).
    deleted = done.deleted
    return replace(
        done,
        warning=_forced_past_a_suspect_controller(fleet, name) if deleted else None,
        fence_left=deleting.unfenced,
        fence_unconfirmed=deleting.unconfirmed,
        expired_fence=deleting.overrode if deleted else None,
        journal_error=unjournalled[0] if unjournalled else None,
        overwrote_intent=marks.overwrote,
    )


def _kill_through(
    name: str,
    deleting: gate.Deletion,
    view: MachineView,
    pool: Pool,
    ctx: FleetContext,
    archiver: Archiver | None,
    now: datetime,
    *,
    no_archive: bool,
) -> ServerKill:
    """kill()'s steps inside the delete gate: the fence and the reading,
    the copy unless `no_archive`, then the last reading and the call."""
    early = deleting.begin()
    if early is not None:
        return _killed(name, early, view, None, "before the copy" if not no_archive else "before the delete")
    archived = None
    if not no_archive:
        archive = _Archives(archiver, ctx)(pool)
        if archive is None:
            why = f"{_no_archive(pool)}; {name} is kept; {NO_ARCHIVE_HINT}"
            return ServerKill(name, outcome.refused(why, Reason.NO_ARCHIVE), view)
        archived, blocked = _copy(archive, view, now)
        if blocked is not None:
            return ServerKill(name, outcome.blocked(f"{blocked}; {name} is kept; {NO_ARCHIVE_HINT}"), view)
    said = deleting.finish()
    return _killed(name, said, view, archived, "after the copy" if archived is not None else "before the delete")


def _killed(name: str, said: gate.Outcome, view: MachineView, archived: str | None, when: str) -> ServerKill:
    """What one kill came to, from the delete gate's outcome: a keep is a
    refusal here, since the operator named the server (outcome.Code), with
    the gate's own reason. Only a fresh reading's verdict says the server
    was read again; every other keep says what happened in its own words
    (cassini-2i57.50)."""
    if isinstance(said, gate.Deleted):
        return ServerKill(name, DONE, said.view or view, archived)
    if isinstance(said, gate.Failed):
        return ServerKill(name, outcome.failed(said.why), said.view or view, archived)
    read = said.reason is Reason.READ_AGAIN or isinstance(said.reason, policy.Refuse)
    why = f"read again {when}: {said.why}; {name} is kept" if read else said.why
    return ServerKill(name, outcome.refused(why, said.reason), said.view or view, archived)


# --- What a waiting run's growth reports (cassini-9rx5.22; here since cassini-2i57.5) ---


@dataclass(frozen=True)
class Created:
    """One server a look created."""

    name: str
    pool: Pool | None
    server: domain.CloudServer


@dataclass(frozen=True)
class Growth:
    """What one look did to grow the fleet, for the line `cassini run`
    prints while it waits."""

    created: tuple[Created, ...] = ()
    # Servers on their way that the run waits for rather than creating
    # another: provisioning, or created by this wait, inside its
    # provisioning window, and not listed yet or not read completely.
    waiting_for: tuple[str, ...] = ()
    # Each create a pool refused, with its outcome.
    refused: tuple[Creation, ...] = ()
    # The scale-up plan's own account (policy.ScaleUp.reason).
    reason: str = ""
    # No pool had room for another server: each listed one is at max_servers.
    full: bool = False
    # Why no server could be asked for at all: every pool unlisted.
    error: str | None = None
    # A server this wait created that arrived too small for the run, as
    # undersized() describes it ("spot-1 64 GB in all, needs 65"): the
    # reason no other was asked for (cassini-9rx5.25, cassini-9rx5.36).
    undersized: tuple[str, ...] = ()


def scale_up_plan(
    snapshot: FleetStatus, requested: int | None, claim: str | None = None, skip_pools: tuple[str, ...] = ()
) -> policy.ScaleUp:
    """The servers scale-up would create on `snapshot` (policy.scale_up):
    what `cassini fleet up` and a waiting run's growth both act on
    (reconcile.up). A free slot, and a server provisioning, that another
    waiting run's claim holds is not capacity for `claim`; a pool in
    `skip_pools` is not asked."""
    free = sum(view.free_slots for view in snapshot.machines if not domain.taken_by_another(view, claim))
    return policy.scale_up(
        pools=[
            domain.pool_facts(pool, snapshot.pool_views(pool.name), snapshot.pool_errors.get(pool.name))
            for pool in snapshot.pools
            if pool.name not in skip_pools
        ],
        free_slots=free,
        requested=requested,
        claim=claim,
    )
