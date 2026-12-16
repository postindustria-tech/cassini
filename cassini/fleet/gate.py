"""The delete gate: the one way a server leaves the provider (cassini-2i57.9).

docs/architecture/fleet-state.md, "Delete gate". Every deletion of a server,
reconcile's rules, `cassini fleet kill`, the sweep of a killed bake's
builders, and a bake's clean-up of its own, goes through here, and nowhere
else calls a provider's delete (tests/test_guards_fleet_one_delete_gate.py).

Before the call the gate reads the server again, whatever the first reading
said and however long ago it was taken: the pool's listing, for the labels
a placement or another controller wrote since, one probe of that machine,
for a run placed since (its run slots included, probe.with_slots), and a
fresh clock, which every timeout and stamp of that reading is read at. A
copy takes minutes, and `cassini run` can place a run on the server
meanwhile; the first reading's clock would read the placement's stamp as
more than ten minutes ahead, so unreadable (policy.readable_stamp), and
miss it (the review's N-01). It then applies the verdict for the rule it
was asked about, and only that verdict lets the deletion go on:

- deletion(): a reconcile rule. The fresh policy.decide() must delete by
  the same rule: an idle server still complete, empty, and past its idle
  clock as listed now; an unreadable one still unreadable and past its
  timeout.
- killing(): an operator's kill. policy.kill_refusal() at the fresh clock:
  a live run, a held or reserved slot, an incomplete reading, or a busy-at
  younger than PLACEMENT_WINDOW_S refuses it. `force` relaxes the verdict,
  never the reading: `--force --no-archive` reads the server again too.
- delete_builder(): a builder, on which no run is ever placed, so a fresh
  listing of the pool's builders, no probe and no fence. A stale one must
  still be stale (domain.stale_builder) at the fresh clock; a bake's own
  must still be listed as the pool's builder.

A server's deletion (Deletion) spans its copy, so it also fences the
machine first, when its first reading read the machine completely
(ports.MachineFence, fleet/fence.py): `.slots/draining` on the box, which
makes the box admit no reservation and no acquire while it is live. The
gate takes the fence before the copy, reads the server again after it
(step 3), and at its last step reads the box's held slots and live
reservations under the box's admission lock, after checking the fence still
holds its own operation's id (step 6). A held slot or a live reservation
keeps the server, `--force` aside. Every keep removes the gate's own fence,
and only the fence's owner ever removes one. A machine read incomplete is
not fenced: the gate decides from the provider's side alone (the page's
first stated limit). Mixed versions: a launch builds the box's supervisor
from the client's source cache, which keeps its last checkout when it cannot
refresh (cassini-2i57.68), so a box can run a supervisor whose slots.py
predates the fence and ignores it (slots.py, "The deletion fence"); the last
reading keeps a server such a supervisor holds a slot on, and a slot taken
between that reading and the call is not seen.

A server's deletion records its intent (the page's step 2, invariant 6,
cassini-2i57.23) through the Marks its caller hands it: reconcile's one
label writer and the command's journal. begin() writes
`cassini.intent=draining.<op>` after the fence, or with no fence on a
machine read incomplete, and journals it before anything else happens; one
it cannot write keeps the server and says why. Another operation's draining
intent is written over only past its deadline: once the gate has taken the
fence itself (a fence is live until its expiry, which is its intent's
deadline), or when the caller's look found it past its own (`over`). The
next look then reads the deletion as asked for, not as one made outside the
fleet. finish() journals the delete's result; leaving without a delete
withdraws this operation's own intent and journals the keep, except while
the deletion waits for a disk snapshot (waits()): the intent stays, with a
`snapshotting` result, until a later gate writes over it or a keeping
verdict reverts it (revert()).

Only then does the gate mint a ports.Condemned, the one thing a provider's
delete_server takes, and make the call. A Condemned is built nowhere else:
its class refuses any other module, and this module's subclass refuses any
caller without the token it keeps (the pattern of `daemon._Reference`).
Every outcome is typed: Deleted, Kept, or Failed (the server could not be
read again, or the provider refused the delete). A Kept carries its own
reason code (outcome.Reason, or the kill policy's): a fresh reading's
verdict (read-again, or kill's policy code), a server no longer listed, a
fence not taken, lost or expired, or an intent not recorded, with the
cause Marks gave (cassini-2i57.50). The caller writes the clocks a kept
server's fresh reading restarts, and renders the outcome.

A call's return never confirms it (step 8 of the page's one look): a later
look does.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from cassini import slots
from cassini.fleet import inventory, policy
from cassini.fleet.domain import (
    CloudServer,
    FleetValue,
    MachineView,
    ObservedSlot,
    Pool,
    Selector,
    SlotPhase,
    assess,
    ephemeral_machine,
    labelled,
    server_facts,
    stale_builder,
)
from cassini.fleet.outcome import Reason, describe
from cassini.fleet.phases import Outcome as Result
from cassini.fleet.ports import (
    CloudMutator,
    CloudReader,
    Condemned,
    ControlBusy,
    ControllerObservations,
    MachineFence,
    MachineProbe,
    Termination,
)

# How long a placed run may take to go live: its reservation's TTL on the
# box, which spans the sync, the box's cassini install and the supervisor's
# start. A kill refuses a busy-at younger than this without --force.
PLACEMENT_WINDOW_S = slots.RESERVATION_TTL_S

# Only this module mints a Condemned: its subclass refuses any call that does
# not hand it this object, and nothing outside this file may read it (ruff's
# SLF001).
_MINTED = object()

# A clock read at each call: the time a reading taken now is taken.
Clock = Callable[[], datetime]


class _Condemned(Condemned):
    """The gate's Condemned: built here, and only after a fresh reading."""

    __slots__ = ()

    def __init__(self, server: CloudServer, pool: str, rule: str, minted: object = None) -> None:
        if minted is not _MINTED:
            raise TypeError(f"server {server.id} was not condemned by the delete gate (fleet/gate.py)")
        super().__init__(server, pool, rule)


