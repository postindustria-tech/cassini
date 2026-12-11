"""`cassini run`'s placement: a full run's machine, and its run slot until it launches (cassini-2i57.11).

The use case the review's AR-01 found missing below the transport. Before
it, cassini/main.py composed placement from hooks it handed the service's
wait: a closure that raised typer.Exit inside the service's loop for an
unreadable launch host, another that reserved the slot, a module-global
stamping thread, an ssh writer of its own, and four hand-placed hand-backs
of the reservation, which missed the stamping wait and Ctrl-C (the review's
N-02). Here one `Session` per run owns all of it, and main.py renders what
it yields and maps what it returns to an exit:

    session = placement.Session(boxslots, notify=...)
    with session.hold(run_id) as held:
        placing = session.place(Request(...))
        for event in placing:      # typed progress, rendered
            ...
        outcome = placing.outcome  # Placed, Refused, TimedOut or NotPlaced
        ...sync, launch...
        held.adopted()             # the run's supervisor adopts the slot

Each look, in order:

1. **List.** service.place() takes one snapshot through the run's
   FleetContext. The fleet's ssh configuration is rewritten from the
   listing before any machine is read (service.write_ssh_report, through
   inventory's `on_listed`, cassini-9rx5.36), so every machine placement can
   choose is reachable by its alias, and again after every server the wait
   creates (cassini-9rx5.25).
2. **Choose.** domain.place(): the machine this worktree's last full run
   went to, when the run fits it (the owner's rerun affinity), then the
   permanent machines and the pools in order.
3. **Refuse** when the machine the worktree's last full run went to cannot
   be read (cassini-9rx5.12): its run may still be live there. Nothing is
   reserved or stamped first.
4. **Reserve** the chosen slot on the machine's box under the run's id,
   through the BoxSlots port (ports.BoxSlots; cassini/boxslots.py, which
   names the machine, cassini-2i57.10). A box that refuses counts the
   machine full, and the look chooses again from the same snapshot
   (cassini-9rx5.43); one that cannot be asked is passed over too: unknown admission
   never authorizes a launch (cassini-1sq6.2).
5. **Stamp** the look's clocks (reconcile.stamp_placement, cassini-9rx5.37):
   one look's stamping at a time per run, and FLEET_STAMP_DEADLINE_S at most
   of the run's time (cassini-9rx5.40).
6. **Grow** when nothing fits and time is left: the step policy.grow_step
   names, and one server through reconcile.grow_for_run(), a plain call
   (cassini-9rx5.22, cassini-9rx5.46). Then wait POLL_INTERVAL_S, and look
   again — probing the servers the wait created together every few seconds
   through the pause, the interval backing off, the first complete reading
   ending it, so the look that places the run comes within seconds of the
   server's probe first answering (cassini-2i57.58, .67).

The slot the session reserved is handed back on every exit short of the
run's own launch: an exception or Ctrl-C inside placement (the stamping
wait included), an outcome that places nothing, and, through `hold()`,
everything after placement up to the launch.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from functools import partial

from cassini import slots
from cassini.fleet import context as context_mod
from cassini.fleet import domain, policy, reconcile, service
from cassini.fleet.context import FleetContext
from cassini.fleet.domain import CloudServer, Machine
from cassini.fleet.inventory import FleetStatus, Listing, observe
from cassini.fleet.outcome import describe
from cassini.fleet.ports import BoxSlots, MachineProbe
from cassini.fleet.reconcile import Created, Growth
from cassini.fleet.service import FleetConfigError, FleetNotConfigured, Placement

# How long `cassini run` waits for a free machine by default, and how often it
# looks again. One look observes every machine in parallel, and `top --once`
# took 13.9 s on a loaded worker-a-vm, so a minute between looks keeps the
# probe a small share of the wait.
DEFAULT_WAIT_S = 30 * 60
POLL_INTERVAL_S = 60.0
# Sync/install/build has no shared total deadline. Renew during at most
# thirty minutes of preparation; a stuck or dead client then loses its
# reservation within the existing fifteen-minute TTL. Do not extend the TTL.
PREPARATION_RENEWAL_MAX_S = 30 * 60
RESERVATION_RENEW_INTERVAL_S = slots.RESERVATION_TTL_S / 3

# How long the stamps of one placement look may hold up `cassini run`
# (cassini-9rx5.40): one listing and a write per server it read, a second or
# two when the provider answers. One that hangs costs the run this much.
FLEET_STAMP_DEADLINE_S = 5.0

# How often a run's wait probes a server it created between the looks
# (cassini-2i57.58): a few seconds, so the first complete reading brings the
# next look at once — placed within about 10 s of the server's probe first
# answering. A probe of the same server never runs more often than this,
# whatever it answers: a server whose answer the look after it could not
# place (a reading that did not come back, a provider phase still booting)
# is re-probed only once this has passed since its last probe, sleeping the
# remainder first (cassini-2i57.67) — never at once, so no cycle of look and
# probe runs without a sleep between, and its later answers leave the next
# look on the look's own cadence. A probe that fails or never answers says
# so and the pause goes on; one that would outlast the pause has its
# reading's own leg bounded by the time the wait's own line promises.
CREATED_PROBE_PAUSE_S = 5.0

# The pause between the wait's probe rounds, by the wait's age
# (cassini-2i57.67): CREATED_PROBE_PAUSE_S through the wait's first minute,
# then twice and three times it — 5, 10, 15 s — so a half-hour wait probes a
# server it created about 130 times rather than about 360, a look a minute
# already being a reading of every machine.
CREATED_PROBE_INTERVALS_S = (
    CREATED_PROBE_PAUSE_S,
    2 * CREATED_PROBE_PAUSE_S,
    3 * CREATED_PROBE_PAUSE_S,
)


@dataclass(frozen=True)
class Request:
    """One full run to place."""

    # The worktree whose run it is.
    wid: str
    # The memory the run needs on its machine, in GB.
    mem_gb: float | None
    # The run root on every box, where its slots are.
    base: str
    # How long to wait for room; 0 looks once and creates nothing.
    wait_s: float = DEFAULT_WAIT_S
    # The id the run's slot is reserved under, which its supervisor adopts;
    # None reserves nothing.
    run_id: str | None = None
    # --attach-if-running: only a machine already running this worktree's
    # full run is worth choosing, so it looks once, and waits, creates and
    # reserves nothing.
    attach_only: bool = False
    # The slots to provision on a box that records no cap, as the
    # supervisor would.
    count: int = 1


# --- What a placement yields as it goes --------------------------------------


@dataclass(frozen=True)
class SshNote:
    """A line about the fleet's ssh configuration (service.write_ssh_report),
    yielded once per run: the file that could not be written, or a
    ~/.ssh/config that does not include it. The run goes on either way."""

    text: str


@dataclass(frozen=True)
class ReservationRefused:
    """`machine`'s box refused the run a slot the look read as free: another
    run reserved or took it since. It counts as full, and the run is placed
    again."""

    machine: str
    why: str


@dataclass(frozen=True)
class Unreserved:
    """`machine`'s admission is unknown, so no run may be launched there."""

    machine: str
    why: str
    limit: int


