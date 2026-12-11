"""The run-slot semaphore. Kept `flock`; fixed what was built around it.

The two-slot cap is a measured throughput policy, not an accident, and `flock`
is the right primitive for it: the kernel releases the lock when the holder
dies, which is exactly the crash-recovery story wanted here. No queue daemon,
no external lock service, and no heartbeat earns its complexity against that.
§6 of the design doc says keep it, and this module does.

## What was actually broken

The bash acquires a slot with:

    exec {sfd}>"$_base/.slots/sa-slot-$i"

and `>` creates the file when it is missing. So slot files were created at
RUNTIME, owned by whichever identity arrived first. A root-context run creating
`sa-slot-0` as root then permanently EACCES-blocks every other identity from
that slot — forever, because while `flock` is advisory, `open()` is not.

The fix is not a better lock. It is removing the runtime path's ability to
create a slot file at all:

  * `provision()` makes them once, group-writable, deliberately.
  * `acquire()` opens **without `O_CREAT`**. A missing slot is an error that
    says "provision first", not a silently-created landmine.

## Why acquisition moved out of bash

The bash version carried a real scar in its comments: `exec {sfd}>...` only
binds `$sfd` on success, so a failed open left it unset and the next line died
under `set -u` with "sfd: unbound variable" — a confusing second error that
crashed the run instead of trying the next slot. `fcntl.flock` has no such
sharp edge, and the acquisition is testable, including the SIGKILL path.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import NamedTuple

SLOTS_DIR = ".slots"
CAP_NAME = ".cap"

# cassini-qwv9: WORLD-writable, not merely group-writable -- group-writable
# was the first attempt and measurably insufficient. A rootless Docker
# container's user namespace maps ONLY the invoking identity's own uid (0
# inside the container <-> that identity's real uid on the host); a file
# owned by a DIFFERENT real identity is outside that mapping entirely and
# collapses to the kernel's overflow id (65534, "nobody") from the
# container's point of view -- confirmed live: a supervisor running as a
# second real identity (uid=0/gid=0/groups=[0] inside its own container) saw
# a slot file provisioned by the first identity as uid=65534/gid=65534, group
# `ci` included, and PermissionError'd on it anyway. No host-side Unix group
# can fix this -- the container's namespace cannot evaluate group membership
# for an id it does not know exists. "Other" is the only permission class a
# namespace-unaware, unmapped identity is ever evaluated against, so it is
# the only one that can actually be shared across identities under rootless
# Docker. The runtime auto-create bug this module's own docstring describes
# is still closed regardless of mode: provision() is still the only creator,
# acquire() still never creates a file.
SLOT_MODE = 0o666
DIR_MODE = 0o777


class SlotsNotProvisioned(RuntimeError):
    """A slot file is missing. Deliberately fatal rather than self-healing.

    Creating it here is precisely the bug this module exists to prevent: the
    file would be owned by whoever happened to run first, and every other
    identity would be locked out of that slot permanently.
    """


class SlotAcquisitionError(RuntimeError):
    """Base class for a typed reason `acquire()` could not hand out a slot.

    Never raised directly — always one of the subclasses below. Existed
    because a bare `except OSError: continue` around `os.open()` used to
    collapse two entirely different situations into one: a slot genuinely held
    by someone else right now (SlotsBusy — waiting can fix this) and a slot
    this identity can never open (SlotsPermissionDenied — waiting cannot fix
    this, ever). Treating both as "busy" made the second one queue forever,
    narrating a wait that could never end.
    """


class SlotsBusy(SlotAcquisitionError, TimeoutError):
    """Every slot was held by someone else for this attempt.

    Ordinary contention: another identity's own release, or `wait=True`'s own
    polling, can resolve this. Subclasses `TimeoutError` so existing
    `except TimeoutError` callers (and `wait=False` call sites written before
    this type existed) keep working unchanged.
    """


class SlotsPermissionDenied(SlotAcquisitionError, PermissionError):
    """This identity cannot open ANY of the box's slot files — not "busy",
    permanently unopenable.

    Raised the moment a full pass over every slot finds every `os.open()` in
    it failed with EACCES/EPERM, regardless of `wait` — retrying changes
    nothing about who owns these files, so looping (`wait=True`'s default) or
    reporting a timeout (`wait=False`) both misdescribe the failure as
    temporary contention when it is not. This is the exact "wrong identity
    owns this slot file" failure the module docstring above describes:
    provision() now assigns correct ownership up front, but a box carrying
    leftover mis-owned slot files from before that fix (or a genuinely
    different identity) can still hit it.

    A SINGLE slot being unopenable is not enough to raise this — another slot
    this identity CAN open still makes waiting worthwhile, so that case falls
    through to the ordinary busy/contention path below instead.
    """


def slot_paths(base: str, count: int) -> list[str]:
    return [_slot_path(base, i) for i in range(count)]


def set_cap(base: str, count: int) -> int | None:
    """Change the box's cap DELIBERATELY. Returns the previous value.

    provision() writes the cap first-writer-wins, so a run cannot silently
    redefine the box's policy — right, and it left no supported way to change it
    at all. A user raised REMOTE_TEST_MAX from 2 to 5 and nothing happened: the
    .cap file written days earlier still admitted 2, and the disagreement was
    reported only into a supervisor's own logs, which is not where someone who
    edited a default would look.

    An explicit command is not the thing first-writer-wins exists to prevent.
    That guards against a RUN redefining policy as a side effect; this is a
    person changing it on purpose.
    """
    previous = recorded_cap(base)
    d = os.path.join(base, SLOTS_DIR)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".cap-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(f"{count}\n")
        os.chmod(tmp, SLOT_MODE)
        os.replace(tmp, cap_path(base))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    # Slots must EXIST to be acquired — acquire() opens without O_CREAT on
    # purpose. Raising the cap without provisioning would hand out a number the
    # box cannot honour.
    provision(base, count=count)
    return previous


def cap_path(base: str) -> str:
    return os.path.join(base, SLOTS_DIR, CAP_NAME)


def recorded_cap(base: str) -> int | None:
    """The cap this box was provisioned with, or None if it predates the record."""
    try:
        with open(cap_path(base)) as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def provision(base: str, *, count: int) -> None:
    """Create the slot files once, with the right permissions. Idempotent.

    Never truncates: re-provisioning while a run holds a slot must not destroy
    state underneath it, which is how the original bug did its damage.

    Also records the cap, ONCE. The number of concurrent runs a box allows is a
    property of the box, but it was arriving per-run from REMOTE_TEST_MAX, so
    two runs could hold different beliefs about how big the semaphore was and
    neither could see the other. First writer wins: a later run with a different
    environment must not silently rewrite box policy, and lowering the cap
    should be a deliberate act on the box rather than a variable in a shell.
    """
    d = os.path.join(base, SLOTS_DIR)
    os.makedirs(d, exist_ok=True)
    try:
        os.chmod(d, DIR_MODE)
    except PermissionError:
        pass  # someone else provisioned it; their mode stands

    cap = cap_path(base)
    if not os.path.exists(cap):
        # Written via a temp file: a half-written cap that still parses would
        # be a third, wrong opinion about the semaphore's size.
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".cap-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(f"{count}\n")
            os.chmod(tmp, SLOT_MODE)
            os.replace(tmp, cap)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    for path in slot_paths(base, count):
        # O_CREAT without O_TRUNC: bring it into existence, never empty it.
        fd = os.open(path, os.O_RDWR | os.O_CREAT, SLOT_MODE)
        try:
            os.fchmod(fd, SLOT_MODE)
        except PermissionError:
            pass
        finally:
            os.close(fd)


# --- Reservations (cassini-9rx5.43, cassini-2i57.3) ---------------------------
#
# A full run placed on the fleet chooses its machine minutes before its
# supervisor flocks a slot there: the sync and the launch come first, and the
# placement read the slot as free from the runs it saw live. Until the
# supervisor runs, nothing on the box says the slot is spoken for, so every
# placement in that window chose the same one, and the semaphore above let one
# run and queued the rest. Found live: three runs placed in one second on one
# server with one slot, two of them queued ("all 5 run-slots busy — queued").
#
# So `cassini run` reserves the slot on the box before it syncs. The
# reservation is a file per slot, `sa-reservation-<i>`, holding the run id and
# the box's time it was taken. The run's supervisor adopts its own reservation
# (flocks the slot, removes the file) rather than acquiring a slot anew. A
# reservation whose run never starts holds the slot for RESERVATION_TTL_S at
# most, by the box's clock, read at the reader's own time. The file records
# identity and time; how long it holds is this code's, not the file's.
#
# cassini-2i57.3: whether a run gets a slot is decided in one place, _admit(),
# for both the reservation `cassini run` takes (reserve()) and the
# supervisor's acquire(): the two used to decide it separately, which is the
# shape of the bug the reservation fixes. A slot is free only when no
# supervisor holds its flock and no other run's live reservation names it
# (Reservation.blocks, read in _claim). Every decision that reads a
# reservation runs under the box's admission lock, a flock on `.slots`
# itself, so two takers at the same instant decide one after the other, and a
# reservation is written, judged and removed only under it. A supervisor holds
# only its slot's flock for the length of its run.
#
# A reservation is admitted against the placed machine's own limit (its
# max_runs, a pool's runs_per_server), never the box's `.cap`: the owner's
# slot count is a hard stop, and worker-a-vm's box has five slot files for a
# machine that takes one run. The cap says how many slot files there are; the
# limit says how many of them may be taken before the box refuses.
#
# cassini-2i57.22: so is the slot the run's supervisor takes. The limit
# travels with the run (`cassini run` hands it to the launch, which puts it
# in the supervisor's environment), so a placed run whose reservation
# expired, or was never taken, still does not start beside another run past
# its machine's limit.
#
# cassini-2i57.59: a run its caller pinned (REMOTE_TEST_HOST) to a machine
# the fleet configuration names reserves here too, against that machine's
# limit, and carries it to its supervisor; `cassini run` refuses the run
# when this refuses its reservation, since a pinned run goes nowhere else
# and is never queued. A run pinned to any other host, or with no fleet,
# carries none: the cap decides.
#
# This module is also the script that takes it: `cassini run` pipes this very
# file to `python3 -` on the box (cassini/boxslots.py), where cassini may
# not be installed yet, so it imports nothing but the standard library and
# `main()` below is its command line, answering in one JSON line that
# parse_reply() reads back. One definition, run in both places.
#
# cassini-2i57.25: every look of the fleet reads the box's run slots through
# the same script, its read-only `list` verb (listing()): which slots a live
# reservation names, which a supervisor's flock holds, and which are
# unusable. A failed listing is the reader's incomplete reading, never
# "nothing reserved".
#
# A flock says that a slot is held, not by whom. So a supervisor that knows
# its run id and kind records them for the slot it holds, in
# `sa-holder-<i>` (Held), written under the admission lock and flocked by
# the holder for as long as it holds the slot: a record outlives a holder
# that was killed only as an unlocked file, which no reader trusts. A held
# slot then names its run, and a full run's admission against its machine's
# limit counts full runs only, never a slice (_Taken.counts); the box's
# `.cap`, the slot files there are, still bounds every supervisor.
#
# A supervisor whose slots.py predates feature/fleet's merge to main
# (e79f4e2) records nothing. A box runs one when a launch built its image
# from a source cache that could not refresh (srccache.py, cassini-2i57.68).
# Its held slot reads its run and kind as unknown, and an unknown holder
# counts against a full run's limit as a full run does (unknown is never
# free), so a slice it holds on a machine that takes one full run makes a
# placed full run's reservation go elsewhere.

# How long a reservation holds a slot for a run that has not started. It
# spans the sync, the box's cassini install and the supervisor image build
# that come before the supervisor adopts it (seconds to a few minutes; the
# run's own image build comes after). Too short loses a slow start's slot to
# another run, which then queues it; too long only makes a dead client's
# slot cost a server for that long, never a queue.
RESERVATION_TTL_S = 15 * 60
RESERVATION_PREFIX = "sa-reservation-"
SLOT_PREFIX = "sa-slot-"
HOLDER_PREFIX = "sa-holder-"
# The kind a slice's supervisor records (cassini.labels.Kind.TEST's value;
# this script imports nothing of cassini's). Every other holder, a full run
# or one whose kind is unknown, counts against a full run's limit.
SLICE_KIND = "test"
# The exit status of the script when the box refuses: every slot taken, the
# machine's limit reached, or the admission lock held past its wait.
BUSY_EXIT = 75
# How long an operation waits for the box's admission lock. A holder holds
# it for one pass over the slot files, milliseconds; one that holds it
# longer is stuck, and the box then answers busy rather than wait on it:
# a refused reservation costs a server, never a queue.
_ADMISSION_WAIT_S = 10.0


class Reservation(NamedTuple):
    """One run slot reserved on the box: the slot, the run it is for, and
    the box's time it was taken. The record in the slot's reservation file
    and the answer to a take, on the box and, through parse_reply(), on the
    client."""

    slot: int
    run_id: str
    taken_at: float

    def expired(self, now: float) -> bool:
        """Past RESERVATION_TTL_S, or more than that ahead of `now` (a box
        clock set back since): either way it no longer holds the slot."""
        age = now - self.taken_at
        return age >= RESERVATION_TTL_S or -age > RESERVATION_TTL_S

    def blocks(self, run_id: str | None, now: float) -> bool:
        """Whether this reservation keeps `run_id` out of its slot at the
        box's time `now`: it is another run's, and live. The one statement
        of it; _claim() is the one place it is asked."""
        return self.run_id != run_id and not self.expired(now)

    def renewable_by(self, run_id: str, now: float) -> bool:
        """Only the named owner can extend this still-live reservation."""
        return self.run_id == run_id and not self.expired(now)

    @classmethod
    def from_json(cls, data: object) -> Reservation:
        """The reservation a JSON object records; ValueError for anything
        that is not one."""
        if not isinstance(data, dict) or set(data) != set(cls._fields):
            raise ValueError(f"not a reservation: {data!r}")
        slot, run_id, taken_at = data["slot"], data["run_id"], data["taken_at"]
        if type(slot) is not int or not isinstance(run_id, str) or not run_id:
            raise ValueError(f"not a reservation: {data!r}")
        if isinstance(taken_at, bool) or not isinstance(taken_at, (int, float)):
            raise ValueError(f"not a reservation: {data!r}")
        return cls(slot, run_id, float(taken_at))


class Held(NamedTuple):
    """One run slot a supervisor holds, and the run id and kind
    (cassini.labels.Kind's value) its holder recorded for it: the record in
    `sa-holder-<i>`, and a held slot in a listing, where both are None when
    the holder recorded nothing (cassini-2i57.25)."""

    slot: int
    run_id: str | None
    kind: str | None

    @property
    def counts(self) -> bool:
        """Whether this holder counts against a full run's machine limit:
        any holder not recorded as a slice."""
        return self.kind != SLICE_KIND

    @classmethod
    def from_json(cls, data: object) -> Held:
        """The held slot a JSON object records; ValueError for anything
        that is not one."""
        if not isinstance(data, dict) or set(data) != set(cls._fields):
            raise ValueError(f"not a held slot: {data!r}")
        slot, run_id, kind = data["slot"], data["run_id"], data["kind"]
        if type(slot) is not int or not all(value is None or isinstance(value, str) for value in (run_id, kind)):
            raise ValueError(f"not a held slot: {data!r}")
        return cls(slot, run_id or None, kind or None)


class Unusable(NamedTuple):
    """One run slot a listing found unusable, and why: its file is missing
    (docs/architecture/fleet-state.md, "Run slot"). Counted neither free nor
    taken, as _admit() counts it. A slot file the listing cannot open is no
    unusable slot but a listing that fails (listing())."""

    slot: int
    why: str

    @classmethod
    def from_json(cls, data: object) -> Unusable:
        """The unusable slot a JSON object records; ValueError for anything
        that is not one."""
        if not isinstance(data, dict) or set(data) != set(cls._fields):
            raise ValueError(f"not an unusable slot: {data!r}")
        slot, why = data["slot"], data["why"]
        if type(slot) is not int or not isinstance(why, str):
            raise ValueError(f"not an unusable slot: {data!r}")
        return cls(slot, why)


class Listing(NamedTuple):
    """The box's run slots that are not free, by slot (listing()): every
    slot a supervisor holds, every live reservation, and every slot that is
    unusable. A slot can be both held and reserved: a supervisor that takes
    no admission lock (an older one) can flock a slot another run reserved."""

    held: tuple[Held, ...]
    reserved: tuple[Reservation, ...]
    unusable: tuple[Unusable, ...] = ()

    @classmethod
    def from_json(cls, data: object) -> Listing:
        """The listing a JSON object records; ValueError for anything that
        is not one."""
        if not isinstance(data, dict) or set(data) != set(cls._fields):
            raise ValueError(f"not a listing: {data!r}")
        held, reserved, unusable = data["held"], data["reserved"], data["unusable"]
        if not all(isinstance(part, list) for part in (held, reserved, unusable)):
            raise ValueError(f"not a listing: {data!r}")
        return cls(
            tuple(Held.from_json(item) for item in held),
            tuple(Reservation.from_json(item) for item in reserved),
            tuple(Unusable.from_json(item) for item in unusable),
        )

    def as_json(self) -> dict[str, list[dict[str, object]]]:
        return {name: [item._asdict() for item in getattr(self, name)] for name in self._fields}


# --- The deletion fence (cassini-2i57.9) -------------------------------------
#
# The fleet's delete gate fences a machine before it copies and deletes it
# (docs/architecture/fleet-state.md, "Delete gate"): `.slots/draining`, a
# file holding the operation's id, its creation time and its expiry, both by
# the box's clock. While a live fence is present, admission (_admit) refuses
# every reservation and every acquire, so no run is admitted between the
# gate's first reading under the fence and its delete. Admission ignores an
# expired fence; the gate's last step (last_reading) then finds its own fence
# expired and keeps the server, since what was admitted in that gap may have
# come and gone.
#
# The fence has one owner. It is created exclusively and whole (a temporary
# file linked to its name), under the admission lock, and only the operation
# whose id it holds removes it (unfence). A fence call that finds another
# operation's live fence is refused; past its expiry the fence is replaced,
# under the lock. At its last step the gate checks, under the lock, that the
# fence still holds its own id, and reads the held slots and live
# reservations.
#
# MIXED VERSIONS: a launch builds the box's supervisor image from the
# client's checkout of origin/main (srccache.py) and rebuilds it when its
# fingerprint differs (images.assert_image_matches_source), so a supervisor
# runs this slots.py and its acquire honours the fence. A client whose cache
# cannot refresh keeps its last checkout (cassini-2i57.68) and can build a
# supervisor whose acquire predates the admission lock and the fence. Such a
# supervisor can still acquire a slot on a fenced box when its run carries
# no reservation: a run pinned to a host outside the fleet, a placed run
# whose reservation went unanswered, or one whose reservation lapsed. The
# gate's last reading keeps a server such a run acquired on, and a run that
# acquires between that reading and the delete call is not stopped.

FENCE_NAME = "draining"


class Fence(NamedTuple):
    """A deletion's fence on the box: the operation that holds it, and when
    it was taken and expires, by the box's clock."""

    op: str
    created_at: float
    until: float

    def live(self, now: float) -> bool:
        """Whether it still fences the box at the box's time `now`."""
        return now < self.until

    @classmethod
    def from_json(cls, data: object) -> Fence:
        """The fence a JSON object records; ValueError for anything that is
        not one."""
        if not isinstance(data, dict) or set(data) != set(cls._fields):
            raise ValueError(f"not a fence: {data!r}")
        op, created_at, until = data["op"], data["created_at"], data["until"]
        if not isinstance(op, str) or not op:
            raise ValueError(f"not a fence: {data!r}")
        for value in (created_at, until):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"not a fence: {data!r}")
        return cls(op, float(created_at), float(until))


class Vacancy(NamedTuple):
    """What a box holds, for the fleet's no-copy case (cassini-2i57.9): its
    run slots that are not free, and the run directories in its run root.
    A server no look ever read completely is deleted with no copy only when
    both are empty (docs/architecture/fleet-state.md, "Delete gate")."""

    listed: Listing
    runs: tuple[str, ...]

    @property
    def empty(self) -> bool:
        """Nothing held, nothing reserved, and no run directory."""
        return not (self.listed.held or self.listed.reserved or self.runs)

    @classmethod
    def from_json(cls, data: object) -> Vacancy:
        """The vacancy a JSON object records; ValueError for anything that
        is not one."""
        if not isinstance(data, dict) or set(data) != set(cls._fields):
            raise ValueError(f"not a vacancy: {data!r}")
        runs = data["runs"]
        if not isinstance(runs, list) or not all(isinstance(name, str) for name in runs):
            raise ValueError(f"not a vacancy: {data!r}")
        return cls(Listing.from_json(data["listed"]), tuple(runs))

    def as_json(self) -> dict[str, object]:
        return {"listed": self.listed.as_json(), "runs": list(self.runs)}


class FenceLost(RuntimeError):
    """The box's fence no longer holds the operation's id: another
    operation's replaced it, or it is gone. The gate keeps the server, and
    removes no fence."""


class FenceExpired(RuntimeError):
    """The box's fence still holds the operation's id, but expired by the
    box's clock: admission reopened while it was expired, so no reading
    under it can vouch for that gap. The gate keeps the server and removes
    its own fence (the review of cassini-2i57.9's merge)."""


class Reply(NamedTuple):
    """What one run of this script answered: the one JSON line main()
    prints, read back by parse_reply(). A take's reservation or its
    refusal; the reservations a release or a reap removed; the box's taken
    slots a listing found; a fence taken, removed or not, the slots a
    deletion's last reading found, or why its fence is no longer its own;
    what a box holds, for a deletion with no copy."""

    reserved: Reservation | None = None
    refused: str | None = None
    released: tuple[Reservation, ...] = ()
    reaped: tuple[Reservation, ...] = ()
    listed: Listing | None = None
    fenced: Fence | None = None
    unfenced: bool | None = None
    last: Listing | None = None
    lost: str | None = None
    vacancy: Vacancy | None = None
    expired: str | None = None


def parse_reply(out: str) -> Reply:
    """main()'s answer, from what the script printed: its last line, one
    JSON object with one key. ValueError for anything else, a traceback
    included, which the caller reports as it is."""
    lines = out.strip().splitlines()
    if not lines:
        raise ValueError("no reply")
    data = json.loads(lines[-1])
    if not isinstance(data, dict) or len(data) != 1 or next(iter(data)) not in Reply._fields:
        raise ValueError(f"not a reply: {lines[-1]!r}")
    [(key, value)] = data.items()
    if key in ("refused", "lost", "expired"):
        if not isinstance(value, str):
            raise ValueError(f"not a reply: {lines[-1]!r}")
        if key == "refused":
            return Reply(refused=value)
        return Reply(lost=value) if key == "lost" else Reply(expired=value)
    if key == "reserved":
        return Reply(reserved=Reservation.from_json(value))
    if key == "listed":
        return Reply(listed=Listing.from_json(value))
    if key == "last":
        return Reply(last=Listing.from_json(value))
    if key == "fenced":
        return Reply(fenced=Fence.from_json(value))
    if key == "vacancy":
        return Reply(vacancy=Vacancy.from_json(value))
    if key == "unfenced":
        if not isinstance(value, bool):
            raise ValueError(f"not a reply: {lines[-1]!r}")
        return Reply(unfenced=value)
    if not isinstance(value, list):
        raise ValueError(f"not a reply: {lines[-1]!r}")
    removed = tuple(Reservation.from_json(item) for item in value)
    return Reply(released=removed) if key == "released" else Reply(reaped=removed)


def reservation_path(base: str, index: int) -> str:
    return os.path.join(base, SLOTS_DIR, f"{RESERVATION_PREFIX}{index}")


def read_reservation(base: str, index: int) -> Reservation | None:
    """Slot `index`'s reservation, or None. It is written by rename, never in
    place, so one that does not parse, or names another slot, was not written
    here, and holds no slot. A missing file holds none either; any other
    read error raises, since it cannot establish that the slot is free."""
    try:
        with open(reservation_path(base, index)) as fh:
            held = Reservation.from_json(json.load(fh))
    except (FileNotFoundError, ValueError):
        return None
    return held if held.slot == index else None


def _write_reservation(base: str, taken: Reservation) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.join(base, SLOTS_DIR), prefix=".reservation-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(taken._asdict()) + "\n")
        # World-writable like the slot files (SLOT_MODE), for the identity
        # the supervisor's container maps to, which removes it on adoption.
        os.chmod(tmp, SLOT_MODE)
        os.replace(tmp, reservation_path(base, taken.slot))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _drop_reservation(base: str, index: int) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(reservation_path(base, index))


def _reservations(base: str) -> list[Reservation]:
    """Every reservation on the box, by slot."""
    try:
        names = os.listdir(os.path.join(base, SLOTS_DIR))
    except OSError:
        return []
    return [
        held for index in _indices(names, RESERVATION_PREFIX) if (held := read_reservation(base, index)) is not None
    ]


def _indices(names: list[str], prefix: str) -> list[int]:
    """The slot indices the file names of `prefix` among `names` carry, in
    order: `sa-slot-3` is slot 3. ASCII digits only, as int() reads them."""
    tails = (name[len(prefix) :] for name in names if name.startswith(prefix))
    return sorted(int(tail) for tail in tails if tail.isascii() and tail.isdigit())


# --- Who holds a slot (cassini-2i57.25) --------------------------------------


def holder_path(base: str, index: int) -> str:
    return os.path.join(base, SLOTS_DIR, f"{HOLDER_PREFIX}{index}")


def _record_holder(base: str, holder: Held) -> int | None:
    """Record `holder` for its slot, and return the fd that keeps the record
    locked: its holder keeps it open for as long as it holds the slot. The
    record is locked before it takes its name, so no reader finds it
    unlocked while its holder lives. None when it cannot be written: the
    slot is still held, and its holder reads unknown, which counts against
    a full run's limit as a full run does."""
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.join(base, SLOTS_DIR), prefix=".holder-", suffix=".tmp")
    except OSError:
        return None
    try:
        os.write(fd, (json.dumps(holder._asdict()) + "\n").encode())
        # Readable by every identity a reader may be (SLOT_MODE), and
        # replaceable by the next holder's.
        os.fchmod(fd, SLOT_MODE)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.replace(tmp, holder_path(base, holder.slot))
    except BaseException as exc:
        os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        if isinstance(exc, OSError):
            return None
        raise
    return fd