@dataclass(frozen=True)
class Reading:
    """One server listed and read again, just before its delete."""

    # None when it could not be read again, or is no longer listed.
    view: MachineView | None
    # When it was read again: the time its verdict is decided and stamped at
    # (cassini-9rx5.37). None when it was not read.
    at: datetime | None = None
    # Why it could not be: its pool could not be listed again.
    error: str | None = None


@dataclass(frozen=True)
class Deleted:
    """The provider took the delete call. A later look confirms it."""

    server: CloudServer
    at: datetime
    # The machine as the gate read it before the call; None for a builder.
    view: MachineView | None = None
    termination: Termination | None = None


@dataclass(frozen=True)
class Kept:
    """The gate did not delete the server, and says why."""

    why: str
    # Which keep it was, as a code (outcome.Reason, or the kill policy's
    # policy.Refuse): every transport reports this one, never its own guess.
    reason: str
    # The fresh reading and its own time, when there was one: a kept
    # server's clocks restart at it, as any reading's do.
    view: MachineView | None = None
    at: datetime | None = None
    # The verdict the fresh reading gave, for a reconcile rule.
    verdict: policy.Verdict | None = None


@dataclass(frozen=True)
class Failed:
    """The server could not be read again, so it was kept; or the provider
    refused the delete."""

    why: str
    view: MachineView | None = None


Outcome = Deleted | Kept | Failed


@dataclass(frozen=True)
class Unrecorded:
    """Why a deletion's draining intent could not be written (Marks.intent),
    and its reason code: another operation's intent open on the server
    (outcome.Reason.INTENT_OPEN), the server no longer listed, or the
    write's own failure."""

    why: str
    reason: str


class Marks(Protocol):
    """What a deletion records of itself on one server (cassini-2i57.23):
    its draining intent, through the one label writer (reconcile's
    _write_stamps), and its journal lines, through the command's journal.
    The caller builds it for the server, its pool and its look; neither
    method raises."""

    def intent(self, op: str, *, fenced: bool) -> Unrecorded | None:
        """Write `draining.<op>` on the server, and journal the intent line:
        None when the label is written, else why not, with its reason code.
        `fenced`: the gate holds the box's fence, so another operation's
        intent may be written over."""
        ...

    def result(self, op: str, outcome: Result, why: str | None = None, *, withdraw: bool) -> None:
        """Journal `op`'s result line, once `op`'s own intent is withdrawn
        from the server when `withdraw`."""
        ...