@dataclass(frozen=True)
class Unstamped:
    """A look's clocks not stamped: `failure` names a write that failed, or,
    None, the stamping did not finish within `deadline_s`. Said, and the run
    goes ahead."""

    failure: str | None
    deadline_s: float


@dataclass(frozen=True)
class Waiting:
    """Nothing had room in `look`; what it did to grow the fleet is
    `look.growth`. The run looks again in `pause_s`, with `remaining_s` of
    its wait left; `watching` names the servers this wait is probing between
    the looks, together and through the pause (cassini-2i57.58, .67), a
    first answer bringing the next look at once; and `not_ready` says why
    each server this wait created is not ready as the look read it, at `at`
    (wall clock)."""

    look: Placement
    remaining_s: float
    pause_s: float
    at: float = 0.0
    not_ready: tuple[tuple[str, str], ...] = ()
    watching: tuple[str, ...] = ()


@dataclass(frozen=True)
class Probing:
    """One probe of a server this wait created, between the looks
    (cassini-2i57.58): `at` (wall clock), and `why` it is not ready — the
    probe's own word for a reading that did not come back, for the answer
    whose next look comes at once, or for a later answer, whose next look
    stays on the look's own cadence (cassini-2i57.67). One line per reason,
    not one per probe: the reason must have changed for this to be said."""

    name: str
    why: str
    at: float


Event = SshNote | ReservationRefused | Unreserved | Unstamped | Waiting | Probing


@dataclass(frozen=True)
class NotHandedBack:
    """The slot reserved on `machine` for a run that will not start could
    not be handed back; it frees itself `ttl_s` after it was reserved."""

    machine: str
    slot: int | None
    why: str
    ttl_s: int