def _drop_holder(base: str, index: int, fd: int) -> None:
    """Remove a holder's record and let go of its lock. Called while the
    slot is still held, so the record removed is never a later holder's."""
    try:
        with contextlib.suppress(OSError):
            os.unlink(holder_path(base, index))
    finally:
        os.close(fd)


def _holder(base: str, index: int) -> Held:
    """Who holds slot `index`: the run and kind its record names while a
    live holder keeps the record locked. Unknown (run id and kind None) when
    there is no record, it does not parse or names another slot, or no
    process holds its lock any more: a holder killed since, whose record
    the next holder replaces, or a holder that records nothing (an older
    supervisor's)."""
    unknown = Held(index, None, None)
    try:
        with open(holder_path(base, index), "rb") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                record = Held.from_json(json.loads(fh.read()))
            else:
                return unknown  # nobody holds it: closing lets go of this lock
    except (OSError, ValueError):
        return unknown
    return record if record.slot == index and record.run_id and record.kind else unknown


# What a refusal calls each kind a holder recorded.
_KIND_WORDS = {SLICE_KIND: "a slice", "run": "a full run"}


def _try_hold(path: str) -> int | None:
    """The slot file at `path`, opened and flocked, or None when another
    holds it. Raises the open's own error (PermissionError for a slot this
    identity cannot open)."""
    fd = os.open(path, os.O_RDWR)  # no O_CREAT, deliberately (module docstring)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _let_go(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _slot_path(base: str, index: int) -> str:
    return os.path.join(base, SLOTS_DIR, f"{SLOT_PREFIX}{index}")