def revert(marks: Marks, op: str, why: str) -> None:
    """Withdraw `op`'s draining intent, which this command's look found
    past its deadline, from a server whose fresh verdict keeps it, and
    journal the revert (the page's open-intent: the gate decides again).
    Only the gate clears a draining intent; this is its way for one no
    operation of this command opened."""
    marks.result(op, Result.REVERTED, why, withdraw=True)


def read_again(view: MachineView, pool: Pool, reader: CloudReader, probe: MachineProbe, now: datetime) -> Reading:
    """The server as it stands at `now` (cassini-9rx5.28): its pool's
    listing, for the labels a placement or another controller wrote since
    the first reading, and one probe of this machine alone, for a run
    placed since: the command's own probe, which reads the machine and its
    run slots as they are now (inventory.observe: a probe that raises reads
    it incomplete)."""
    server = view.machine.server
    try:
        listed = reader.list_servers(Selector.of(FleetValue.EPHEMERAL, pool.name))
    except Exception as exc:  # noqa: BLE001 -- reported per server, never swallowed
        return Reading(None, error=f"its pool could not be listed again: {describe(exc)}")
    fresh = next((s for s in listed if server is not None and s.id == server.id), None)
    if fresh is None or fresh.gone:
        # Gone already: EC2 lists a terminated instance for a while
        # (cassini-2i57.23); there is nothing left to delete.
        return Reading(None)
    machine = ephemeral_machine(fresh, pool)
    return Reading(assess(machine, inventory.observe(probe, machine), now), at=now)


def _call(server: CloudServer, pool: Pool, provider: CloudMutator, rule: str) -> Termination | str | None:
    """Mint the Condemned and make the delete call. Return a failure reason
    or the accepted call's optional terminal evidence. A BaseException, a bake's stop among them,
    passes through: the caller decides what a stop means."""
    try:
        return provider.delete_server(_Condemned(server, pool.name, rule, _MINTED))
    except Exception as exc:  # noqa: BLE001 -- the outcome says why, never swallowed
        return describe(exc)


def _deleted(view: MachineView, pool: Pool, provider: CloudMutator, rule: str, at: datetime) -> Outcome:
    server = view.machine.server
    if server is None:  # read_again lists by server id, so only a defect gets here
        return Failed(f"{view.machine.name} has no provider record", view)
    refused = _call(server, pool, provider, rule)
    return Failed(refused, view) if isinstance(refused, str) else Deleted(server, at, view, refused)


# A verdict on one fresh reading at its own time: None when the deletion goes
# on, else the Kept that says why not.
Judge = Callable[[MachineView, datetime], "Kept | None"]


def _taken(taken: tuple[ObservedSlot, ...]) -> str:
    """The slots a last reading found taken, in words."""
    held = sum(1 for s in taken if s.phase is SlotPhase.HELD)
    reserved = sum(1 for s in taken if s.phase is SlotPhase.RESERVED)
    parts = [
        f"{count} {what}"
        for count, what in ((held, "run slot(s) held by a supervisor"), (reserved, "run slot(s) reserved for a run"))
        if count
    ]
    return " and ".join(parts)