@dataclass(frozen=True)
class RenewalStopped:
    """Preparation no longer renews its reservation; the TTL/final admission still apply."""

    machine: str
    why: str
    ttl_s: int


# --- What a placement comes to ------------------------------------------------


@dataclass(frozen=True)
class Placed:
    """The run goes on `look.chosen`: placed there, or, `in_flight`, its
    worktree's full run is already live there and the run attaches."""

    look: Placement

    @property
    def machine(self) -> Machine:
        assert self.look.chosen is not None
        return self.look.chosen.machine

    @property
    def slot(self) -> int | None:
        """The run slot reserved there for the run, or None."""
        return self.look.slot

    @property
    def env(self) -> Mapping[str, str]:
        return self.look.env

    @property
    def in_flight(self) -> bool:
        return self.look.in_flight


class Refusal(Enum):
    """Why a placement refused, having synced, reserved and stamped nothing."""

    # The machine this worktree's last full run went to cannot be read, and
    # its run may still be live there (cassini-9rx5.12). Facts: `launched`,
    # the ssh alias the record names, and `why`.
    UNREADABLE_LAUNCH_HOST = "unreadable-launch-host"
    # The fleet configuration cannot be used. Facts: `error`.
    INVALID_CONFIGURATION = "invalid-configuration"


@dataclass(frozen=True)
class Refused:
    reason: Refusal
    facts: Mapping[str, str]


@dataclass(frozen=True)
class TimedOut:
    """Nothing had room within the wait. `created` names every server the
    wait created; `too_small` the ones of them that arrived too small for the
    run, which `undersized` describes. `growable` names the pools this run's
    own growth would create a server in on the last look (service.growable,
    the question reconcile.grow_for_run asks: one server, under the run's
    claim, no pool it passed over), for a wait that had no time to."""

    look: Placement
    created: tuple[str, ...]
    too_small: tuple[str, ...]
    undersized: tuple[str, ...]
    growable: tuple[str, ...]


class Unplaced(Enum):
    """Why a placement placed nothing and refused nothing: the run goes on
    as it would without a fleet."""

    # The configuration went away since the caller looked.
    NO_FLEET = "no-fleet"
    # --attach-if-running: no readable machine runs this worktree's full run.
    NOTHING_IN_FLIGHT = "nothing-in-flight"


@dataclass(frozen=True)
class NotPlaced:
    reason: Unplaced


Outcome = Placed | Refused | TimedOut | NotPlaced


# --- The session --------------------------------------------------------------


@dataclass(frozen=True)
class _Asked:
    """A reservation the session asked a box for, which its answer may have
    made: by run id, since a take whose answer was lost may have reserved
    on the box without returning its slot. `host` is the machine's ssh
    alias, and `name` the machine as messages name it."""

    base: str
    run_id: str
    host: str
    name: str
    slot: int | None = None
    renew_until: float | None = None


class Held:
    """The run slot a session holds for one run (Session.hold)."""

    def __init__(self, stop: Callable[[], None]) -> None:
        self._adopted = False
        self._stop = stop

    def adopted(self) -> None:
        """The run launched as itself, so its supervisor adopts the slot:
        nothing is handed back."""
        self._adopted = True
        self._stop()

    @property
    def is_adopted(self) -> bool:
        return self._adopted


class Placing:
    """One placement in progress: iterate it for its events, then read
    `outcome`. An exception out of it, Ctrl-C included, and an outcome that
    places nothing, hand back what it reserved."""

    def __init__(self, steps: Generator[Event, None, Outcome], hand_back: Callable[[], None]) -> None:
        self._steps = steps
        self._hand_back = hand_back
        self._outcome: Outcome | None = None

    def __iter__(self) -> Iterator[Event]:
        try:
            self._outcome = yield from self._steps
        except BaseException:
            self._hand_back()
            raise
        if not isinstance(self._outcome, Placed):
            self._hand_back()

    @property
    def outcome(self) -> Outcome:
        if self._outcome is None:
            raise RuntimeError("the placement has not finished: iterate it first")
        return self._outcome