@contextmanager
def _admission(base: str) -> Iterator[None]:
    """The box's admission lock for the block: an exclusive flock on the
    `.slots` directory itself, so there is no file to provision or to own.
    Waited for _ADMISSION_WAIT_S at most; past that, SlotsBusy naming it."""
    lock = os.path.join(base, SLOTS_DIR)
    fd = os.open(lock, os.O_RDONLY)
    try:
        deadline = time.monotonic() + _ADMISSION_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SlotsBusy(
                        f"the box's admission lock ({lock}) stayed held for {_ADMISSION_WAIT_S:.0f}s"
                    ) from None
                time.sleep(0.01)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class _Taken(NamedTuple):
    """A slot _claim() found taken: what takes it, in words, and whether
    that counts against a full run's machine limit (cassini-2i57.25): a
    reservation, which only a placed full run takes, and a holder not
    recorded as a slice."""

    what: str
    counts: bool


def _claim(base: str, index: int, path: str, run_id: str | None, now: float) -> tuple[int, Reservation | None] | _Taken:
    """Slot `index` for `run_id` at the box's time `now`: its fd, flocked,
    and the reservation it carries (this run's own, or one that no longer
    holds it) when the slot is free; else what takes it.

    The one place a reservation is read and judged against a run; _admit()
    asks it of every slot. Raises the open's own error: PermissionError for
    a slot this identity cannot open."""
    fd = _try_hold(path)
    if fd is None:
        holder = _holder(base, index)
        if holder.kind is None:
            return _Taken(f"slot {index}: in use by a run", holder.counts)
        what = _KIND_WORDS.get(holder.kind, f"a run of kind {holder.kind}")
        return _Taken(f"slot {index}: in use by run {holder.run_id}, {what}", holder.counts)
    try:
        held = read_reservation(base, index)
        blocked = held is not None and held.blocks(run_id, now)
    except OSError as exc:
        # An unreadable reservation may belong to a run still syncing.
        # Count it as taken, including against the machine's run limit.
        _let_go(fd)
        return _Taken(f"slot {index}: cannot read reservation {reservation_path(base, index)}: {exc}", True)
    except BaseException:
        _let_go(fd)
        raise
    if held is not None and blocked:
        _let_go(fd)
        return _Taken(f"slot {index}: reserved by run {held.run_id} {now - held.taken_at:.0f}s ago", True)
    return fd, held