class Deletion:
    """One server's deletion through the gate, from its fence to its call
    (docs/architecture/fleet-state.md, "Delete gate", steps 1 to 7).

    begin() fences a machine its first reading read completely, then reads
    the server again and judges it; the caller copies; finish() reads it
    again at a fresh clock, judges it, reads the box under its admission
    lock, checking that the fence still holds this operation's id, and makes
    the call. Used as a context manager: leaving it without a delete removes
    this operation's own fence, so every keep does, and so does an
    exception; after any take, since a take whose answer was lost may have
    made the fence all the same, and removal goes by this operation's id.
    A fence that is no longer its own is never removed."""

    def __init__(
        self,
        view: MachineView,
        pool: Pool,
        provider: CloudMutator,
        probe: MachineProbe,
        fence: MachineFence,
        clock: Clock,
        judge: Judge,
        rule: str,
        *,
        force: bool = False,
        marks: Marks | None = None,
    ) -> None:
        self._view, self._pool, self._provider, self._probe = view, pool, provider, probe
        self._fence, self._clock, self._judge, self._rule, self._force = fence, clock, judge, rule, force
        self._marks = marks
        # The operation's id, which the fence and the intent hold
        # (fleet-state.md, "Tracing").
        self.op = secrets.token_hex(6)
        # This operation's draining intent is on the server: leaving
        # without a delete withdraws it, unless the deletion waits.
        self._marked = False
        self._waits = False
        # The last outcome begin() or finish() returned.
        self._outcome: Outcome | None = None
        # The fence holds this operation's id: its last step reads under it.
        self._fenced = False
        # A take was made: leaving removes this operation's fence by its id,
        # which removes no other, even after a take that failed, since its
        # answer can be lost after the box made the fence.
        self._took = False
        # A fence of this operation's may be on the box: the take held, or
        # failed after it may have reached the box (FenceRefused.may_hold).
        self._may_hold = False
        # Why a take that failed did, when it most likely never reached the box.
        self._never_reached: str | None = None
        # Why this operation's own fence, which may be on the box, could not
        # be removed (reported as a fence left there).
        self.unfenced: str | None = None
        # Why the fence's state could not be confirmed: the take most likely
        # never reached the box, and neither did the removal (the thin review
        # of cassini-2i57.9: no warning of a fence that never existed).
        self.unconfirmed: str | None = None
        # Why --force deleted past this operation's own fence expired by its
        # last reading, which then never looked at the box (cassini-2i57.9).
        self.overrode: str | None = None

    def __enter__(self) -> Deletion:
        return self

    def __exit__(self, kind: object = None, *exc: object) -> None:
        self._unfence()
        self._settle(failed=kind is not None)

    def _settle(self, *, failed: bool) -> None:
        """Every keep withdraws this operation's own intent and journals it;
        a deletion that waits for a snapshot leaves it, and says so."""
        if not self._marked or self._marks is None:
            return
        self._marked = False
        if self._waits:
            self._marks.result(self.op, Result.SNAPSHOTTING, withdraw=False)
            return
        outcome = self._outcome
        why = outcome.why if isinstance(outcome, (Kept, Failed)) else None
        failing = failed or isinstance(outcome, Failed)
        self._marks.result(self.op, Result.FAILED if failing else Result.KEPT, why, withdraw=True)

    def _unfence(self) -> None:
        if not self._took:
            return
        self._took = self._fenced = False
        why = self._fence.release(self._view.machine, self.op)
        if why is None:
            return
        if self._may_hold:
            self.unfenced = why
        else:
            self.unconfirmed = (
                f"whether its box holds this deletion's fence could not be confirmed: the take most likely made "
                f"none ({self._never_reached}), and the removal failed too ({why})"
            )

    def _read(self) -> Outcome | MachineView:
        """The server read again at a fresh clock and judged: its fresh view
        when the deletion goes on, else the outcome that keeps it."""
        reading = read_again(self._view, self._pool, self._provider, self._probe, self._clock())
        name = self._view.machine.name
        if reading.error is not None:
            return Failed(f"{name} not read again before the delete, so kept: {reading.error}", self._view)
        if reading.view is None or reading.at is None:
            return Kept(
                f"{name} is no longer listed as the fleet's: deleted or relabelled since it was first read",
                Reason.NOT_LISTED,
            )
        kept = self._judge(reading.view, reading.at)
        return reading.view if kept is None else kept

    def begin(self) -> Outcome | None:
        """Steps 1 to 4: on a machine read completely, take the fence
        before anything else, write this operation's draining intent, then
        read the server again and judge it. None when the deletion goes on
        to its copy. A machine read incomplete cannot be fenced: the gate
        decides from the provider's side alone (the page's first stated
        limit), writes the intent, and finish() reads it again. A fence
        refused is a keep that writes nothing; so is an intent that cannot
        be written."""
        self._outcome = self._begin()
        return self._outcome

    def _begin(self) -> Outcome | None:
        if not self._view.observation.complete:
            return self._mark(fenced=False)
        self._took = True
        refused = self._fence.take(self._view.machine, self.op, self._pool.timeouts.unreachable_s)
        if refused is not None:
            self._may_hold = refused.may_hold
            self._never_reached = None if refused.may_hold else refused.why
            return Kept(f"{self._view.machine.name} not fenced, so kept: {refused.why}", Reason.NOT_FENCED)
        self._fenced = self._may_hold = True
        unmarked = self._mark(fenced=True)
        if unmarked is not None:
            return unmarked
        read = self._read()
        return None if isinstance(read, MachineView) else read

    def _mark(self, *, fenced: bool) -> Kept | None:
        """Step 2: this operation's draining intent on the server, and its
        journal line. None when written (or with no Marks to write it
        through), else the keep that says why not."""
        if self._marks is None:
            return None
        unrecorded = self._marks.intent(self.op, fenced=fenced)
        if unrecorded is not None:
            name = self._view.machine.name
            return Kept(f"{name}'s draining intent was not recorded, so kept: {unrecorded.why}", unrecorded.reason)
        self._marked = True
        return None

    def waits(self) -> None:
        """The deletion waits for a disk snapshot that stands in for its
        copy: leaving keeps this operation's draining intent on the server,
        with a `snapshotting` result, for the delete once the snapshot is
        ready (the page's draining deadline: a snapshot in writing)."""
        self._waits = True

    def blocked(self, why: str) -> None:
        """Preservation refused the deletion; retain its reason in the journal."""
        self._outcome = Failed(why)

    def vacancy(self) -> str | None:
        """The page's no-copy case 2: None when the machine's box was read
        and holds nothing (no slot held or reserved, no run directory in its
        run root), else what it holds or why it could not be read. Only a
        None lets a deletion skip its copy (policy.Verdict.shortcut)."""
        return self._fence.vacancy(self._view.machine)

    def finish(self) -> Outcome:
        """Step 6: read the server again at a fresh clock and judge it; on a
        fenced machine read its held slots and live reservations under the
        admission lock, once the fence is found still to hold this
        operation's id; then the call. A held slot or a live reservation
        keeps the server unless `force`; a fence no longer its own always
        does. So does its own fence expired by the box's clock, unless
        `force`: admission reopened during the copy, and a run may have come
        and gone in the gap, its results in no copy (the review of
        cassini-2i57.9's merge). A delete journals its result, and its
        intent stays on the server for the next look to confirm."""
        self._outcome = self._finish()
        if isinstance(self._outcome, Deleted) and self._marked and self._marks is not None:
            self._marked = False
            self._marks.result(self.op, Result.DONE, withdraw=False)
        return self._outcome

    def _finish(self) -> Outcome:
        read = self._read()
        if not isinstance(read, MachineView):
            return read
        name = read.machine.name
        if self._fenced:
            last = self._fence.last_reading(read.machine, self.op)
            if last.lost is not None:
                self._took = self._fenced = self._may_hold = False
                return Kept(f"{name}'s fence is no longer this deletion's: {last.lost}", Reason.FENCE_LOST, read)
            if last.error is not None:
                return Failed(f"{name} kept: {last.error}", read)
            if last.expired is not None and not self._force:
                return Kept(
                    f"{name}'s own fence expired before its last reading ({last.expired}): admission on its "
                    "box reopened during the copy, so the reading cannot vouch for the gap",
                    Reason.FENCE_EXPIRED,
                    read,
                )
            # --force overrides that keep; the caller says what it overrode.
            self.overrode = last.expired
            if last.taken and not self._force:
                return Kept(f"read under its fence, {name} has {_taken(last.taken)}", Reason.READ_AGAIN, read)
        outcome = _deleted(read, self._pool, self._provider, self._rule, self._clock())
        if isinstance(outcome, Deleted):
            # The fence went with the machine.
            self._took = self._fenced = self._may_hold = False
        else:
            self.overrode = None
        return outcome