class Session:
    """`cassini run`'s placement of its one full run: the looks, the slot it
    reserves, and the stamping thread of its last look.

    One per run, so nothing lasts between runs in one process: a stamping
    thread one run left out (it missed its deadline) holds up that run's
    later looks only (the review's RA-01). `slots` is the BoxSlots port;
    `notify` is told of a slot that could not be handed back, to say so;
    `context` is the fleet context to look through, else one built when a
    placement starts."""

    def __init__(
        self,
        slots: BoxSlots,
        *,
        notify: Callable[[NotHandedBack | RenewalStopped], None] | None = None,
        context: FleetContext | None = None,
    ) -> None:
        self._slots = slots
        self._notify = notify
        self._context = context
        self._stamping: threading.Thread | None = None
        self._asked: _Asked | None = None
        self._holding = False
        self._renew_stop = threading.Event()
        self._renew_worker: threading.Thread | None = None
        # The ssh lines said so far, and the ones not yielded yet.
        self._said: set[str] = set()
        self._pending: list[str] = []
        # Every server this run created, for the ssh file until a listing shows it.
        self._created: list[CloudServer] = []

    def place(self, request: Request) -> Placing:
        """Place `request`'s run: its events as it goes, then its outcome."""
        return Placing(self._steps(request), self._hand_back)

    @contextmanager
    def hold(self, run_id: str) -> Iterator[Held]:
        """Hand back the slot this session reserved for `run_id` on leaving,
        however it is left, unless `adopted()` was called: the run launched
        as itself. Entered around the placement and everything up to the
        launch, so every exit is covered."""
        held = Held(self._stop_renewal)
        self._holding = True
        try:
            yield held
        finally:
            self._holding = False
            self._stop_renewal()
            if not held.is_adopted:
                self._hand_back(run_id)

    # --- the looks ---------------------------------------------------------

    def _steps(self, request: Request) -> Generator[Event, None, Outcome]:
        try:
            return (yield from self._looks(request))
        except FleetNotConfigured:
            return NotPlaced(Unplaced.NO_FLEET)
        except FleetConfigError as exc:
            return Refused(Refusal.INVALID_CONFIGURATION, {"error": str(exc)})

    def _looks(self, request: Request) -> Generator[Event, None, Outcome]:
        ctx = context_mod.resolve(self._context)
        wid, mem_gb = request.wid, request.mem_gb
        launched = service.launch_host(wid)
        if request.attach_only:
            look = service.place(wid=wid, mem_gb=mem_gb, on_listed=self._listed, context=ctx, prefer=launched)
            yield from self._notes()
            if (refused := _refusal(look, wid, launched)) is not None:
                return refused
            # Nothing launches unless the run is in flight, so only then is
            # a server's busy-at restarted.
            yield from self._stamp(look if look.in_flight else replace(look, chosen=None))
            return Placed(look) if look.in_flight else NotPlaced(Unplaced.NOTHING_IN_FLIGHT)
        deadline = time.monotonic() + request.wait_s
        started = time.monotonic()
        # cassini-9rx5.34: one claim for the wait, which every look and every
        # server it creates carries.
        claim = domain.new_claim(wid, secrets.token_hex(6))
        created: list[Growth] = []
        # Every server this wait created whose probe has answered once
        # (cassini-2i57.58): its later answers bring no look at once — only a
        # server's first answer does — so no cycle of look and probe runs
        # without a sleep between. When each was last probed, and the reason
        # its last Probing line said (cassini-2i57.67), the wait carries the
        # same way: a re-probe never sooner than its interval since the last
        # probe, a line only when the reason changes.
        answered: set[str] = set()
        probed_at: dict[str, float] = {}
        said: dict[str, str] = {}
        while True:
            looked = service.place(
                wid=wid, mem_gb=mem_gb, on_listed=self._listed, claim=claim, context=ctx, prefer=launched
            )
            yield from self._notes()
            look = replace(looked, created=_names(created), passed_over=_passed_over(looked.status, created, mem_gb))
            # Before the reservation and the stamps: a run that may still be
            # live elsewhere is answered by nothing on another machine.
            if (refused := _refusal(look, wid, launched)) is not None:
                return refused
            if request.run_id is not None:
                look = yield from self._reserve(look, request, request.run_id, launched)
            # The reservation first, so the clocks stamped are the machine's the run goes to.
            yield from self._stamp(look)
            remaining = deadline - time.monotonic()
            if look.chosen is not None:
                return Placed(look)
            if remaining <= 0:
                return _timed_out(look, mem_gb)
            if look.status.pools:
                look = _grow(look, created, mem_gb)
                if look.growth is not None and look.growth.created:
                    self._created.extend(c.server for c in look.growth.created)
                    self._write(look.status)
                    yield from self._notes()
            pause = min(POLL_INTERVAL_S, remaining)
            watching = _watching(look, created)
            yield Waiting(
                look,
                remaining,
                pause,
                at=time.time(),
                not_ready=_not_ready(look, created),
                watching=_names_of(watching),
            )
            if watching:
                yield from self._probing(ctx, watching, answered, probed_at, said, deadline, started)
            else:
                time.sleep(pause)

    def _probing(
        self,
        ctx: FleetContext,
        watching: tuple[Created, ...],
        answered: set[str],
        probed_at: dict[str, float],
        said: dict[str, str],
        deadline: float,
        started: float,
    ) -> Generator[Event, None, None]:
        """Probe the servers `watching` together, as a look reads the whole
        fleet, through the look's own pause (cassini-2i57.58; together,
        backing off and bounded since cassini-2i57.67): one line when a
        probe's reason changes, and the first complete reading of a server
        ends the pause, so the look that places the run comes at once — the
        fast path a live burst measured at 8 s. That return waits for the
        round's other probes, each bounded by the same pause's end, and
        every reading of the round is counted before it — its probed_at,
        its answer, its line — so a machine probed beside the answerer
        keeps the floor on its next probe and is never mistaken for
        unanswered; the common one-server round has no others, and the 8 s
        fast path is whole. A server that has answered once is probed no
        more at once: the wait re-probes it only once its interval has
        passed since its last probe, sleeping the remainder first, so no
        cycle of look and probe runs without a sleep between, and its
        later answers only say so, the next look staying on the look's
        own cadence. The interval backs off through the wait's minutes
        (CREATED_PROBE_INTERVALS_S); the probes fill at most the look's
        own pause and never run past the wait's `deadline`, each reading's
        own `top --once` leg bounded by the time to the pause's end, which
        is the time the waiting line promised the next look by — the slot
        listing a complete reading then takes keeps its own, minute-long
        bound. A probe that fails is the reason on the next line, marked
        as a failure here in the controller (inventory.observe's own
        rule)."""
        machines = tuple(_machine_of(created) for created in watching)
        ctx.reach(machines)
        until = min(deadline, time.monotonic() + POLL_INTERVAL_S)
        with ThreadPoolExecutor(max_workers=len(machines)) as workers:
            while True:
                now = time.monotonic()
                if now >= until:
                    return
                interval = _probe_interval(now - started)
                due = tuple(m for m in machines if probed_at.get(m.name) is None or now - probed_at[m.name] >= interval)
                if due:
                    probe = _bounded(ctx.probe, until - now)
                    readings = dict(zip(due, workers.map(partial(observe, probe), due), strict=True))
                    at_once = False
                    for machine, observation in readings.items():
                        first = observation.complete and machine.name not in answered
                        if observation.complete:
                            answered.add(machine.name)
                        probed_at[machine.name] = now
                        why = (
                            "answered; the next look comes at once"
                            if first
                            else "answered; the next look comes on its own cadence"
                            if observation.complete
                            else observation.error or "no reading"
                        )
                        if said.get(machine.name) != why:
                            said[machine.name] = why
                            yield Probing(machine.name, why, time.time())
                        at_once = at_once or first
                    if at_once:
                        return
                left = until - time.monotonic()
                if left <= 0:
                    return
                next_due = min(
                    (probed_at[m.name] + interval for m in machines if m.name in probed_at),
                    default=time.monotonic(),
                )
                time.sleep(min(max(next_due - time.monotonic(), 0.0), left))

    def _reserve(
        self, look: Placement, request: Request, run_id: str, launched: str | None
    ) -> Generator[Event, None, Placement]:
        """Reserve a slot on the machine the look chose; on a refusal count
        that machine full and choose again from the same snapshot, until a
        reservation holds or nothing is left to choose. A run in flight is
        attached to, so it reserves nothing."""
        refused: tuple[str, ...] = ()
        while look.chosen is not None and not look.in_flight:
            machine = look.chosen.machine
            got = self._take(request.base, run_id, machine.ssh_alias, machine.name, machine.max_runs, request.count)
            if isinstance(got, (ReservationRefused, Unreserved)):
                # A lost answer may have made a reservation. Hand it back
                # before moving to another machine; never overwrite its owner.
                self._hand_back(run_id)
                yield got
                refused = (*refused, machine.name)
                again = service.choose(look.status, None, request.mem_gb, look.claim, refused, prefer=launched)
                look = replace(again, created=look.created, passed_over=look.passed_over)
                continue
            return replace(look, slot=got)
        return look

    def reserve_pinned(
        self, base: str, run_id: str, pinned: service.Pinned, *, count: int
    ) -> int | ReservationRefused | Unreserved:
        """Reserve a slot for `run_id` on the machine its caller pinned
        (REMOTE_TEST_HOST, cassini-2i57.59), against that machine's own
        limit, as a look reserves a placed run's: the box's one admission
        decides, under its admission lock. The slot; ReservationRefused when
        the box refused, which refuses the run, since a pinned run goes
        nowhere else and is never queued; Unreserved when the box could not
        be asked, which also refuses the pinned run. hold() hands the
        slot back on every exit short of the launch."""
        return self._take(base, run_id, pinned.alias, pinned.name, pinned.limit, count)

    def _take(
        self, base: str, run_id: str, host: str, name: str, limit: int, count: int
    ) -> int | ReservationRefused | Unreserved:
        """Ask `host`'s box, the machine called `name`, for a slot for
        `run_id` against `limit`, and remember the ask for the hand-back:
        the one place a session asks a box for a slot."""
        # Asked before the call: a take whose answer is lost may have reserved all the same.
        self._asked = _Asked(base, run_id, host, name)
        try:
            got = self._slots.reserve(base, run_id, host=host, limit=limit, count=count)
        except slots.SlotsBusy as busy:
            self._asked = None
            return ReservationRefused(name, str(busy))
        except Exception as exc:  # noqa: BLE001 -- the port's contract: a box that could not be asked
            return Unreserved(name, str(exc), limit)
        self._asked = replace(self._asked, slot=got.slot, renew_until=got.taken_at + PREPARATION_RENEWAL_MAX_S)
        self._start_renewal(self._asked)
        return got.slot

    def _start_renewal(self, asked: _Asked) -> None:
        if not self._holding:
            return
        self._stop_renewal()
        self._renew_stop = threading.Event()
        stop = self._renew_stop
        deadline = time.monotonic() + PREPARATION_RENEWAL_MAX_S

        def maintain() -> None:
            while not stop.wait(RESERVATION_RENEW_INTERVAL_S):
                why = "the thirty-minute preparation renewal limit was reached"
                if time.monotonic() < deadline:
                    try:
                        assert asked.renew_until is not None
                        self._slots.renew(asked.base, asked.run_id, host=asked.host, until=asked.renew_until)
                    except Exception as exc:  # noqa: BLE001 -- report once; never reacquire a lost reservation
                        why = str(exc)
                    else:
                        continue
                if not stop.is_set() and self._notify is not None:
                    self._notify(RenewalStopped(asked.name, why, slots.RESERVATION_TTL_S))
                return

        self._renew_worker = threading.Thread(target=maintain, name="cassini-slot-renewal", daemon=True)
        self._renew_worker.start()

    def _stop_renewal(self) -> None:
        self._renew_stop.set()
        if self._renew_worker is not None:
            # BoxSlots transport has a bounded sixty-second call. Join it
            # before releasing the reservation; no renewal survives this hold.
            self._renew_worker.join()
            self._renew_worker = None

    def _hand_back(self, run_id: str | None = None) -> None:
        """Release the reservation this session asked for, if it asked for
        one (for `run_id`, when given). Best effort: a reservation not handed
        back frees itself slots.RESERVATION_TTL_S after it was taken."""
        self._stop_renewal()
        asked = self._asked
        if asked is None or (run_id is not None and asked.run_id != run_id):
            return
        self._asked = None
        try:
            self._slots.release(asked.base, asked.run_id, host=asked.host)
        except Exception as exc:  # noqa: BLE001 -- the port's contract: said, and the TTL frees it
            if self._notify is not None:
                self._notify(NotHandedBack(asked.name, asked.slot, str(exc), slots.RESERVATION_TTL_S))

    # --- the stamps --------------------------------------------------------

    def _stamp(self, look: Placement) -> Iterator[Event]:
        failures = self._stamp_within(look, FLEET_STAMP_DEADLINE_S)
        if failures is None:
            yield Unstamped(None, FLEET_STAMP_DEADLINE_S)
            return
        for failure in failures:
            yield Unstamped(failure, FLEET_STAMP_DEADLINE_S)

    def _stamp_within(self, look: Placement, deadline_s: float) -> tuple[str, ...] | None:
        """reconcile.stamp_placement(look)'s failures, or None when it did
        not finish within `deadline_s`.

        It runs on a daemon thread, so stamping that hangs is left to finish,
        or not, on its own, and the process never waits for it at exit: its
        writes still go through reconcile._write_stamps (never a clock back,
        only the fleet's servers), and nothing it returns late is said.

        One look's stamping runs at a time: while this run's earlier look's
        thread is still out (it missed its deadline), this look stamps
        nothing, so a late write of that thread can never land after a newer
        look's own and put an older clock back (cassini-9rx5.40 review)."""
        if self._stamping is not None and self._stamping.is_alive():
            return ("this look's servers: an earlier look's stamping has not finished, so this look stamped nothing",)
        done: list[tuple[str, ...]] = []

        def stamp() -> None:
            try:
                done.append(reconcile.stamp_placement(look))
            except Exception as exc:  # noqa: BLE001 -- said by the caller; a stamp never fails the run
                done.append((f"this look's servers: {describe(exc)}",))

        worker = threading.Thread(target=stamp, name="cassini-fleet-stamp", daemon=True)
        self._stamping = worker
        worker.start()
        worker.join(deadline_s)
        return done[0] if done else None

    # --- the ssh configuration --------------------------------------------

    def _listed(self, listing: Listing) -> None:
        """inventory's `on_listed`: once the pools are listed, before any
        machine is read (cassini-9rx5.36: the probe reaches a server by its
        alias too)."""
        self._write(listing)

    def _write(self, snapshot: FleetStatus | Listing) -> None:
        for line in service.write_ssh_report(snapshot, created=tuple(self._created)):
            if line not in self._said:
                self._said.add(line)
                self._pending.append(line)

    def _notes(self) -> Iterator[Event]:
        pending, self._pending = self._pending, []
        for line in pending:
            yield SshNote(line)