def _admit(base: str, count: int, run_id: str | None, *, limit: int, now: float) -> tuple[int, int, Reservation | None]:
    """Whether `run_id` gets one of the box's `count` run slots at the box's
    time `now`, and which: (its index, its fd, flocked, the reservation it
    carried). The one admission, made under the admission lock (_admission),
    that reserve() and acquire() both make.

    Every slot is claimed (_claim). The slot this run's own reservation names
    comes first, then the lowest free one. Refused with SlotsBusy, naming
    what takes each slot, once `limit` slots are taken by full runs
    (reserve() passes the placed machine's own limit; acquire() the limit
    its run carries, the same one, else the box's cap), or when none is
    free; SlotsPermissionDenied when this identity can open none of them.

    cassini-2i57.25: a machine's limit counts full runs, as placement does
    (domain.assess), so a slot a holder recorded as a slice's does not count
    against it; one whose holder recorded nothing does. That no slot is free
    bounds every supervisor, a slice's included: the box's `.cap`.

    cassini-2i57.9: refused with SlotsBusy while a live fence is on the box
    (a deletion is draining it); an expired fence is ignored.
    """
    fenced = read_fence(base)
    if fenced is not None and fenced.live(now):
        raise SlotsBusy(
            f"the box is fenced for a deletion by operation {fenced.op} until {_box_time(fenced.until)} by its clock"
        )
    taken: list[_Taken] = []
    unusable: list[str] = []
    free: list[tuple[int, int, Reservation | None]] = []
    denied = 0
    kept: int | None = None
    try:
        for index, path in enumerate(slot_paths(base, count)):
            try:
                claim = _claim(base, index, path, run_id, now)
            except PermissionError:
                # Only fatal below if every slot is: one mis-owned slot
                # beside others this identity can open is ordinary contention.
                denied += 1
                unusable.append(f"slot {index}: cannot be opened by this identity")
                continue
            except FileNotFoundError:
                unusable.append(f"slot {index}: no slot file")
                continue
            if isinstance(claim, _Taken):
                taken.append(claim)
            else:
                free.append((index, *claim))
        what = "; ".join([t.what for t in taken] + unusable) or "no slot file"
        if count and denied == count:
            raise SlotsPermissionDenied(
                f"cannot open any of {count} run-slot file(s) under {os.path.join(base, SLOTS_DIR)}: permission "
                "denied for every one. This identity does not own them and waiting will never change that — "
                "check who provisioned them."
            )
        if not free:
            raise SlotsBusy(f"all {count} run slot(s) taken: {what}")
        if sum(1 for t in taken if t.counts) >= limit:
            raise SlotsBusy(f"the machine's limit of {limit} run(s) is reached: {what}")
        own = [slot for slot in free if slot[2] is not None and slot[2].run_id == run_id]
        chosen = (own or free)[0]
        kept = chosen[1]
        return chosen
    finally:
        for _, fd, _ in free:
            if fd != kept:
                _let_go(fd)