def control_expiry(
    server: CloudServer,
    pool: Pool,
    provider: CloudMutator,
    clock: Clock,
    *,
    control_observations: ControllerObservations,
    permanent_names: frozenset[str] = frozenset(),
) -> Outcome:
    """Provider-only deadline enforcement through the one deletion authority.

    It shares short per-resource coordination with deadline publication and
    rechecks provider identity, ownership and deadline. No SSH, Docker, archive,
    snapshot or main reconciliation lock can hold an expired deadline here.
    """
    try:
        with control_observations.hold(pool, server) as observation:
            listed = provider.list_servers(Selector.of(FleetValue.EPHEMERAL, pool.name))
            fresh = next((s for s in listed if s.id == server.id and not s.gone), None)
            if fresh is None:
                return Kept("resource is no longer listed as this pool's", Reason.NOT_LISTED)
            if fresh.created_at != server.created_at:
                return Kept("provider resource identity changed since planning", Reason.IDENTITY_CHANGED)
            at = clock()
            facts = policy.ControlFacts(
                owned=labelled(fresh.labels, FleetValue.EPHEMERAL, pool.name),
                permanent=fresh.name in permanent_names,
                created_at=fresh.created_at,
                observed_at_stamp=observation.read(),
            )
            verdict = policy.control_expiry(facts, pool.timeouts, at)
            if verdict.action is not policy.Action.DELETE:
                return Kept(verdict.reason, Reason.READ_AGAIN, at=at, verdict=verdict)
            why = _call(fresh, pool, provider, verdict.rule.value)
            return Failed(why) if isinstance(why, str) else Deleted(fresh, at, termination=why)
    except ControlBusy as exc:
        return Kept(str(exc), Reason.CONTROL_BUSY)
    except Exception as exc:  # noqa: BLE001 -- every provider failure is reported
        return Failed(describe(exc))