def _refusal(look: Placement, wid: str, launched: str | None) -> Refused | None:
    """The refusal while the machine `wid`'s last full run went to cannot
    vouch that no run of it is live (service.launch_host_unreadable); a run
    in flight is attached to, so it refuses nothing."""
    if look.in_flight:
        return None
    why = service.launch_host_unreadable(look.status, wid)
    if why is None:
        return None
    return Refused(Refusal.UNREADABLE_LAUNCH_HOST, {"launched": launched or "", "why": why})


def _timed_out(look: Placement, mem_gb: float | None) -> TimedOut:
    small = tuple(name for name in look.created if service.undersized(look.status, (name,), mem_gb))
    return TimedOut(
        look,
        look.created,
        small,
        service.undersized(look.status, look.created, mem_gb),
        service.growable(look),
    )


# --- Growing the fleet from `cassini run` (cassini-9rx5.22) -----------------
#
# The owner's policy (bd memory cassini-fleet-optimizes-for-fastest-execution):
# never queue a run while a pool can grow. A look that finds no machine with
# room asks for one server through the same path `cassini fleet up` takes
# (reconcile.up: pools in order, a refusal falls through to the next pool,
# and a server already provisioning in any pool counts toward the request,
# unless another waiting run's claim holds it: cassini-9rx5.34).