def reserve(base: str, run_id: str, *, count: int, limit: int, now: float | None = None) -> Reservation:
    """Reserve one of the box's run slots for `run_id`, and return it.

    Admitted (_admit) against `limit`, how many runs the machine `cassini
    run` placed this one on takes at once, never the box's cap; written while
    holding the slot's flock and the admission lock. `count` only provisions
    a box that records no cap, as the supervisor's own provision() would; the
    box's recorded cap says which slot files there are. A fleet server's
    cloud-init records the cap but makes no slot file, so the slots are
    provisioned first.

    Raises SlotsBusy, naming what takes each slot, when the box refuses, and
    SlotsPermissionDenied when this identity can open none of them.
    """
    if not run_id:
        raise ValueError("a reservation names its run")
    now = time.time() if now is None else now
    box_cap = recorded_cap(base)
    count = box_cap if box_cap is not None else count
    provision(base, count=count)
    with _admission(base):
        index, fd, _ = _admit(base, count, run_id, limit=limit, now=now)
        try:
            taken = Reservation(index, run_id, now)
            _write_reservation(base, taken)
        finally:
            _let_go(fd)
    return taken


def renew(base: str, run_id: str, *, until: float | None = None, now: float | None = None) -> Reservation:
    """Extend only this run's still-live reservation, never acquire a new slot.

    Preparation may outlast one TTL. A live client renews its own reservation;
    an expired, reassigned, adopted or fenced reservation is refused atomically.
    A delayed heartbeat can therefore never resurrect a dead reservation.
    """
    when = time.time() if now is None else now
    with _admission(base):
        if until is not None and when >= until:
            raise SlotsBusy("the preparation renewal deadline passed on the box")
        fenced = read_fence(base)
        if fenced is not None and fenced.live(when):
            raise SlotsBusy("the box is fenced; the preparation reservation was not renewed")
        own = next((held for held in _reservations(base) if held.renewable_by(run_id, when)), None)
        if own is None:
            raise SlotsBusy(f"run {run_id} has no live preparation reservation to renew")
        fd = _try_hold(_slot_path(base, own.slot))
        if fd is None:
            raise SlotsBusy(f"slot {own.slot} is held; its reservation was not renewed")
        try:
            renewed = Reservation(own.slot, run_id, when)
            _write_reservation(base, renewed)
        finally:
            _let_go(fd)
        return renewed


def _drop_if(base: str, wanted: Callable[[Reservation], bool]) -> list[Reservation]:
    """Remove every reservation on the box that `wanted` picks, under the
    admission lock, and return them. A box never provisioned holds none."""
    if not os.path.isdir(os.path.join(base, SLOTS_DIR)):
        return []
    with _admission(base):
        gone = [held for held in _reservations(base) if wanted(held)]
        for held in gone:
            _drop_reservation(base, held.slot)
    return gone


def release(base: str, run_id: str) -> list[Reservation]:
    """Remove `run_id`'s reservation, for a run that will not start after
    all; returns what it removed."""
    return _drop_if(base, lambda held: held.run_id == run_id)


def reap_reservations(base: str, *, now: float | None = None) -> list[Reservation]:
    """Remove every reservation past its TTL at the box's time `now`;
    returns what each was."""
    when = time.time() if now is None else now
    return _drop_if(base, lambda held: held.expired(when))


def _hold(
    base: str, count: int, run_id: str | None, now: float, limit: int | None, kind: str | None = None
) -> tuple[int, int, Reservation | None, int | None]:
    """acquire()'s admission: a slot flocked for the run, and the reservation
    it carried (this run's own, adopted, or an expired one) removed, inside
    the admission lock and while the fd is held, so a removal that raises
    lets go of the slot rather than leaving it flocked (PP-05). Admitted
    against `limit`, the run's own, or the box's cap when it carries none.

    cassini-2i57.25: a run that names its id and `kind` records them for the
    slot (_record_holder), under the same lock; the last item is the fd that
    keeps the record locked, or None when nothing was recorded."""
    with _admission(base):
        index, fd, held = _admit(base, count, run_id, limit=count if limit is None else limit, now=now)
        try:
            if held is not None:
                _drop_reservation(base, index)
            recorded = _record_holder(base, Held(index, run_id, kind)) if run_id and kind else None
        except BaseException:
            _let_go(fd)
            raise
    return index, fd, held, recorded


