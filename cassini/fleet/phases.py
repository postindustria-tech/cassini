"""A fleet server's phase and capacity, as pure functions. Standard library only, no I/O.

docs/architecture/fleet-state.md, "The fields of a server", "Observed
phase" and "Provider mapping" (cassini-2i57.23). Three fields, kept apart:

- The phase: where the server is in its life, from the provider's status
  and this look's probe alone, never from a label or the journal, so a
  comparison with the phase a server records is never circular.
- The intent: a mutating operation open on the server (`requested`,
  `draining`). No observation yields one.
- The capacity: what an `active` server can take, from one complete reading
  of the machine: idle, ready, or full. Every other reading gives
  `unknown`, which is never idle and never free.

Each adapter maps its provider's words to a Reported value, the fleet's
neutral status, with two witnesses beside it: a reclaim the provider names
(an EC2 spot interruption's StateReason, an Azure Spot machine
deallocated), and a power-off the machine did itself (EC2's
`Client.InstanceInitiatedShutdown`, which a bake needs before it images its
builder). No module outside an adapter names a provider's word (invariant
11, tests/test_guards_fleet_provider_status_words.py): this module holds
the fleet's words only.

Imports: the standard library alone, as policy.py (tests/test_import_boundaries.py).
domain.py may import it.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Reported(str, Enum):
    """A provider's status, in the fleet's words: the row of the page's
    provider mapping an adapter puts the provider's word in. A word with no
    row is UNKNOWN."""

    BOOTING = "booting"
    ACTIVE = "active"
    # Powered off and billed until deleted.
    OFF = "off"
    DELETING = "deleting"
    # The provider says the create, or its last operation, failed.
    FAILED = "failed"
    # A positive witness that the server is gone: EC2's `terminated`, still
    # listed for a while, or a read by id that the provider answers so.
    GONE = "gone"
    UNKNOWN = "unknown"


# The rows a provider's report that a server's create failed overrides
# (the page's provider mapping, Hetzner's `failed` row: its create Action in
# `error`, cassini-2i57.37). Rule 4, failed, outranks booting, off, and any
# other answer. Gone and deleting outrank it (rules 1 and 3). The active row
# keeps its own: a server its provider lists running reads active or unread
# by this look's reading, never failed, as the page reads an Azure server in
# `Failed` with the power state Running.
FAILED_CREATE_ROWS = frozenset({Reported.BOOTING, Reported.OFF, Reported.UNKNOWN})


def failed_create(row: Reported) -> Reported:
    """The row of a server whose provider reports that its create failed,
    from `row`, the one its status alone gives: FAILED for a row in
    FAILED_CREATE_ROWS, else `row` itself."""
    return Reported.FAILED if row in FAILED_CREATE_ROWS else row


class Phase(str, Enum):
    """A server's observed phase (the page's "Observed phase", "Server")."""

    BOOTING = "booting"
    ACTIVE = "active"
    OFF = "off"
    RECLAIMED = "reclaimed"
    FAILED = "failed"
    DELETING = "deleting"
    GONE = "gone"
    # Listed active, but this look's reading of the machine is not
    # complete. Never recorded: the recorded phase stands.
    UNREAD = "unread"
    # Any other answer. Never recorded either.
    UNKNOWN = "unknown"


class Capacity(str, Enum):
    """What a machine can take, from one complete reading (the page's
    "Capacity"). UNKNOWN is never idle and never free."""

    # Nothing live of any kind, and no run slot reserved or held.
    IDLE = "idle"
    # At least one free run slot, and something live or a slot taken.
    READY = "ready"
    # Every run slot taken.
    FULL = "full"
    UNKNOWN = "unknown"


def observed(reported: Reported, *, reclaimed: bool, complete: bool) -> Phase:
    """A server's observed phase, from its provider's mapped status, the
    reclaim witness beside it, and whether this look read the machine
    completely. Reads no label and no journal.

    The page's precedence: the first rule that matches decides.

    1. A positive witness of gone: gone.
    2. A reclaim the provider names: reclaimed. It outranks a deletion and
       a power-off, as EC2's adapter has always ranked it.
    3. The deleting row: deleting.
    4. The failed row: failed.
    5. The booting row: booting.
    6. The off row: off.
    7. The active row with this look's complete reading: active.
    8. The active row without one: unread.
    9. Any other answer: unknown.
    """
    if reported is Reported.GONE:
        return Phase.GONE
    if reclaimed:
        return Phase.RECLAIMED
    by_row = {
        Reported.DELETING: Phase.DELETING,
        Reported.FAILED: Phase.FAILED,
        Reported.BOOTING: Phase.BOOTING,
        Reported.OFF: Phase.OFF,
    }
    if reported in by_row:
        return by_row[reported]
    if reported is Reported.ACTIVE:
        return Phase.ACTIVE if complete else Phase.UNREAD
    return Phase.UNKNOWN


def readable(phase: Phase | None, complete: bool) -> bool:
    """Whether a reading can give capacity: complete, of an active server,
    or of a permanent machine (`phase` None: it has capacity and no phase,
    since the fleet never creates or deletes one)."""
    return complete and phase in (None, Phase.ACTIVE)


def capacity(*, readable: bool, occupied: bool, free_slots: int) -> Capacity:
    """A machine's capacity: from a readable reading (readable()), idle when
    nothing occupies it, full with no free run slot, else ready; unknown
    from any other."""
    if not readable:
        return Capacity.UNKNOWN
    if not occupied:
        return Capacity.IDLE
    return Capacity.FULL if free_slots <= 0 else Capacity.READY


def placeable(capacity: Capacity) -> bool:
    """Whether a full run may be placed on a machine of `capacity`: idle or
    ready. Full has no free slot, and unknown cannot vouch for one."""
    return capacity in (Capacity.IDLE, Capacity.READY)


def coming(phase: Phase | None) -> bool:
    """Whether a temporary server in `phase` can still be capacity on its
    way: booting, or listed active and not read yet. One the provider is
    deleting, has powered off, failed, reclaimed, or calls gone is not
    coming; nor is one in a status with no row. The provisioning window
    (policy.provisioning) bounds the rest."""
    return phase in (Phase.BOOTING, Phase.UNREAD)


def going(reported: Reported, *, reclaimed: bool) -> bool:
    """Whether the provider reports a server going away or gone: deleting,
    powered off, failed, gone, or reclaimed. Such a server is not on its
    way, whatever its age."""
    return reclaimed or reported in (Reported.DELETING, Reported.OFF, Reported.FAILED, Reported.GONE)


# --- The recorded phase, and a look's step from it (cassini-2i57.23) ---------
#
# docs/architecture/fleet-state.md, "Server": the transition table, the three
# classes of a step, and the anomalies. A look classifies the pair of the
# recorded phase and intent against the observed phase; the observed phase
# never reads the labels, so the comparison is not circular.

# The phases a look never records: under either the recorded phase stands.
UNRECORDED = frozenset({Phase.UNREAD, Phase.UNKNOWN})
# The recorded phases a server reaches with no complete reading: booting,
# and failed, which a create reaches from booting. Every other recorded
# phase, active and every phase after it, may show a past complete reading,
# and so does a value this version cannot read: either blocks the gate's
# no-copy case 2 (the page's "Delete gate", cassini-2i57.37). A record may
# block that case, never enable it.
BEFORE_ANY_READING = frozenset({Phase.BOOTING, Phase.FAILED})
# The phase with no way out: a server recorded gone is no longer open.
TERMINAL = frozenset({Phase.GONE})


class Intent(str, Enum):
    """A mutating operation open on a server, recorded in cassini.intent as
    `<intent>.<op id>` (the page's "Intent"). No observation yields one."""

    # Written by the create request, in its labels. Cleared by the first
    # look that lists the server.
    REQUESTED = "requested"
    # Written by the delete gate before any copy, with its fence. Cleared
    # only by the gate that wrote it.
    DRAINING = "draining"


class Outcome(str, Enum):
    """What an operation's `result` journal line says came of its intent
    (the page's "Tracing": `verb`, `outcome`). A call's return never
    confirms it: a later look does."""

    # The provider took the call: the create answered a server, or the
    # delete went through.
    DONE = "done"
    # The gate kept the server, and withdrew its own intent.
    KEPT = "kept"
    # The provider refused the call, or the server could not be read again.
    FAILED = "failed"
    # The gate waits for a disk snapshot that stands in for the copy: its
    # draining intent stays, and the snapshot's own 3-hour `stuck` bounds it.
    SNAPSHOTTING = "snapshotting"
    # A look found the intent past its deadline, and the gate, deciding
    # again, kept the server and withdrew it.
    REVERTED = "reverted"


class StepClass(str, Enum):
    """The class of one step from the recorded phase to the observed one."""

    # A row of the table, with the intent the row needs.
    EXPECTED = "expected"
    # A path of rows the look did not see each of: the journal names it.
    SKIPPED = "skipped"
    # No such path, or a deadline passed without its exit.
    ANOMALY = "anomaly"


class Anomaly(str, Enum):
    """The page's server anomalies this version detects."""

    # A requested intent past its deadline, its create unanswered, that no
    # look ever listed.
    NEVER_ARRIVED = "never-arrived"
    # Booting past its creation and the provision timeout, never read.
    BOOT_TIMEOUT = "boot-timeout"
    # Deleting or gone from booting, active or off, with no draining intent
    # and no reclaim witness: deleted behind the fleet's back.
    UNREQUESTED_DELETE = "unrequested-delete"
    # A draining intent past its deadline on a server still up, with no
    # operation running it: the controller's own at the next look, another
    # writer's the unreachable timeout after its journal line.
    OPEN_INTENT = "open-intent"
    # Failed, on a server recorded past booting.
    OPERATION_FAILED = "operation-failed"
    # Booting again after active or off.
    REGRESSED = "regressed"
    # A phase or intent label this version cannot read.
    UNREADABLE_RECORD = "unreadable-record"
    # A temporary server whose pool is no longer configured.
    ORPHANED = "orphaned"
    # A deadline passed and its exit did not happen.
    STUCK = "stuck"
    # Any other step with no path in the table (off back to active, say).
    UNEXPECTED = "unexpected"


@dataclass(frozen=True)
class Edge:
    """One row of the transition table: from any of `sources` to any of
    `targets`, needing `intent` recorded (None: no intent)."""

    sources: frozenset[Phase | None]
    targets: frozenset[Phase]
    intent: Intent | None = None


_DELETABLE: frozenset[Phase | None] = frozenset({Phase.BOOTING, Phase.ACTIVE, Phase.OFF, Phase.RECLAIMED, Phase.FAILED})
# The page's server transitions, row by row.
SERVER_TRANSITIONS = (
    # The provider lists the server: needs `requested`; without it the look
    # adopts the server.
    Edge(frozenset({None}), frozenset({Phase.BOOTING}), Intent.REQUESTED),
    # The first complete reading in a look.
    Edge(frozenset({Phase.BOOTING}), frozenset({Phase.ACTIVE})),
    # The provider reports that the create failed.
    Edge(frozenset({None, Phase.BOOTING}), frozenset({Phase.FAILED})),
    # The provider took the server back.
    Edge(frozenset({Phase.BOOTING, Phase.ACTIVE, Phase.OFF}), frozenset({Phase.RECLAIMED})),
    # The machine powered itself off.
    Edge(frozenset({Phase.ACTIVE}), frozenset({Phase.OFF})),
    # The provider reports the deletion the fleet asked for.
    Edge(_DELETABLE, frozenset({Phase.DELETING, Phase.GONE}), Intent.DRAINING),
    # The provider ends a reclaimed server that keeps no disk: the witness
    # names the reclaim.
    Edge(frozenset({Phase.RECLAIMED}), frozenset({Phase.DELETING, Phase.GONE})),
    # A positive witness after the deletion.
    Edge(frozenset({Phase.DELETING}), frozenset({Phase.GONE})),
)


@dataclass(frozen=True)
class Step:
    """One server's step in a look: from its recorded phase to the observed
    one. `klass` None is an adoption: a listed server with no recorded phase
    whose step needs an intent it does not carry, which is no anomaly."""

    recorded: Phase | None
    observed: Phase
    klass: StepClass | None
    # The phases the step passes through, the observed one last; empty for
    # an anomaly or an adoption.
    path: tuple[Phase, ...] = ()
    anomaly: Anomaly | None = None

    @property
    def event(self) -> str:
        """The journal line's `event`: `adopted`, `anomaly`, or `transition`."""
        if self.klass is None:
            return "adopted"
        return "anomaly" if self.klass is StepClass.ANOMALY else "transition"


def classify(recorded: Phase | None, intent: Intent | None, observed: Phase, *, reclaim_witness: bool) -> Step | None:
    """The step from `recorded` (None: no phase recorded) with `intent` to
    `observed`, or None when there is none: the same phase, or one a look
    never records (UNRECORDED). Expected: one row the recorded intent lets
    through. Skipped: a path of such rows, which passes through `reclaimed`
    only when the witness names a reclaim. Anomaly: no such path, named by
    the page's table. A server with no recorded phase and no path is
    adopted."""
    if observed in UNRECORDED or observed == recorded:
        return None
    path = _path(recorded, intent, observed, reclaim_witness)
    if path is not None:
        return Step(recorded, observed, StepClass.EXPECTED if len(path) == 1 else StepClass.SKIPPED, path)
    if recorded is None:
        return Step(None, observed, None)
    return Step(recorded, observed, StepClass.ANOMALY, (), _named(recorded, observed))


def _path(recorded: Phase | None, intent: Intent | None, observed: Phase, witness: bool) -> tuple[Phase, ...] | None:
    """The shortest path of table rows from `recorded` to `observed`, each
    needing no intent or `intent`, or None."""
    frontier: list[tuple[Phase | None, tuple[Phase, ...]]] = [(recorded, ())]
    seen: set[Phase | None] = {recorded}
    while frontier:
        at, path = frontier.pop(0)
        for edge in SERVER_TRANSITIONS:
            if at not in edge.sources or (edge.intent is not None and edge.intent is not intent):
                continue
            for target in sorted(edge.targets, key=lambda p: p.value):
                if target is Phase.RECLAIMED and not witness:
                    continue
                if target is observed:
                    return (*path, target)
                if target not in seen and target not in TERMINAL:
                    seen.add(target)
                    frontier.append((target, (*path, target)))
    return None


def _named(recorded: Phase, observed: Phase) -> Anomaly:
    """The anomaly a step with no path is, by the page's table."""
    if observed in (Phase.DELETING, Phase.GONE) and recorded in (Phase.BOOTING, Phase.ACTIVE, Phase.OFF):
        return Anomaly.UNREQUESTED_DELETE
    if observed is Phase.FAILED:
        return Anomaly.OPERATION_FAILED
    if observed is Phase.BOOTING and recorded in (Phase.ACTIVE, Phase.OFF):
        return Anomaly.REGRESSED
    return Anomaly.UNEXPECTED


def run_link_end(observed: Phase, path: tuple[Phase, ...] = ()) -> str | None:
    """What a server's step to `observed`, through `path`, makes of the runs
    it held that did not end (the page's "Run link"): `reclaimed` when the
    step passes through a reclaim (an EC2 spot instance terminated for one
    goes from active to gone by reclaimed), `lost` for failed or gone, or
    None."""
    if observed is Phase.RECLAIMED or Phase.RECLAIMED in path:
        return "reclaimed"
    if observed in (Phase.FAILED, Phase.GONE):
        return "lost"
    return None