def _grow(look: Placement, created: list[Growth], mem_gb: float | None) -> Placement:
    """The step policy.grow_step names for a look that found no room: wait
    for a server this wait created that is still on its way (inside its
    provisioning window and not read completely, whatever state that reading
    gives it, cassini-9rx5.46), stop once every pool made one too small, or
    create one through reconcile.grow_for_run(). `created` gains what it
    created.

    Once a server this wait created has arrived too small for the run
    (policy.too_small, cassini-9rx5.25), its pool is passed over and the
    next pool is tried, one create each: the same pool would make the next
    one the same, and a look a minute would make one each up to
    max_servers. With every listed pool passed over the wait is for a run
    slot."""
    step = policy.grow_step(
        _created_facts(look.status, created),
        [pool.name for pool in look.status.pools],
        look.passed_over,
        mem_gb,
        look.status.observed_at,
    )
    if step.step is policy.GrowStep.WAIT:
        growth = Growth(waiting_for=step.coming)
    elif step.step is policy.GrowStep.STOP:
        growth = Growth(undersized=step.undersized)
    else:
        growth = replace(reconcile.grow_for_run(look), undersized=step.undersized)
    if growth.created:
        created.append(growth)
    return replace(look, growth=growth, created=_names(created))


def _names(created: Iterable[Growth]) -> tuple[str, ...]:
    return tuple(c.name for growth in created for c in growth.created)