@contextmanager
def acquire(
    base: str,
    *,
    count: int,
    wait: bool = True,
    poll: float = 5.0,
    on_wait: Callable[[float], None] | None = None,
    on_conflict: Callable[[str], None] | None = None,
    reservation: str | None = None,
    on_adopt: Callable[[str], None] | None = None,
    now: Callable[[], float] | None = None,
    limit: int | None = None,
    kind: str | None = None,
) -> Iterator[int]:
    """Hold one of `count` slots for the duration of the block. Yields its index.

    Opens WITHOUT O_CREAT — that omission is the fix. Raises
    SlotsNotProvisioned if the slots do not exist, rather than creating one.

    With `wait=False`, raises SlotsBusy (a TimeoutError) instead of queueing,
    which is what tests and any "is there capacity right now" caller want.
    That is ordinary contention: some other identity holds every slot right
    now, and it can change on its own. SlotsPermissionDenied is a different
    failure and is raised regardless of `wait` — this identity cannot open
    ANY of the slot files at all, which no amount of waiting fixes, so a
    caller must not treat it as "try again later" the way it treats
    SlotsBusy.

    `on_wait` is called once per poll cycle with the seconds waited so far, and
    ONLY while actually queued. A run that waits silently is indistinguishable
    from a hung one — a supervisor container sat 20 minutes with empty logs,
    perfectly healthy, looking dead. A callback rather than a print keeps this
    module free of a logging policy: the supervisor narrates to stdout, tests
    collect into a list, and neither dictates to the other.

    cassini-9rx5.43, cassini-2i57.3: `reservation` is the run id a
    reservation may name. The slot is admitted where reserve() admits one
    (_admit), so the two never disagree about what is free: a slot another
    run's live reservation names is taken, the slot this run's own names
    comes first and is adopted (`on_adopt` says so) and never a second, and
    an expired one (by `now`, the box's clock) is removed with its slot
    taken. A run that reserved nothing (one pinned to a host outside the
    fleet) acquires as before.

    cassini-2i57.22: `limit` is how many runs the machine the run was placed
    on takes at once, the limit its reservation was admitted against: once
    that many slots are taken the slot is busy (queued, or SlotsBusy with
    `wait=False`), whether or not the run's reservation is still there.
    A run pinned to a fleet machine carries that machine's limit too
    (cassini-2i57.59). None, for a run pinned to any other host: the box's
    cap.

    cassini-2i57.25: `kind` is the run's cassini.labels.Kind value. With it
    and `reservation`, the slot's holder record names the run and its kind
    for as long as the block holds the slot, so the box's listing names the
    run, and a full run's admission does not count a slice's slot against
    its machine's limit. Without either, the slot is held unnamed, as by
    a supervisor older than the holder record, and counts as a full run's.
    """
    clock = now if now is not None else time.time
    box_cap = recorded_cap(base)
    if box_cap is not None and box_cap != count:
        # The box wins. Not because it is more likely to be right, but because
        # it is the only opinion BOTH runs can see -- which is the whole point.
        if on_conflict is not None:
            on_conflict(
                f"slot cap disagreement: this run wants {count}, the box was provisioned with "
                f"{box_cap} (see {cap_path(base)}). Using {box_cap}."
            )
        count = box_cap

    paths = slot_paths(base, count)
    missing = [p for p in paths if not os.path.exists(p)]
    if missing:
        raise SlotsNotProvisioned(
            f"missing slot file(s): {missing}. Run provision() once — acquisition must never create them, "
            f"or the first identity to run owns them and locks the others out."
        )

    started = time.monotonic()
    while True:
        try:
            # SlotsPermissionDenied is not SlotsBusy: every slot, not just
            # one, failed to open for this identity, and waiting cannot
            # change file ownership, so it fails loudly and immediately,
            # wait=True or not, instead of looping forever.
            index, fd, held, recorded = _hold(base, count, reservation, clock(), limit, kind)
            break
        except SlotsBusy:
            if not wait:
                raise
        if on_wait is not None:
            on_wait(time.monotonic() - started)
        time.sleep(poll)
    try:
        if held is not None and held.run_id == reservation and on_adopt is not None:
            on_adopt(f"slot {index} adopted from the reservation cassini run made for run {reservation}")
        yield index
    finally:
        # The kernel would release this anyway when the fd closes — including
        # on SIGKILL, which is the point of using flock. This is tidiness,
        # not the mechanism. The record goes first, while the slot is held.
        try:
            if recorded is not None:
                _drop_holder(base, index, recorded)
        finally:
            _let_go(fd)


def listing(base: str, *, now: float | None = None) -> Listing:
    """The box's run slots that are not free at the box's time `now`
    (cassini-2i57.25): every slot a supervisor holds, named by its live
    holder's record or unknown (_holder), every reservation that still
    holds its slot, and every slot whose file is missing, which is unusable
    (docs/architecture/fleet-state.md, "Run slot": counted neither free nor
    taken; nothing can hold a file that does not exist).

    Read-only: it writes nothing, and it reads under the admission lock, so
    it sees what the next admission would see and changes no admission's
    decision. It still takes locks for a moment, the admission lock and a
    non-blocking flock of each slot file to learn whether a supervisor
    holds it, as _claim() does; a supervisor that takes no admission lock
    (an older one) can find a slot busy for that moment and look at the
    next one.

    A box with no `.slots`, or no slot file yet, holds nothing: its first
    take makes its slots. Anything else that stops it reading every slot
    raises: a `.slots` it cannot stat or list (a run root it cannot search),
    a slot file this identity cannot open, which another identity's
    supervisor may hold, or a reservation file it cannot read, which may be
    a run still syncing (the coordinator's review of cassini-2i57.25). The
    admission lock held past its wait raises SlotsBusy. A listing that
    cannot vouch for every slot is no listing, never one with nothing
    taken; admission still counts an unopenable slot neither free nor
    taken, since it cannot take it either."""
    directory = os.path.join(base, SLOTS_DIR)
    try:
        os.lstat(directory)
    except (FileNotFoundError, NotADirectoryError):
        # Not there: never provisioned. Any other error (a run root that
        # cannot be searched) raises: it says nothing about the slots.
        return Listing((), ())
    when = time.time() if now is None else now
    with _admission(base):
        return _slots_now(base, when)


def _slots_now(base: str, when: float) -> Listing:
    """listing()'s reading of the box at its time `when`, made under the
    admission lock its caller holds: listing() for a look, last_reading()
    for a deletion's last step."""
    directory = os.path.join(base, SLOTS_DIR)
    names = os.listdir(directory)
    present = set(_indices(names, SLOT_PREFIX))
    # The slots the box's cap names, once any slot file was made: a box
    # with none yet has its slots made by its first take (reserve()).
    cap = recorded_cap(base)
    named = set(range(cap)) if cap is not None and present else set()
    # Reservations first, then held slots: a run's supervisor adopts its
    # reservation by locking the slot and then removing the file, so a
    # reading in this order sees it in one of the two whenever the adoption
    # falls. Held slots first could read the slot free before the lock and
    # the reservation gone after it: a supervisor that takes no admission
    # lock (an older one) does not wait for this reading (the review of
    # cassini-2i57.9's merge).
    found = (_listed_reservation(base, index) for index in _indices(names, RESERVATION_PREFIX))
    reserved = tuple(r for r in found if r is not None and not r.expired(when))
    held: list[Held] = []
    unusable: list[Unusable] = []
    for index in sorted(present | named):
        try:
            fd = os.open(_slot_path(base, index), os.O_RDONLY)
        except FileNotFoundError:
            unusable.append(Unusable(index, "no slot file"))
            continue
        except PermissionError as exc:
            # Admission counts such a slot neither free nor taken, since
            # it cannot take it. A listing cannot vouch that it is free:
            # another identity's supervisor may hold it.
            raise PermissionError(
                f"slot {index} ({_slot_path(base, index)}) cannot be opened by this identity, "
                "so no listing can vouch that it is free"
            ) from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            held.append(_holder(base, index))
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    return Listing(tuple(held), reserved, tuple(unusable))