def deletion(
    view: MachineView,
    pool: Pool,
    provider: CloudMutator,
    probe: MachineProbe,
    fence: MachineFence,
    clock: Clock,
    *,
    rule: policy.Rule,
    marks: Marks | None = None,
) -> Deletion:
    """A reconcile rule's deletion: it goes on only while a fresh verdict
    deletes the server by `rule`. `marks` records its intent."""

    def judge(fresh_view: MachineView, at: datetime) -> Kept | None:
        fresh = policy.decide(server_facts(fresh_view), pool.timeouts, at)
        if fresh.action is policy.Action.DELETE and fresh.rule is rule:
            return None
        why = f"read again before the delete, it reads {fresh_view.state.value}: {fresh.reason}"
        return Kept(why, Reason.READ_AGAIN, fresh_view, at, fresh)

    return Deletion(view, pool, provider, probe, fence, clock, judge, rule.value, marks=marks)


def killing(
    view: MachineView,
    pool: Pool,
    provider: CloudMutator,
    probe: MachineProbe,
    fence: MachineFence,
    clock: Clock,
    *,
    force: bool,
    marks: Marks | None = None,
) -> Deletion:
    """An operator's kill: it goes on only while policy.kill_refusal() at
    the fresh clock refuses nothing. `force` relaxes that verdict and the
    last reading's keep of a held or reserved slot, never a reading, a
    fence, or another operation's draining intent. `marks` records its
    intent."""

    def judge(fresh_view: MachineView, at: datetime) -> Kept | None:
        refusal = policy.kill_refusal(server_facts(fresh_view), force, at, PLACEMENT_WINDOW_S)
        # The kill policy's own code: a fresh verdict, as reconcile's is.
        return None if refusal is None else Kept(refusal.why, refusal.code, fresh_view, at)

    rule = "kill --force" if force else "kill"
    return Deletion(view, pool, provider, probe, fence, clock, judge, rule, force=force, marks=marks)


def delete_builder(server: CloudServer, pool: Pool, provider: CloudMutator, clock: Clock, *, own: bool) -> Outcome:
    """Delete a builder of `pool`: one past its bake (the sweep's, and a
    bake's of a killed bake's builder), or with `own`, the calling bake's
    own. No run is ever placed on a builder, so the gate lists the pool's
    builders again and probes nothing; a stale one must still be stale at
    `clock()`, and either must still be listed as the pool's builder."""
    now = clock()
    try:
        listed = provider.list_servers(Selector.of(FleetValue.BUILDER, pool.name))
    except Exception as exc:  # noqa: BLE001 -- reported per builder, never swallowed
        return Failed(f"the pool's builders could not be listed again: {describe(exc)}")
    fresh = next((s for s in listed if s.id == server.id), None)
    if fresh is None or not labelled(fresh.labels, FleetValue.BUILDER, pool.name):
        return Kept(
            f"no longer listed as pool {pool.name}'s builder: deleted or relabelled since it was read",
            Reason.NOT_LISTED,
        )
    provisional = own and server.billing_dimensions.get("created-at-basis") == "observed-create-response"
    if fresh.name != server.name or (fresh.created_at != server.created_at and not provisional):
        return Kept("provider resource identity changed since planning", Reason.IDENTITY_CHANGED)
    if not own and not stale_builder(fresh, pool.name, now):
        return Kept(
            f"read again at {policy.at(now)}, a bake may still own it: its deadline has not passed", Reason.READ_AGAIN
        )
    refused = _call(fresh, pool, provider, "the bake's own builder" if own else "stale builder")
    return Failed(refused) if isinstance(refused, str) else Deleted(fresh, now, termination=refused)