def _passed_over(snapshot: FleetStatus, created: list[Growth], mem_gb: float | None) -> tuple[str, ...]:
    """The pools a server this wait created there arrived too small in
    (service.undersized()), in pool order: the wait creates in them no more."""
    mine = set(_names(created))
    small = {
        view.machine.pool
        for view in snapshot.machines
        if view.machine.name in mine and service.undersized(snapshot, (view.machine.name,), mem_gb)
    }
    return tuple(pool.name for pool in snapshot.pools if pool.name in small)


def _created_facts(snapshot: FleetStatus, created: list[Growth]) -> list[policy.CreatedFacts]:
    """Every server this wait created, in the order it created them, as
    the look that took `snapshot` read each (domain.created_facts). Only this
    wait's own servers: what another run or `cassini fleet up` made counts
    as scale-up counts it."""
    listed = {view.machine.name: (at, view) for at, view in enumerate(snapshot.machines)}
    facts = []
    for growth in created:
        for c in growth.created:
            at, view = listed.get(c.name, (None, None))
            facts.append(domain.created_facts(c.name, c.pool, c.server, view, at))
    return facts


# --- Watching a server this wait created (cassini-2i57.58) --------------------


def _watching(look: Placement, created: list[Growth]) -> tuple[Created, ...]:
    """The servers this wait created that its look still reads as on their
    way (look.growth.waiting_for): the ones, and only the ones, the wait
    probes between the looks — never another run's servers, never one the
    look read completely, whose room it has already judged. One that has
    answered is watched still (cassini-2i57.67), probed again once its
    interval has passed since its last probe, never at once."""
    if look.growth is None:
        return ()
    mine = {c.name: c for growth in created for c in growth.created}
    return tuple(mine[name] for name in look.growth.waiting_for if name in mine)