def fence_path(base: str) -> str:
    return os.path.join(base, SLOTS_DIR, FENCE_NAME)


def read_fence(base: str) -> Fence | None:
    """The box's fence, or None: none there, or one that does not parse,
    which no gate wrote (each writes it whole, by a link) and which fences
    nothing."""
    try:
        with open(fence_path(base)) as fh:
            return Fence.from_json(json.load(fh))
    except (OSError, ValueError):
        return None


def _write_fence(base: str, taken: Fence) -> None:
    """Create the fence file exclusively and whole: written to a temporary
    file and linked to its name, which fails when a fence is there. Called
    under the admission lock, once any fence it replaces is removed."""
    fd, tmp = tempfile.mkstemp(dir=os.path.join(base, SLOTS_DIR), prefix=".fence-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(taken._asdict()) + "\n")
        # Readable by every identity a reader may be, as the slot files are.
        os.chmod(tmp, SLOT_MODE)
        os.link(tmp, fence_path(base))
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def _box_time(seconds: float) -> str:
    """A moment by the box's clock, as a refusal names it."""
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(seconds))


def fence(base: str, op: str, *, ttl_s: float, now: float | None = None) -> Fence:
    """Fence the box for the deletion `op` until `ttl_s` past the box's time
    `now`, and return the fence. Refused with SlotsBusy while another
    operation's fence is live; one that expired, or does not parse, is
    replaced, and `op`'s own is renewed. Under the admission lock, so no
    admission decides between the check and the write."""
    if not op:
        raise ValueError("a fence names its operation")
    when = time.time() if now is None else now
    os.makedirs(os.path.join(base, SLOTS_DIR), exist_ok=True)
    with _admission(base):
        held = read_fence(base)
        if held is not None and held.op != op and held.live(when):
            raise SlotsBusy(f"fenced by operation {held.op} until {_box_time(held.until)} by the box's clock")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(fence_path(base))
        taken = Fence(op, when, when + ttl_s)
        _write_fence(base, taken)
    return taken


def unfence(base: str, op: str) -> bool:
    """Remove the box's fence if the operation `op` holds it, and say
    whether it did. Only its owner removes a fence; another operation's
    stays."""
    if not os.path.isdir(os.path.join(base, SLOTS_DIR)):
        return False
    with _admission(base):
        held = read_fence(base)
        if held is None or held.op != op:
            return False
        os.unlink(fence_path(base))
    return True


def last_reading(base: str, op: str, *, now: float | None = None) -> Listing:
    """The deletion `op`'s last reading of the box at its time `now`, under
    the admission lock: FenceLost unless the fence still holds `op`,
    FenceExpired when it does but expired by the box's clock (admission
    reopened, and what came and went in that gap is in no listing), else
    the box's held slots and live reservations (listing())."""
    when = time.time() if now is None else now
    if not os.path.isdir(os.path.join(base, SLOTS_DIR)):
        raise FenceLost(f"the box holds no fence, not operation {op}'s: it has no {SLOTS_DIR}")
    with _admission(base):
        held = read_fence(base)
        if held is None or held.op != op:
            whose = "no fence" if held is None else f"operation {held.op}'s fence"
            raise FenceLost(f"the box holds {whose}, not operation {op}'s")
        if not held.live(when):
            raise FenceExpired(
                f"operation {op}'s fence expired at {_box_time(held.until)}, {when - held.until:.0f}s before "
                "this reading, by the box's clock"
            )
        return _slots_now(base, when)


def vacancy(base: str, *, now: float | None = None) -> Vacancy:
    """What the box holds at its time `now`, for a deletion with no copy
    (cassini-2i57.9): its slots that are not free (listing(), so the same
    errors raise), and every run directory in the run root `base`, which
    is every entry there but a dot directory (`.slots`, `.locks`). A run
    root that is not there holds none; one that cannot be read raises, and
    the deletion then copies first."""
    listed = listing(base, now=now)
    try:
        names = os.listdir(base)
    except FileNotFoundError:
        names = []
    return Vacancy(listed, tuple(sorted(name for name in names if not name.startswith("."))))


def _listed_reservation(base: str, index: int) -> Reservation | None:
    """Slot `index`'s reservation for a listing: as read_reservation() reads
    it, except that a file which is there and cannot be read raises. It may
    be a run still syncing, so a listing cannot call the slot free."""
    path = reservation_path(base, index)
    try:
        with open(path, "rb"):
            pass
    except FileNotFoundError:
        return None  # removed since the directory was listed
    except OSError as exc:
        raise OSError(f"the reservation of slot {index} ({path}) cannot be read: {exc}") from exc
    return read_reservation(base, index)


def main(argv: list[str] | None = None, now: float | None = None) -> int:
    """The script `cassini run` pipes to `python3 -` on the box (cassini-9rx5.43).

        take BASE RUN_ID COUNT LIMIT   {"reserved": {...}} (exit 0), or {"refused": "<what takes each slot>"}
        release BASE RUN_ID            {"released": [{...}, ...]}: the reservations it removed
        reap BASE                      {"reaped": [{...}, ...]}: the expired reservations it removed
        list BASE                      {"listed": {"held": [...], "reserved": [...], "unusable": [...]}} (read-only)
        fence BASE OP TTL              {"fenced": {...}}, or {"refused": "<whose live fence>"} (cassini-2i57.9)
        last BASE OP                   {"last": {...listing...}}, {"lost": "<whose fence it is now>"}, or
                                       {"expired": "<when OP's own fence expired>"}
        unfence BASE OP                {"unfenced": true|false}: whether OP's own fence was removed
        vacancy BASE                   {"vacancy": {"listed": {...}, "runs": [...]}} (read-only)

    One JSON line, whatever the verb (parse_reply() reads it back); a refusal
    or a lost fence exits BUSY_EXIT. LIMIT is how many runs the placed
    machine takes at once; COUNT only provisions a box that records no cap
    (reserve()). TTL is how long a fence holds, in seconds. `--now` (or
    `now`) is the box's clock in seconds since the epoch; the box's own
    time.time() when neither is given. Any other failure is a traceback and
    a non-zero exit, which the caller reports as it is.
    """
    import argparse

    ap = argparse.ArgumentParser(prog="python3 - (cassini/slots.py)")
    verbs = ap.add_subparsers(dest="verb", required=True)
    take = verbs.add_parser("take")
    take.add_argument("base")
    take.add_argument("run_id")
    take.add_argument("count", type=int, help="the slot files to provision when the box records no cap")
    take.add_argument("limit", type=int, help="how many runs the placed machine takes at once")
    renew_ = verbs.add_parser("renew")
    renew_.add_argument("base")
    renew_.add_argument("run_id")
    renew_.add_argument("--until", type=float, default=None)
    release_ = verbs.add_parser("release")
    release_.add_argument("base")
    release_.add_argument("run_id")
    reap = verbs.add_parser("reap")
    reap.add_argument("base")
    list_ = verbs.add_parser("list")
    list_.add_argument("base")
    fence_ = verbs.add_parser("fence")
    fence_.add_argument("base")
    fence_.add_argument("op")
    fence_.add_argument("ttl", type=float, help="how long the fence holds, in seconds")
    last = verbs.add_parser("last")
    last.add_argument("base")
    last.add_argument("op")
    unfence_ = verbs.add_parser("unfence")
    unfence_.add_argument("base")
    unfence_.add_argument("op")
    vacancy_ = verbs.add_parser("vacancy")
    vacancy_.add_argument("base")
    for verb in (take, renew_, release_, reap, list_, fence_, last, unfence_, vacancy_):
        verb.add_argument("--now", type=float, default=None)
    args = ap.parse_args(argv)
    when = args.now if args.now is not None else now
    answer: dict[str, object]
    try:
        if args.verb == "take":
            taken = reserve(args.base, args.run_id, count=args.count, limit=args.limit, now=when)
            answer = {"reserved": taken._asdict()}
        elif args.verb == "renew":
            answer = {"reserved": renew(args.base, args.run_id, until=args.until, now=when)._asdict()}
        elif args.verb == "release":
            answer = {"released": [held._asdict() for held in release(args.base, args.run_id)]}
        elif args.verb == "list":
            answer = {"listed": listing(args.base, now=when).as_json()}
        elif args.verb == "fence":
            answer = {"fenced": fence(args.base, args.op, ttl_s=args.ttl, now=when)._asdict()}
        elif args.verb == "last":
            answer = {"last": last_reading(args.base, args.op, now=when).as_json()}
        elif args.verb == "unfence":
            answer = {"unfenced": unfence(args.base, args.op)}
        elif args.verb == "vacancy":
            answer = {"vacancy": vacancy(args.base, now=when).as_json()}
        else:
            answer = {"reaped": [held._asdict() for held in reap_reservations(args.base, now=when)]}
    except SlotsBusy as exc:
        print(json.dumps({"refused": str(exc)}))
        return BUSY_EXIT
    except FenceLost as exc:
        print(json.dumps({"lost": str(exc)}))
        return BUSY_EXIT
    except FenceExpired as exc:
        print(json.dumps({"expired": str(exc)}))
        return BUSY_EXIT
    print(json.dumps(answer))
    return 0