def _names_of(created: tuple[Created, ...]) -> tuple[str, ...]:
    return tuple(c.name for c in created)


def _probe_interval(elapsed_s: float) -> float:
    """The pause between one probe round and the next, once the wait is
    `elapsed_s` old (cassini-2i57.67): CREATED_PROBE_INTERVALS_S by the
    wait's whole minutes, the last step holding from the wait's third
    minute on — and never less than CREATED_PROBE_PAUSE_S, so a probe of
    the same server never runs more often than that, whatever it answers."""
    return CREATED_PROBE_INTERVALS_S[min(int(elapsed_s // POLL_INTERVAL_S), len(CREATED_PROBE_INTERVALS_S) - 1)]


def _bounded(probe: MachineProbe, left_s: float) -> MachineProbe:
    """`probe` as the time the wait's own line promises bounds it
    (cassini-2i57.67): one that takes a reading's timeout
    (CassiniProbe.bounded, min its own and what is given) runs no
    `top --once` child longer than `left_s`, the time to the pause's own
    end — the slot listing a complete reading then takes keeps its own
    bound; a probe with no such bound keeps the port's own promise, a
    reading that never hangs past its timeout."""
    bounded = getattr(probe, "bounded", None)
    return probe if bounded is None else bounded(left_s)


def _machine_of(created: Created) -> Machine:
    """The machine a created server is probed as: the domain's own ephemeral
    machine when its pool is known, else a bare one — the probe reads only
    its ssh alias either way."""
    if created.pool is not None:
        return domain.ephemeral_machine(created.server, created.pool)
    return Machine(
        name=created.name,
        kind=domain.Kind.EPHEMERAL,
        ssh_alias=domain.alias_for(created.name),
        max_runs=1,
        server=created.server,
    )


def _not_ready(look: Placement, created: list[Growth]) -> tuple[tuple[str, str], ...]:
    """Why each server this wait created is not ready, as the look that just
    ran read it: the probe's own word when its reading did not come back,
    what the look itself knows when it holds no view of the server — created
    after its snapshot, or a listing that lags the create — and the
    machine's state when it read it completely but placed nothing on it."""
    views = {view.machine.name: view for view in look.status.machines}
    why = []
    for name in _names(created):
        view = views.get(name)
        if view is None:
            why.append((name, "not read by this look yet"))
        elif view.observation.complete:
            why.append((name, f"read: {view.state.value}"))
        else:
            why.append((name, view.observation.error or "no reading"))
    return tuple(why)