LOCKS_DIR = ".locks"


@contextmanager
def wid_lock(base: str, key: str) -> Iterator[None]:
    """Hold an exclusive lock scoped to KEY for the whole block.

    A MUTEX, not the N-slot semaphore above: one lock file per key, and the
    caller decides what the key means (a wid, or a wid narrowed by role/kind).

    `base` MUST already be a directory this process can genuinely `open()` —
    this function does no execution-context resolution of its own, on
    purpose (cassini-djs9/cassini-m2js). It used to be called as
    `wid_lock(base, ...)` where `base` was `run_base()`, the BOX's own
    destination path (e.g. `/srv/sa-runs`) — correct for a docker `-v`
    mount argument, and for `ensure_sidecar()`'s own use (see that
    function's docstring: it only ever runs INSIDE the supervisor container
    ON the box, where that path is the real, bind-mounted host filesystem)
    but NOT correct for `start_run()`, which executes on the ORCHESTRATING
    machine — wherever `cassini run` was invoked from. A real
    `REMOTE_TEST_HOST=worker-a-vm cassini run` on the Mac crashed with
    `OSError [Errno 30] Read-only file system: '/srv'` the one time this
    was tried, because `os.makedirs('/srv/sa-runs/.locks', ...)` ran on the
    Mac, which has no `/srv`. Nothing in a fixture caught it: every test
    stubbed `base` as a real, writable `tmp_path`, so the combination that
    actually crashed — the REAL primitive, given the REAL production call
    site's REAL argument — was never exercised (see cassini-djs9's own
    postmortem notes for the fuller account).

    So this primitive stays dumb, and every call site now names ITS OWN
    resolver instead of reaching for `base`/`run_base()` out of habit:
    `orchestrator_lock_base()` below, for a caller that runs whichever
    machine invoked cassini itself; `lifecycle.mount_root(workdir)`, for a
    caller (like `ensure_sidecar()`) that is guaranteed to be running
    INSIDE the box's own bind-mounted filesystem. Neither resolver is this
    function's business to pick FOR a caller — that would just move the
    same implicit-derivation mistake one function up.

    Deliberately a SECOND primitive rather than `acquire()` reused with
    count=1. `acquire()`'s slot files are a fixed-size pool, provisioned once,
    shared across every caller of a `base`, and it raises SlotsNotProvisioned
    if they are missing — right for "how many may run at once", wrong for a
    lock keyed by an unbounded wid that is legitimately created on first use.

    `O_CREAT` here, unlike `acquire()`'s deliberate omission above — read that
    function's docstring before assuming this is an oversight. The bug
    `acquire()` exists to prevent was two RANKS of one cooperating tool racing
    to create a SLOT file and disagreeing forever about who owned it, under a
    root daemon several identities shared. Every locker under one `base` here
    is already the single identity this module's own docstring says the box
    now runs as (the rootless migration) — OR, for `orchestrator_lock_base()`,
    the single identity that owns this one machine's own cache dir — so a
    lock file created by whoever gets here first is not a landmine, it is
    just first-to-arrive.

    Blocking (`fcntl.LOCK_EX`, no polling, no timeout): a mutex has nothing
    else useful to try while it waits, unlike `acquire()`'s N slots. Released
    by the kernel on a crash or SIGKILL exactly like `acquire()` — the same
    reason it matters here: a launcher or a slice that dies mid-section must
    not wedge every later one behind a lock nobody will ever release.
    """
    d = os.path.join(base, LOCKS_DIR)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{key}.lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT, SLOT_MODE)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def orchestrator_lock_base() -> str:
    """Where a `wid_lock()` guarding THIS ORCHESTRATING PROCESS's own actions
    should live — genuinely local to whichever machine actually invoked
    `cassini run`/`cassini test`, never `base`/`run_base()`/`model.run_root()`.

    Those name a path on the BOX (`/srv/sa-runs`), and passing one straight
    into `wid_lock()` is exactly the mistake cassini-djs9 made: `start_run()`
    executes on the ORCHESTRATING machine (the Mac, `example`, or `cassini-vm`
    itself, whichever one ran `cassini run`), not necessarily on the box that
    path names, so a bare `open()`/`os.makedirs()` against it can hit a
    filesystem that machine does not have — it crashed a real remote
    invocation with `OSError [Errno 30] Read-only file system: '/srv'`.

    `$XDG_CACHE_HOME/cassini/orchestrator-locks`, or
    `~/.cache/cassini/orchestrator-locks` — the same convention `srccache.
    _default_cache_dir()` and `sync._box_stamp_path()` already use for a fact
    that belongs to THIS machine, not the box: a directory under the
    invoking user's own cache dir always exists and is always writable by
    them, on the Mac, on `example`, or on `cassini-vm` alike, which is exactly
    the property `base`/`run_base()` does NOT have off the box.

    Correct for `start_run()`'s per-wid launch lock specifically because
    that race (two `cassini run` invocations of ONE worktree both passing
    main.py's own `is_live()` ATTACH guard before either's supervisor
    exists) only needs to be closed among invocations sharing one
    orchestrating machine's own view of "am I already launching this wid" —
    it is not, and was never meant to be, a lock the BOX's own filesystem
    must witness the way the N-slot semaphore above genuinely must (docker
    itself serializes two `docker run -d --name` calls for the same name;
    what this closes is the window BEFORE either name exists).
    """
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "cassini", "orchestrator-locks")


if __name__ == "__main__":  # the box, running this file as `cassini run` sent it: main() above
    sys.exit(main(sys.argv[1:]))
