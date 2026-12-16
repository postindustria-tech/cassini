"""One look's comparison of the recorded phase with the observed one, and its journal lines (cassini-2i57.23).

docs/architecture/fleet-state.md, "One look", steps 2 to 4: derive, compare,
journal. compare() takes one snapshot (inventory.status), the journal's
lines, and each pool's reader, and returns what the look saw of every server
it can name: the step from its recorded phase (its labels, or for a server
no listing returns, its journal's last line) to the observed one, classified
by the page's table (phases.classify), the anomalies, the run links that
end, the phase labels the look records, and one journal line per change. It
writes nothing: `cassini fleet reconcile --apply` appends the lines through
the journal port and writes the labels through reconcile._write_stamps;
`cassini fleet status` and a dry run only report them, so a look that
records nothing journals nothing either.

A server the listing does not return but the journal names as open (its
last phase not gone) is read by id (ports.CloudReader.read_server): only a
positive witness makes it gone, anything else unknown. A pool that could
not be listed yields no observation, so its servers are not compared.

The journal holds one line per change: a step, an adoption, the start and
the end of an `unknown` episode, the start and the end of a deadline
anomaly (boot-timeout, stuck, open-intent), and each run link a look sees go
live or end. A look that changes nothing appends nothing, and a report
repeated on a later look is command output, not a line (invariant 9).

The intents (the page's "The fields of a server", "Server"; the lead's
decisions of 2026-11-24 on cassini-2i57.23). A create journals an `intent`
line before its call and a `result` line after it, and writes
`requested.<op>` in its request's labels; the step of the first look that
lists the server names that op (`reading.intent_op`). A create no look ever
listed, whose call never answered, is `never-arrived` past its pool's
provision timeout, journalled once. The delete gate journals its own
`intent` and `result` lines (fleet/gate.py). A listed server still up that
carries a `draining` intent no operation of this command runs is
`open-intent` once that intent is past its deadline: the controller's own
(its intent line in this journal, written by `cassini fleet reconcile`,
which cron runs one at a time) at the next look; any other writer's, a
kill's or the idle guard's, the unreachable timeout after its intent line,
or when this journal holds none, after the `seen` line the first look to
see it journals. The controller's own deletion that waits for a disk
snapshot (`snapshotting`) is not open: the snapshot's 3-hour `stuck` bounds
it. Look.over() names the ops the gate may write over, or revert.

A `seen` line records the intent the server carried, so a server that goes
once a look saw another writer's deletion coming reads as that deletion,
expected: Hetzner removes a deleted server and its labels at once, and the
idle guard deletes within seconds of its intent (cassini-2i57.60). A look
that finds a seen intent gone from its server journals the seen line's end
(outcome `ended`, with the intent the server carries now), so the next one
of the same op on that server, the idle guard's every time, is seen afresh
and its deadline counts from its own line.

The carried lines (the page's "Tracing", cassini-2i57.36). When the journal
rotates (fleet/journal.py), Look.carry makes the lines its next file starts
with, from every line the old one holds, read here as a look reads them, so
that a look of the next file compares, reports and journals what it would
have of the old one. One `carried` line per server whose last phase is not
gone: its recorded phase and since when, its intent, its newest creation
time, its `unknown` episode and the deadline episodes it is in, its last
step for the report, and each operation's intent on it that was not
withdrawn, with that operation's intent line, its last result and when a
look first saw it there; after it, one `carried` run line per live run on
it. A server with a recorded phase is carried until a look witnesses it
gone (an `orphaned` one until an operator closes it). One no look ever
recorded a phase for is carried only while it holds such state and the
rotating look did not miss it (missed: its pool's listing did not return
it, or its pool is no longer configured, so no listing will): no look reads
it by id, so nothing else would ever close it. A server whose last phase is
gone is carried as gone, its ids alone, while the rotating look did not
miss it: EC2 lists a terminated instance with its labels for up to an hour,
and only the journal's gone line keeps a look from reading the step to gone
again off those labels (compare()'s loop over the listed gone). Last, one
`carried` line, with no server id, per create still waiting to be listed:
its intent line, whose time its never-arrived deadline counts from.
"""

from __future__ import annotations

import math
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from cassini.fleet import domain, phases, policy
from cassini.fleet.billing import (
    MAX_CHARGES,
    Charge,
    History,
    Resource,
    Usage,
    merge_resource,
    validate_charges,
)
from cassini.fleet.domain import (
    BUSY_AT_LABEL,
    INTENT_LABEL,
    POOL_LABEL,
    SEEN_AT_LABEL,
    CloudServer,
    MachineView,
    Pool,
    Recorded,
)
from cassini.fleet.inventory import FleetStatus, OrphanScan
from cassini.fleet.phases import Anomaly, Intent, Outcome, Phase, Step
from cassini.fleet.ports import CloudReader, Gone

SERVER = "server"
RUN = "run"
BILLING = "billing"
# What a deadline anomaly's lines say: it started, or it no longer holds.
STARTED = "started"
ENDED = "ended"
# An operation's own lines (the page's "Tracing"): its intent, written
# before its call, and what the call came to.
INTENT = "intent"
RESULT = "result"
# The first look to see a draining intent this journal holds no line for:
# its deadline counts from here. With the outcome ENDED, a look found it
# gone from its server.
SEEN = "seen"
# The verbs of the operations that open an intent.
CREATE = "create"
DELETE = "delete"
# The command whose own intents are past their deadline at its next look:
# cron runs it one at a time (scripts/fleet-cron.sh's flock).
CONTROLLER = "cassini fleet reconcile"
# A line an operation journals of itself, not a step a look observed.
_OWN_LINES = frozenset({INTENT, RESULT, SEEN})
# A line a rotation starts the next file with: what the old file held of one
# open resource (the module docstring).
CARRIED = "carried"
# The ids a server's carried line names it by, beside its server id.
_NAMES = ("server", "pool", "provider", "image_id")
# What a server's carried line keeps of its last step: what the report of
# its last transition reads, and the step's op.
_LAST = ("from", "to", "class", "event", "anomaly", "at", "op")


def _phase(raw: object) -> Phase | None:
    try:
        return Phase(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


def _intent(raw: object) -> Intent | None:
    try:
        return Intent(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


@dataclass
class _History:
    """What the journal says of one server: its last line of a step, its
    last recorded phase and intent, its open episodes, and its open run
    links. An operation's own lines (intent, result, seen) are no step:
    they set its intent and nothing else."""

    last: dict[str, Any] | None = None
    phase: Phase | None = None
    intent: Intent | None = None
    unknown_since: str | None = None
    episodes: dict[str, str] = field(default_factory=dict)
    runs: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The newest creation time any of its lines read, for a read by id: a
    # provider whose reads lag its writes (EC2) witnesses gone only for a
    # server old enough, and an episode's line carries no reading.
    created_at: str | None = None
    # When the journal recorded its phase: the `at` of the line that changed
    # it, the journal's own phase-since (cassini-2i57.36).
    since: str | None = None
    # The names its lines give it (_NAMES), the latest of each, for a
    # carried line.
    ids: dict[str, Any] = field(default_factory=dict)


def histories(lines: Sequence[Mapping[str, Any]]) -> dict[str, _History]:
    """Each server's history, by server id, from the journal's lines in order."""
    found: dict[str, _History] = {}
    for line in lines:
        if line.get("entity") not in {SERVER, RUN}:
            continue
        sid = line.get("server_id")
        if not isinstance(sid, str) or not sid:
            continue
        history = found.setdefault(sid, _History())
        if line.get("entity") == RUN:
            # A carried run line is a live one.
            key = str(line.get("run_id") or line.get("wid") or "")
            if line.get("to") == "live":
                history.runs[key] = dict(line)
            else:
                history.runs.pop(key, None)
            continue
        if line.get("entity") != SERVER:
            continue
        history.ids |= {key: line[key] for key in _NAMES if line.get(key) is not None}
        if line.get("event") == CARRIED:
            _carried_into(history, line)
            continue
        if line.get("event") in _OWN_LINES:
            # A seen line too: what the server carried when a look saw it.
            if "intent" in line:
                history.intent = _intent(line.get("intent"))
            continue
        history.last = dict(line)
        reading = line.get("reading")
        if isinstance(reading, dict) and isinstance(reading.get("created_at"), str):
            history.created_at = reading["created_at"]
        if line.get("event") == "anomaly" and line.get("outcome") in (STARTED, ENDED):
            name = str(line.get("anomaly"))
            if line.get("outcome") == STARTED:
                history.episodes[name] = str(line.get("at"))
            else:
                history.episodes.pop(name, None)
            continue
        to = _phase(line.get("to"))
        if to is Phase.UNKNOWN:
            history.unknown_since = str(line.get("at"))
        elif _phase(line.get("from")) is Phase.UNKNOWN:
            history.unknown_since = None
        if to is not None and to not in phases.UNRECORDED:
            if to is not history.phase:
                history.since = str(line.get("at"))
            history.phase = to
        if "intent" in line:
            history.intent = _intent(line.get("intent"))
    return found


def _text(raw: object) -> str | None:
    return raw if isinstance(raw, str) else None


def reclaimed_run(lines: Sequence[Mapping[str, Any]], *, server: str, pool: str, wid: str, run_id: str) -> str | None:
    """The provider server id of an exactly witnessed reclaimed run.

    A missing provider listing is not a reclaim. Only a run-link transition
    written when a look witnessed reclamation can answer after that listing
    stops naming the server. The run identity prevents a reused server name
    or another run on the same machine from supplying its outcome.
    """
    for at in range(len(lines) - 1, -1, -1):
        line = lines[at]
        if (
            line.get("entity") == RUN
            and line.get("event") == "transition"
            and line.get("server") == server
            and line.get("pool") == pool
            and line.get("wid") == wid
            and line.get("run_id") == run_id
        ):
            sid = _text(line.get("server_id"))
            if not sid or line.get("to") != Phase.RECLAIMED.value:
                return None
            for witness in reversed(lines[:at]):
                if (
                    witness.get("entity") != SERVER
                    or witness.get("server_id") != sid
                    or witness.get("server") != server
                    or witness.get("pool") != pool
                ):
                    continue
                reading = witness.get("reading")
                reading = reading if isinstance(reading, Mapping) else {}
                path = reading.get("path")
                if (
                    witness.get("to") == Phase.RECLAIMED.value
                    or reading.get("reclaim") is True
                    or (isinstance(path, list) and Phase.RECLAIMED.value in path)
                ):
                    return sid
            return None
    return None


def reclaimed_after_launch(
    lines: Sequence[Mapping[str, Any]], *, server: str, pool: str, wid: str, run_id: str, launched_at: float
) -> str | None:
    """A positive server reclaim enclosing a known launch, without claiming run liveness.

    Older controllers recorded server transitions without run links. The
    instance's creation, the client's immutable launch time, and the reclaim
    observation must form one ordered lifetime. A known ended run or more
    than one matching provider instance makes this fallback inconclusive.
    """
    if not math.isfinite(launched_at):
        return None
    candidates = set()
    linked_instances = set()
    for line in lines:
        if line.get("server") != server or line.get("pool") != pool:
            continue
        if line.get("entity") == RUN and line.get("wid") == wid and line.get("run_id") == run_id:
            if line.get("to") == "ended":
                return None
            linked = line.get("server_id")
            if isinstance(linked, str) and linked:
                linked_instances.add(linked)
        if line.get("entity") != SERVER or not isinstance(line.get("server_id"), str) or not line["server_id"]:
            continue
        reading = line.get("reading")
        if not isinstance(reading, Mapping):
            continue
        path = reading.get("path")
        if not (
            line.get("to") == Phase.RECLAIMED.value
            or reading.get("reclaim") is True
            or (isinstance(path, list) and Phase.RECLAIMED.value in path)
        ):
            continue
        try:
            created = datetime.fromisoformat(reading["created_at"])
            observed = datetime.fromisoformat(line["at"])
            if created.tzinfo is None or observed.tzinfo is None:
                continue
            if created.timestamp() <= launched_at <= observed.timestamp():
                candidates.add(line["server_id"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    if len(candidates) != 1 or linked_instances - candidates:
        return None
    return next(iter(candidates))


def _carried_into(history: _History, line: Mapping[str, Any]) -> None:
    """A carried server line (carried()): what the old file held of the
    server, as histories() read it there."""
    reading = line.get("reading")
    held: Mapping[str, Any] = reading if isinstance(reading, Mapping) else {}
    phase = _phase(line.get("to"))
    history.phase = phase if phase not in phases.UNRECORDED else None
    history.intent = _intent(line.get("intent"))
    history.since = _text(held.get("since"))
    history.created_at = _text(held.get("created_at"))
    history.unknown_since = _text(held.get("unknown_since"))
    episodes = held.get("episodes")
    history.episodes = {str(k): str(v) for k, v in episodes.items()} if isinstance(episodes, Mapping) else {}
    last = held.get("last")
    names = {key: line.get(key) for key in ("server_id", *_NAMES)}
    history.last = {**names, **last} if isinstance(last, Mapping) else None


@dataclass
class _Op:
    """What the journal says of one operation's intent, by its op."""

    # Its own intent line, written before its call.
    line: dict[str, Any] | None = None
    # Its last result line's outcome.
    result: str | None = None
    # A look's step named it (`reading.intent_op`): its server was listed.
    arrived: bool = False
    # A `never-arrived` line closed it.
    closed: bool = False
    # When a look first saw it on each server, by server id, for an intent
    # this journal holds no line of its own for.
    seen: dict[str, str] = field(default_factory=dict)
    # The servers its intent, result and seen lines name, by id.
    servers: set[str] = field(default_factory=set)
    # Its last result withdrew its intent (the line's intent is null): no
    # label holds it any longer.
    withdrawn: bool = False


def operations(lines: Sequence[Mapping[str, Any]]) -> dict[str, _Op]:
    """Each operation's intent, by op, from the journal's lines in order."""
    found: dict[str, _Op] = {}
    for line in lines:
        op = line.get("op")
        if line.get("entity") != SERVER or not isinstance(op, str):
            continue
        reading = line.get("reading")
        if isinstance(reading, dict) and isinstance(reading.get("intent_op"), str):
            found.setdefault(reading["intent_op"], _Op()).arrived = True
        event = line.get("event")
        sid = line.get("server_id")
        if event in _OWN_LINES and isinstance(sid, str) and sid:
            found.setdefault(op, _Op()).servers.add(sid)
        if event == INTENT:
            known = found.setdefault(op, _Op())
            known.line, known.withdrawn = dict(line), False
        elif event == RESULT:
            known = found.setdefault(op, _Op())
            known.result, known.withdrawn = str(line.get("outcome")), line.get("intent") is None
        elif event == SEEN and line.get("outcome") == ENDED:
            found.setdefault(op, _Op()).seen.pop(str(line.get("server_id")), None)
        elif event == SEEN:
            found.setdefault(op, _Op()).seen.setdefault(str(line.get("server_id")), str(line.get("at")))
        elif event == "anomaly" and line.get("anomaly") == Anomaly.NEVER_ARRIVED.value:
            found.setdefault(op, _Op()).closed = True
        elif event == CARRIED and isinstance(reading, Mapping):
            _intents_into(found, sid if isinstance(sid, str) and sid else None, reading.get("intents"))
    return found


def _intents_into(found: dict[str, _Op], sid: str | None, intents: object) -> None:
    """The intents a carried line holds (carried()): what the old file held
    of each operation, as operations() read it there."""
    for op, held in intents.items() if isinstance(intents, Mapping) else ():
        if not isinstance(held, Mapping):
            continue
        known = found.setdefault(str(op), _Op())
        if isinstance(held.get("line"), Mapping):
            known.line = dict(held["line"])
        if isinstance(held.get("result"), str):
            known.result = held["result"]
        if sid is not None:
            known.servers.add(sid)
            if isinstance(held.get("seen"), str):
                known.seen.setdefault(sid, held["seen"])


@dataclass(frozen=True)
class Seen:
    """One server as this look compared it."""

    name: str
    server_id: str
    pool: str | None
    provider: str
    observed: Phase
    recorded: Recorded
    step: Step | None = None
    # Each anomaly that holds at this look, and why, in words.
    anomalies: tuple[tuple[Anomaly, str], ...] = ()
    # The runs whose link this step ends (lost or reclaimed), by run id.
    ended_runs: tuple[str, ...] = ()
    # The journal's last line for the server, before this look.
    last: Mapping[str, Any] | None = None
    # The phase this look records on the server, through the one label
    # writer (reconcile._write_stamps, domain.recorded_labels); None when it
    # records none: no step, a listing that returned it gone, or a record
    # it cannot read.
    records: Phase | None = None
    # Whether a provider listing returned it (a gone witness included).
    listed: bool = True
    # The op of the draining intent on it when this look found it past its
    # deadline, or when it is the controller's own deletion waiting for a
    # snapshot: the gate may write over it, and a keeping verdict reverts it.
    over: frozenset[str] = frozenset()

    @property
    def last_transition(self) -> dict[str, Any] | None:
        """The server's last change of phase: this look's step, not yet
        journalled, or the journal's last line for it."""
        if self.step is not None:
            klass = self.step.klass.value if self.step.klass is not None else None
            return {
                "from": self.step.recorded.value if self.step.recorded is not None else None,
                "to": self.step.observed.value,
                "class": klass,
                "event": self.step.event,
                "at": None,
            }
        if self.last is None:
            return None
        keys = ("from", "to", "class", "event", "at")
        return {key: self.last.get(key) for key in keys}


@dataclass(frozen=True)
class Look:
    """What one look compared: every server it can name, and the journal
    lines its changes make. `op` ties the lines to this look."""

    op: str
    at: datetime
    seen: tuple[Seen, ...] = ()
    lines: tuple[dict[str, Any], ...] = ()
    # Why a server the journal names could not be read by id, or why the
    # journal could not be read.
    errors: tuple[str, ...] = ()
    # The command its lines name, the servers its listings returned, by id
    # (the listed gone included), the pools it listed, and the pools the
    # configuration names: what a rotation's carried lines read of it
    # (carry()).
    writer: str = ""
    listed: frozenset[str] = frozenset()
    pools: frozenset[str] = frozenset()
    configured: frozenset[str] = frozenset()
    orphaned: tuple[Seen, ...] = ()
    orphan_listing_errors: Mapping[str, str] = field(default_factory=dict)

    def carry(self, journal: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """The lines a rotation starts the journal's next file with, made
        of every line the old one holds (carried(), the module docstring),
        under this look's op and writer. This look missed a server when its
        listing of the server's pool did not return it, or the pool is no
        longer configured, so no listing will; a pool it could not list
        misses nothing."""

        def missed(sid: str, pool: object) -> bool:
            return sid not in self.listed and (pool in self.pools or pool not in self.configured)

        return carried(journal, op=self.op, writer=self.writer, missed=missed)

    def of(self, server_id: str | None) -> Seen | None:
        return next((s for s in self.seen if s.server_id == server_id), None)

    def records(self, server_id: str | None) -> Phase | None:
        """The phase this look records on the server, or None."""
        seen = self.of(server_id)
        return seen.records if seen is not None else None

    def over(self, server_id: str | None) -> frozenset[str]:
        """The op of a draining intent on the server that the gate may write
        over, or revert (Seen.over); none for any other."""
        seen = self.of(server_id)
        return seen.over if seen is not None else frozenset()

    @property
    def anomalies(self) -> tuple[tuple[Seen, Anomaly, str], ...]:
        return tuple((s, anomaly, why) for s in (*self.seen, *self.orphaned) for anomaly, why in s.anomalies)

    @property
    def stuck(self) -> bool:
        """A deadline passed and its exit did not happen: the command exits
        nonzero (the page's `stuck`)."""
        return any(anomaly is Anomaly.STUCK for _, anomaly, _ in self.anomalies)


# Reads one server by id through its pool's provider (ports.CloudReader).
ReaderFor = Callable[[Pool], CloudReader]


def compare(
    fleet: FleetStatus,
    journal: Sequence[Mapping[str, Any]],
    readers: ReaderFor,
    *,
    writer: str,
    op: str | None = None,
    orphan_scan: OrphanScan | None = None,
) -> Look:
    """This look's comparison of `fleet` with what the servers record and
    the journal holds (module docstring). `writer` names the command on each
    line; `op` this look's id, a fresh one when None."""
    op = op or secrets.token_hex(6)
    now = fleet.observed_at
    known = histories(journal)
    ops = operations(journal)
    builder = _Lines(op, writer)
    seen: list[Seen] = []
    errors: list[str] = []
    named: set[str] = set()
    for view in fleet.machines:
        server, pool = view.machine.server, fleet.pool_named(view.machine.pool)
        if server is None or pool is None:
            continue
        named.add(server.id)
        seen.append(_listed(server, pool, view, known.get(server.id), now, builder, ops))
    for machine in fleet.gone:
        server, pool = machine.server, fleet.pool_named(machine.pool)
        if server is None or pool is None or server.id in named:
            continue
        named.add(server.id)
        history = known.get(server.id)
        if history is not None and history.phase in phases.TERMINAL:
            continue
        seen.append(_listed(server, pool, None, history, now, builder, ops))
    for sid, history in known.items():
        if sid in named or history.phase is None or history.phase in phases.TERMINAL or history.last is None:
            continue
        pool = fleet.pool_named(str(history.last.get("pool")))
        if pool is None or pool.name in fleet.pool_errors:
            # Report removed pools separately. Failed listings give no absence evidence.
            continue
        found, error = _read_by_id(readers, pool, sid, history)
        if error is not None:
            errors.append(error)
        seen.append(_unlisted(sid, pool, history, found, now, builder))
    seen.extend(_never_arrived(fleet, ops, now, builder))
    listed = frozenset(m.server.id for m in (*(v.machine for v in fleet.machines), *fleet.gone) if m.server is not None)
    pools = frozenset(pool.name for pool in fleet.pools if pool.name not in fleet.pool_errors)
    configured = frozenset(pool.name for pool in fleet.pools)
    return Look(
        op,
        now,
        tuple(seen),
        tuple(builder.lines),
        tuple(errors),
        writer,
        listed,
        pools,
        configured,
        orphaned=_orphaned(fleet, orphan_scan, known, configured),
        orphan_listing_errors=orphan_scan.errors if orphan_scan is not None else {},
    )


def _orphaned(
    fleet: FleetStatus,
    scan: OrphanScan | None,
    known: Mapping[str, _History],
    configured: frozenset[str],
) -> tuple[Seen, ...]:
    """Report provider sightings and fall back to still-open journal records."""
    witnessed: set[str] = set()
    found: list[Seen] = []
    for provider, server in scan.servers if scan is not None else ():
        pool = server.labels.get(POOL_LABEL) or None
        history = known.get(server.id)
        if history is not None and _matches_history(server, provider.value, history):
            witnessed.add(server.id)
        if pool not in configured and not server.gone:
            why = (
                "its pool is no longer configured; restore the pool or check the server with its provider"
                if pool is not None
                else "its cassini.pool label is missing or empty; check the server with its provider"
            )
            found.append(
                Seen(
                    server.name,
                    server.id,
                    pool,
                    provider.value,
                    Phase.UNKNOWN,
                    domain.recorded(server.labels),
                    anomalies=((Anomaly.ORPHANED, why),),
                )
            )
    for machine in (*(view.machine for view in fleet.machines), *fleet.gone):
        managed, current_pool = machine.server, fleet.pool_named(machine.pool)
        if managed is not None and current_pool is not None:
            history = known.get(managed.id)
            if history is not None and _matches_history(managed, current_pool.provider.value, history):
                witnessed.add(managed.id)
    for sid, history in known.items():
        if sid in witnessed or history.phase is None or history.phase in phases.TERMINAL:
            continue
        pool = _text(history.ids.get("pool"))
        if not pool or pool in configured:
            continue
        name = _text(history.ids.get("server")) or sid
        provider_name = _text(history.ids.get("provider")) or ""
        why = "the journal names an open server in a removed pool; its current provider state is unverified"
        found.append(
            Seen(
                name,
                sid,
                pool,
                provider_name,
                Phase.UNKNOWN,
                Recorded(history.phase, None, history.intent),
                anomalies=((Anomaly.ORPHANED, why),),
                listed=False,
            )
        )
    return tuple(found)


def _matches_history(server: CloudServer, provider: str, history: _History) -> bool:
    if history.ids.get("provider") != provider:
        return False
    created = _when(history.created_at)
    if created is not None:
        # Older transition lines keep creation times to the second.
        return server.created_at.replace(microsecond=0) == created.replace(microsecond=0)
    return server.name == history.ids.get("server") and server.labels.get(POOL_LABEL) == history.ids.get("pool")


def carried(
    journal: Sequence[Mapping[str, Any]], *, op: str, writer: str, missed: Callable[[str, object], bool]
) -> list[dict[str, Any]]:
    """The carried lines of every open resource the journal's lines name
    (the module docstring), in the order the journal first names each.
    `missed(server id, pool)` says the rotating look missed the server
    (Look.carry): no listing returns it now."""
    known = histories(journal)
    ops = operations(journal)
    out = _Lines(op, writer)
    kept: dict[str, dict[str, dict[str, Any]]] = {}
    for name, state in sorted(ops.items()):
        if _create(state) or state.withdrawn:
            continue
        for sid in sorted(state.servers):
            history = known.get(sid)
            if history is not None and history.phase not in phases.TERMINAL:
                held = {"line": state.line, "result": state.result, "seen": state.seen.get(sid)}
                kept.setdefault(sid, {})[name] = held
    for sid, history in known.items():
        if history.phase in phases.TERMINAL:
            # Listed gone (EC2's terminated, for up to an hour), its labels
            # still recording its last phase: only this line keeps the next
            # look from reading its step to gone again.
            if not missed(sid, history.ids.get("pool")):
                names = {"server_id": sid, **{key: history.ids.get(key) for key in _NAMES}}
                out.add(CARRIED, SERVER, names, to=history.phase.value)
            continue
        intents = kept.get(sid, {})
        if history.phase is None:
            holds = bool(history.last or history.unknown_since or history.episodes or history.runs or intents)
            if not holds or missed(sid, history.ids.get("pool")):
                continue
        ids = {"server_id": sid, **{key: history.ids.get(key) for key in _NAMES}}
        reading = {
            "since": history.since,
            "created_at": history.created_at,
            "unknown_since": history.unknown_since,
            "episodes": dict(history.episodes),
            "last": {key: history.last.get(key) for key in _LAST} if history.last is not None else None,
            "intents": intents,
        }
        out.add(
            CARRIED,
            SERVER,
            ids,
            to=history.phase.value if history.phase is not None else None,
            intent=history.intent.value if history.intent is not None else None,
            reading=reading,
        )
        for run in history.runs.values():
            run_ids = {**ids, "run_id": run.get("run_id"), "wid": run.get("wid"), "slot": run.get("slot")}
            out.add(CARRIED, RUN, run_ids, to="live")
    for name, state in sorted(ops.items()):
        line = state.line
        if line is None or not _create(state) or state.result is not None or state.arrived or state.closed:
            continue
        ids = {"server_id": None, "wid": line.get("wid"), **{key: line.get(key) for key in _NAMES}}
        held = {"line": dict(line), "result": None, "seen": None}
        out.add(CARRIED, SERVER, ids, intent=line.get("intent"), verb=CREATE, reading={"intents": {name: held}})
    return out.lines


def _create(state: _Op) -> bool:
    return state.line is not None and state.line.get("verb") == CREATE


def _never_arrived(fleet: FleetStatus, ops: Mapping[str, _Op], now: datetime, lines: _Lines) -> list[Seen]:
    """Each create whose intent line no result line answered, that no look
    listed (no listed server carries its op, and no step named it), past
    its pool's provision timeout: `never-arrived`, journalled once, with no
    provider call. A create that answered named its server, which is
    followed by its id from then on; one refused closed its intent."""
    labelled = {
        domain.recorded(m.server.labels).op
        for m in (*(v.machine for v in fleet.machines), *fleet.gone)
        if m.server is not None
    }
    found = []
    for op, known in sorted(ops.items()):
        line = known.line
        if line is None or line.get("verb") != CREATE or known.result is not None:
            continue
        if known.closed or known.arrived or op in labelled:
            continue
        pool = fleet.pool_named(str(line.get("pool")))
        asked = _when(line.get("at"))
        if pool is None or pool.name in fleet.pool_errors or asked is None:
            continue
        if now < asked + timedelta(seconds=pool.timeouts.provision_s):
            continue
        name = str(line.get("server") or "")
        why = (
            f"{name}, asked of pool {pool.name} at {policy.at(asked)}, was never listed and its create never "
            "answered, past the provision timeout: the waiting run asks again; no provider call"
        )
        lines.add_of(
            op,
            "anomaly",
            {**server_ids(name, None, pool), "wid": line.get("wid")},
            **{"class": "anomaly", "anomaly": Anomaly.NEVER_ARRIVED.value, "intent": Intent.REQUESTED.value},
        )
        record = Recorded(None, None, Intent.REQUESTED, op)
        anomaly = ((Anomaly.NEVER_ARRIVED, why),)
        found.append(Seen(name, "", pool.name, pool.provider.value, Phase.UNKNOWN, record, None, anomaly, listed=False))
    return found


def _read_by_id(
    readers: ReaderFor, pool: Pool, sid: str, history: _History
) -> tuple[CloudServer | Gone | None, str | None]:
    created = _when(history.created_at)
    try:
        return readers(pool).read_server(sid, created), None
    except Exception as exc:  # noqa: BLE001 -- no answer is no witness: the server stays unknown, and is reported
        return None, f"server {sid} of pool {pool.name}, which the journal names, could not be read by id: {exc}"


class _Lines:
    """The journal lines of one look, in order (the page's "Tracing")."""

    def __init__(self, op: str, writer: str) -> None:
        self.op, self.writer = op, writer
        self.lines: list[dict[str, Any]] = []

    def add(self, event: str, entity: str, ids: Mapping[str, str | None], **fields: Any) -> None:
        """One line of this look's."""
        self.lines.append(line(self.op, self.writer, event, entity, ids, **fields))

    def add_of(self, op: str, event: str, ids: Mapping[str, str | None], **fields: Any) -> None:
        """One server line this look writes of the operation `op`'s intent."""
        self.lines.append(line(op, self.writer, event, SERVER, ids, **fields))


def line(op: str, writer: str, event: str, entity: str, ids: Mapping[str, str | None], **fields: Any) -> dict[str, Any]:
    """One journal line with the page's fields ("Tracing"), every one
    present, null when not known; the journal stamps `at` and the host."""
    made: dict[str, Any] = {"writer": writer, "op": op, "event": event, "entity": entity}
    for key in ("run_id", "wid", "slot", "server_id", "server", "pool", "provider", "image_id"):
        made[key] = ids.get(key)
    for key in ("from", "to", "intent", "class", "anomaly", "verb", "outcome", "rule", "reading"):
        made[key] = fields.get(key)
    return made


def _ids(name: str, sid: str, pool: Pool) -> dict[str, str | None]:
    return {"server_id": sid, "server": name, "pool": pool.name, "provider": pool.provider.value}


def server_ids(name: str, sid: str | None, pool: Pool) -> dict[str, str | None]:
    """The ids a server's line carries (the page's "Tracing"); `sid` None
    before the provider has named the server."""
    return {"server_id": sid, "server": name, "pool": pool.name, "provider": pool.provider.value}


def _reading(server: CloudServer | None, view: MachineView | None, witness: str | None = None) -> dict[str, Any]:
    """The observation behind a line: the provider's own words and the
    adapter's row, the probe's answer, the live run ids, and the clocks."""
    reading: dict[str, Any] = {}
    if server is not None:
        reading |= {
            "status": server.status,
            "reported": server.reported.value,
            "reclaim": server.reclaimed,
            "created_at": server.created_at.isoformat(timespec="seconds"),
            "billing_created_at": server.created_at.isoformat(),
            "busy_at": server.labels.get(BUSY_AT_LABEL),
            "seen_at": server.labels.get(SEEN_AT_LABEL),
            "server_type": server.server_type,
            "location": server.location,
            "billing_dimensions": dict(server.billing_dimensions),
            "kind": server.labels.get(domain.FLEET_LABEL, "server"),
        }
    if view is not None:
        obs = view.observation
        reading |= {
            "complete": obs.complete,
            "failed_at": obs.failed_at.value if obs.failed_at is not None else None,
            "error": obs.error,
            "runs": sorted(_run_key(run) for run in view.live_runs),
        }
    if witness is not None:
        reading["witness"] = witness
    return reading


def _run_key(run: domain.ObservedRun) -> str:
    return run.run_id or run.id


def _listed(
    server: CloudServer,
    pool: Pool,
    view: MachineView | None,
    history: _History | None,
    now: datetime,
    lines: _Lines,
    ops: Mapping[str, _Op],
) -> Seen:
    """A server its pool's listing returned: live (`view`), or listed gone."""
    record = domain.recorded(server.labels)
    if record.phase is None and not record.unreadable and history is not None and view is None:
        # Listed gone, its labels recording nothing: its journal's last line does.
        record = Recorded(history.phase, None, history.intent)
    observed = view.phase if view is not None and view.phase is not None else Phase.GONE
    ids = _ids(server.name, server.id, pool)
    history = history or _History()
    anomalies: list[tuple[Anomaly, str]] = []
    step = None
    if record.unreadable:
        anomalies.append(
            (
                Anomaly.UNREADABLE_RECORD,
                f"{', '.join(record.unreadable)} hold a value this version cannot read; nothing is written over it",
            )
        )
    else:
        step = phases.classify(record.phase, record.intent, observed, reclaim_witness=server.reclaimed)
    reading = _reading(server, view)
    if record.op is not None:
        # The step of the first look that lists a created server names its
        # create's op, which closes that create's intent.
        reading["intent_op"] = record.op
    ended = _step_lines(step, record, observed, ids, reading, anomalies, history, lines, server.name)
    _unknown_lines(record, observed, history, ids, reading, lines)
    _deadlines(server, pool, record, observed, history, now, ids, anomalies, lines)
    over = _open_intent(server, pool, record, observed, history, ops, now, ids, anomalies, lines)
    if view is not None and view.observation.complete and not ended:
        _run_lines(view, history, ids, lines)
    records = observed if step is not None and view is not None and observed not in phases.UNRECORDED else None
    return Seen(
        server.name,
        server.id,
        pool.name,
        pool.provider.value,
        observed,
        record,
        step,
        tuple(anomalies),
        ended,
        history.last,
        records,
        over=over,
    )


def _open_intent(
    server: CloudServer,
    pool: Pool,
    record: Recorded,
    observed: Phase,
    history: _History,
    ops: Mapping[str, _Op],
    now: datetime,
    ids: Mapping[str, str | None],
    anomalies: list[tuple[Anomaly, str]],
    lines: _Lines,
) -> frozenset[str]:
    """A draining intent on a server still up that no operation of this
    command runs (the look runs before any): `open-intent` once past its
    deadline, journalled as an episode (the module docstring). Returns the
    op the gate may write over or revert: the intent's, when it is past its
    deadline or is the controller's own deletion waiting for a snapshot.

    A seen line of an op whose intent the server no longer carries ends
    here, unless the label cannot be read (the module docstring)."""
    op = record.op
    why = None
    over: frozenset[str] = frozenset()
    if INTENT_LABEL not in record.unreadable:
        for name, known in sorted(ops.items()):
            carried = record.intent is Intent.DRAINING and record.op == name
            if known.line is None and server.id in known.seen and not carried:
                now_intent = record.intent.value if record.intent is not None else None
                label = server.labels.get(INTENT_LABEL)
                lines.add_of(name, SEEN, ids, intent=now_intent, outcome=ENDED, reading={"label": label})
    if record.intent is Intent.DRAINING and op is not None and observed not in (Phase.DELETING, Phase.GONE):
        known = ops.get(op) or _Op()
        if known.line is not None and str(known.line.get("writer") or "").endswith(CONTROLLER):
            over = frozenset({op})
            if known.result != Outcome.SNAPSHOTTING.value:
                why = (
                    f"{server.name} carries draining.{op}, this controller's own deletion, which no operation "
                    f"runs now{_came_to(known.result)}: the gate decides again from this look's reading"
                )
        else:
            written = _when(known.line.get("at")) if known.line is not None else _when(known.seen.get(server.id))
            if written is None:
                # No line of its own here: this look's line starts its deadline.
                lines.add_of(op, SEEN, ids, intent=Intent.DRAINING.value, reading={"label": f"draining.{op}"})
            elif now >= written + timedelta(seconds=pool.timeouts.unreachable_s):
                over = frozenset({op})
                why = (
                    f"{server.name} carries draining.{op}, another writer's, since {policy.at(written)}: past the "
                    "unreachable timeout, and no operation of this command runs it; the gate decides again"
                )
    _episode(Anomaly.OPEN_INTENT, why, history, ids, anomalies, lines)
    return over


def _came_to(result: str | None) -> str:
    return "" if result is None else f" (its result: {result})"


def _unlisted(
    sid: str, pool: Pool, history: _History, found: CloudServer | Gone | None, now: datetime, lines: _Lines
) -> Seen:
    """A server the journal names as open that no listing returned, read by id."""
    last = history.last or {}
    name = str(last.get("server") or sid)
    ids = _ids(name, sid, pool)
    record = Recorded(history.phase, None, history.intent)
    witness = None
    reclaimed = False
    if isinstance(found, Gone):
        observed, witness = Phase.GONE, found.witness
    elif isinstance(found, CloudServer) and found.gone:
        observed, reclaimed = Phase.GONE, found.reclaimed
    else:
        observed = Phase.UNKNOWN
    step = phases.classify(record.phase, record.intent, observed, reclaim_witness=reclaimed)
    anomalies: list[tuple[Anomaly, str]] = []
    reading = _reading(found if isinstance(found, CloudServer) else None, None, witness)
    ended = _step_lines(step, record, observed, ids, reading, anomalies, history, lines, name)
    _unknown_lines(record, observed, history, ids, reading, lines)
    _deadlines(None, pool, record, observed, history, now, ids, anomalies, lines)
    # An open intent ends with its server.
    _episode(Anomaly.OPEN_INTENT, None, history, ids, anomalies, lines)
    return Seen(
        name,
        sid,
        pool.name,
        pool.provider.value,
        observed,
        record,
        step,
        tuple(anomalies),
        ended,
        history.last,
        listed=False,
    )


def _why(step: Step, name: str, ended: tuple[str, ...]) -> str:
    was = step.recorded.value if step.recorded is not None else "nothing"
    runs = f"; its runs {', '.join(ended)} are lost, and their callers rerun them" if ended else ""
    if step.anomaly is Anomaly.UNREQUESTED_DELETE:
        return (
            f"{name} went from {was} to {step.observed.value} with no draining intent and no reclaim the provider "
            f"names: deleted outside the fleet; no provider call{runs}"
        )
    if step.anomaly is Anomaly.OPERATION_FAILED:
        return f"its provider reports {name} failed, recorded {was}; the gate decides{runs}"
    if step.anomaly is Anomaly.REGRESSED:
        return f"{name} is booting again, recorded {was}: nothing is placed on it, and the unreachable rule times it"
    return f"{name} went from {was} to {step.observed.value}: no row of the transition table leads there{runs}"


def _step_lines(
    step: Step | None,
    record: Recorded,
    observed: Phase,
    ids: Mapping[str, str | None],
    reading: Mapping[str, Any],
    anomalies: list[tuple[Anomaly, str]],
    history: _History,
    lines: _Lines,
    name: str,
) -> tuple[str, ...]:
    """The step's line, and the lines of the run links it ends; the runs it ends."""
    if step is None:
        return ()
    end = phases.run_link_end(observed, step.path)
    ended = tuple(sorted(history.runs)) if end is not None else ()
    if step.anomaly is not None:
        anomalies.append((step.anomaly, _why(step, name, ended)))
    lines.add(
        step.event,
        SERVER,
        ids,
        **{
            "from": record.phase.value if record.phase is not None else None,
            "to": observed.value,
            "intent": record.intent.value if record.intent is not None else None,
            "class": step.klass.value if step.klass is not None else None,
            "anomaly": step.anomaly.value if step.anomaly is not None else None,
            "reading": {**reading, "path": [p.value for p in step.path]},
        },
    )
    for key in ended:
        run = history.runs[key]
        lines.add(
            "transition",
            RUN,
            {**ids, "run_id": run.get("run_id"), "wid": run.get("wid")},
            **{"from": "live", "to": end},
        )
    return ended


def _unknown_lines(
    record: Recorded,
    observed: Phase,
    history: _History,
    ids: Mapping[str, str | None],
    reading: Mapping[str, Any],
    lines: _Lines,
) -> None:
    """The start and the end of an `unknown` episode (invariant 9)."""
    was = record.phase.value if record.phase is not None else None
    if observed is Phase.UNKNOWN and history.unknown_since is None:
        lines.add("transition", SERVER, ids, **{"from": was, "to": Phase.UNKNOWN.value, "reading": dict(reading)})
    elif observed is not Phase.UNKNOWN and history.unknown_since is not None:
        lines.add(
            "transition", SERVER, ids, **{"from": Phase.UNKNOWN.value, "to": observed.value, "reading": dict(reading)}
        )


def _when(raw: object) -> datetime | None:
    """A journal line's `at`, or None when it names no time."""
    try:
        return datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


def _episode(
    anomaly: Anomaly,
    why: str | None,
    history: _History,
    ids: Mapping[str, str | None],
    anomalies: list[tuple[Anomaly, str]],
    lines: _Lines,
) -> None:
    """A deadline anomaly: reported on every look while it holds (`why`
    given), journalled once when it starts and once when it ends."""
    started = anomaly.value in history.episodes
    if why is not None:
        anomalies.append((anomaly, why))
        if not started:
            lines.add("anomaly", SERVER, ids, **{"class": "anomaly", "anomaly": anomaly.value, "outcome": STARTED})
    elif started:
        lines.add("anomaly", SERVER, ids, **{"class": "anomaly", "anomaly": anomaly.value, "outcome": ENDED})


def _deadlines(
    server: CloudServer | None,
    pool: Pool,
    record: Recorded,
    observed: Phase,
    history: _History,
    now: datetime,
    ids: Mapping[str, str | None],
    anomalies: list[tuple[Anomaly, str]],
    lines: _Lines,
) -> None:
    """The page's deadlines that end in a report: booting past its window
    (boot-timeout), and deleting or unknown past theirs (stuck)."""
    timeouts = pool.timeouts
    provision = timedelta(seconds=timeouts.provision_s)
    booting = None
    if (
        server is not None
        and observed in (Phase.BOOTING, Phase.UNREAD)
        and record.phase in (None, Phase.BOOTING)
        and SEEN_AT_LABEL not in server.labels
        and now >= server.created_at + provision
    ):
        booting = (
            f"booting since its creation at {policy.at(server.created_at)}, past the provision timeout with no "
            "complete reading; the provisioning rule decides"
        )
    _episode(Anomaly.BOOT_TIMEOUT, booting, history, ids, anomalies, lines)
    stuck = None
    since = policy.readable_stamp(record.since, now)
    if record.phase is Phase.DELETING and observed is Phase.DELETING and since is not None and now >= since + provision:
        stuck = f"deleting since {policy.at(since)}, past the provision timeout: the provider has not ended it"
    entered = _when(history.unknown_since)
    unreachable = timedelta(seconds=timeouts.unreachable_s)
    if observed is Phase.UNKNOWN and entered is not None and now >= entered + unreachable:
        stuck = (
            f"unknown since {policy.at(entered)}, past the unreachable timeout: neither listed nor witnessed gone; "
            "an operator closes it"
        )
    _episode(Anomaly.STUCK, stuck, history, ids, anomalies, lines)


def _run_lines(view: MachineView, history: _History, ids: Mapping[str, str | None], lines: _Lines) -> None:
    """The run links a complete reading shows going live, and the open ones
    it no longer shows live: ended (the page's "Run link")."""
    live = {_run_key(run): run for run in view.live_runs}
    for key, run in sorted(live.items()):
        if key not in history.runs:
            lines.add("transition", RUN, {**ids, "run_id": run.run_id, "wid": run.id}, **{"from": None, "to": "live"})
    for key, line in sorted(history.runs.items()):
        if key not in live:
            run_ids = {**ids, "run_id": line.get("run_id"), "wid": line.get("wid")}
            lines.add("transition", RUN, run_ids, **{"from": "live", "to": "ended"})


def billing_create_receipt(pool: Pool, server: CloudServer, creator: str | None) -> dict[str, Any] | None:
    """A positive provider-clock create fact, independent of workload health.

    AWS CreateFleet supplies a local reply clock, not LaunchTime; its raw
    operation result remains evidence until the first exact provider reading.
    """
    if server.billing_dimensions.get("created-at-basis") == "observed-create-response":
        return None
    return billing_resource_line(
        Resource(
            pool.provider.value,
            pool.name,
            server.id,
            server.name,
            server.created_at,
            None,
            server.server_type,
            server.location,
            server.labels.get(domain.FLEET_LABEL, "server"),
            server.billing_dimensions,
            creator,
        )
    )


def billing_resource_line(resource: Resource) -> dict[str, Any]:
    """The billing generation and any positive terminal clock, in the journal."""
    return line(
        "billing",
        CONTROLLER,
        "billing-resource",
        BILLING,
        {
            "provider": resource.provider,
            "pool": resource.pool,
            "server_id": resource.server_id,
            "server": resource.name,
        },
        reading={
            "billing_version": 1,
            "started_at": resource.started_at.isoformat(),
            "ended_at": resource.ended_at.isoformat() if resource.ended_at else None,
            "server_type": resource.server_type,
            "location": resource.location,
            "kind": resource.kind,
            "dimensions": dict(resource.dimensions),
            "creator": resource.creator,
            "end_basis": resource.end_basis,
        },
    )


def billing_charge_line(charge: Charge) -> dict[str, Any]:
    return line(
        "billing",
        CONTROLLER,
        "priced" if charge.amount is not None else "pricing-failed",
        "cost",
        {},
        reading={
            "billing_version": 1,
            "resource_key": charge.resource_key,
            "component": charge.component,
            "started_at": charge.started_at.isoformat(),
            "ended_at": charge.ended_at.isoformat() if charge.ended_at else None,
            "amount": str(charge.amount) if charge.amount is not None else None,
            "currency": charge.currency,
            "rule": charge.rule,
            "rates": [list(rate) for rate in charge.rates],
            "error": charge.error,
            "provenance": charge.provenance,
            "quoted_at": charge.quoted_at.isoformat() if charge.quoted_at else None,
            "status": charge.status,
        },
    )


def billing_usage_line(usage: Usage) -> dict[str, Any]:
    return line(
        "billing",
        CONTROLLER,
        "usage",
        BILLING,
        {"server": usage.server, "wid": usage.wid, "run_id": usage.run_id},
        reading={
            "billing_version": 1,
            "resource_key": usage.resource_key,
            "started_at": usage.started_at.isoformat(),
            "ended_at": usage.ended_at.isoformat() if usage.ended_at else None,
            "project": usage.project,
            "initiator": usage.initiator,
            "canonical_identity": usage.canonical_identity,
            "time_basis": usage.time_basis,
        },
    )


def _billing_time(raw: Any) -> datetime:
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        raise ValueError("billing timestamp has no timezone")
    return value


def _billing_charge(data: Mapping[str, Any]) -> Charge:
    if data.get("billing_version") != 1:
        raise ValueError("unsupported billing version")
    if data.get("amount") is not None and not isinstance(data["amount"], str):
        raise ValueError("billing money must be an exact decimal string")
    return Charge(
        str(data["resource_key"]),
        str(data["component"]),
        _billing_time(data["started_at"]),
        _billing_time(data["ended_at"]),
        Decimal(data["amount"]) if data.get("amount") is not None else None,
        data.get("currency"),
        str(data["rule"]),
        tuple(tuple(pair) for pair in data.get("rates", ())),
        data.get("error"),
        str(data.get("provenance", "provider-catalogue")),
        _billing_time(data["quoted_at"]) if data.get("quoted_at") else None,
        str(data.get("status", "computed")),
    )


def billing_charge_set_line(resource: Resource, charges: tuple[Charge, ...]) -> dict[str, Any]:
    """One parseable JSON object is the atomic semantic pricing envelope."""
    validate_charges(resource, charges)
    return line(
        "billing",
        CONTROLLER,
        "priced-set",
        "cost",
        {},
        reading={
            "billing_version": 1,
            "resource_key": resource.key,
            "charges": [billing_charge_line(charge)["reading"] for charge in charges],
        },
    )


def billing_history(lines: Sequence[Mapping[str, Any]]) -> History:
    """Project all files once; rotation carries state, never another charge.

    Old transition-only records retain their observed intervals and missing
    dimensions explicitly. They never inherit today's pool settings/rate.
    """
    resources: dict[str, Resource] = {}
    charges: dict[tuple, Charge] = {}
    uses: dict[tuple[str, str, str], Usage] = {}
    issues: list[str] = []
    old: dict[tuple[str, str, str, datetime], Resource] = {}
    old_runs: dict[tuple[str, str], Mapping[str, Any]] = {}
    provisional: list[tuple[tuple[str, str, str], str, datetime]] = []
    recorded_resources: set[str] = set()
    settlement_cursor = None
    carried_servers: set[str] = set()
    conflicting_charges: set[tuple] = set()
    incomplete_usages: dict[tuple[str, str, str], str] = {}
    envelopes: dict[str, tuple[Charge, ...]] = {}
    envelope_order: dict[str, int] = {}
    priced_resources: set[str] = set()
    superseded_builder_ends: dict[str, set[datetime]] = {}
    attempt_failures: dict[str, tuple[int, str]] = {}
    for sequence, row in enumerate(lines):
        event = row.get("event")
        if event == CARRIED:
            if isinstance(row.get("server_id"), str):
                carried_servers.add(row["server_id"])
            continue
        data = row.get("reading") or {}
        if not isinstance(data, Mapping):
            issues.append("invalid journal reading in billing history")
            continue
        try:
            if event == "settlement-cursor":
                settlement_cursor = _text(data.get("resource_key"))
            elif event == "pricing-attempt-failed":
                attempt_failures[str(data["resource_key"])] = (sequence, str(data["message"]))
            elif event == "billing-incomplete":
                incomplete_usages[
                    (str(data["resource_key"]), str(row.get("wid") or ""), str(row.get("run_id") or "unknown"))
                ] = str(data["message"])
            elif event == "billing-resource":
                if data.get("billing_version") != 1:
                    raise ValueError("unsupported billing version")
                resource = Resource(
                    str(row["provider"]),
                    str(row["pool"]),
                    str(row["server_id"]),
                    str(row["server"]),
                    _billing_time(data["started_at"]),
                    _billing_time(data["ended_at"]) if data.get("ended_at") else None,
                    data["server_type"],
                    data["location"],
                    str(data.get("kind", "server")),
                    data.get("dimensions", {}),
                    data.get("creator"),
                    str(data.get("end_basis", "observed-gone")),
                )
                previous = resources.get(resource.key)
                recorded_resources.add(resource.key)
                if previous is not None:
                    incoming = resource
                    resource = merge_resource(
                        previous, incoming, prefer_termination=resource.key not in priced_resources
                    )
                    if resource.kind == "builder":
                        for earlier in (previous, incoming):
                            if earlier.ended_at is not None and earlier.ended_at != resource.ended_at:
                                superseded_builder_ends.setdefault(resource.key, set()).add(earlier.ended_at)
                        if previous.ended_at is not None and resource.ended_at != previous.ended_at:
                            # This unpriced envelope covers a superseded period.
                            envelopes.pop(resource.key, None)
                resources[resource.key] = resource
            elif event == "priced-set":
                entries = data.get("charges")
                if (
                    data.get("billing_version") != 1
                    or not isinstance(entries, list)
                    or not 1 <= len(entries) <= MAX_CHARGES
                ):
                    raise ValueError("invalid bounded pricing envelope")
                envelope_key = str(data["resource_key"])
                envelope = tuple(_billing_charge(item) for item in entries)
                witnessed = resources.get(envelope_key)
                if witnessed is not None and witnessed.kind == "builder":
                    # A concurrent reconcile can finish pricing a builder
                    # after a closer terminal receipt is already journalled.
                    # Leave that old set out when replaying the append order.
                    end = max((charge.ended_at for charge in envelope if charge.ended_at is not None), default=None)
                    if end is not None and end in superseded_builder_ends.get(envelope_key, ()):
                        validate_charges(replace(witnessed, ended_at=end), envelope)
                        continue
                    validate_charges(witnessed, envelope)
                envelopes[envelope_key] = envelope
                envelope_order[envelope_key] = sequence
                if any(charge.amount is not None for charge in envelope):
                    priced_resources.add(envelope_key)
            elif event in {"priced", "pricing-failed"} and row.get("entity") == "cost":
                charge = _billing_charge(data)
                previous_charge = charges.get(charge.key)
                if previous_charge is not None and previous_charge.amount is not None:
                    if charge.amount is not None and replace(previous_charge, quoted_at=None) != replace(
                        charge, quoted_at=None
                    ):
                        issues.append(f"conflicting durable price for {charge.resource_key}/{charge.component}")
                        conflicting_charges.add(charge.key)
                    continue
                charges[charge.key] = charge
                if charge.amount is not None:
                    priced_resources.add(charge.resource_key)
            elif event == "usage" and row.get("entity") in {BILLING, RUN}:
                usage = Usage(
                    str(data["resource_key"]),
                    str(row["server"]),
                    str(row["wid"]),
                    str(row["run_id"]),
                    _billing_time(data["started_at"]),
                    _billing_time(data["ended_at"]) if data.get("ended_at") else None,
                    data.get("project"),
                    data.get("initiator"),
                    data.get("canonical_identity"),
                    str(data.get("time_basis", "daemon")),
                )
                if usage.ended_at is not None and usage.ended_at < usage.started_at:
                    raise ValueError("usage ends before it starts")
                uses[(usage.resource_key, usage.wid, usage.run_id)] = usage
            elif row.get("entity") == SERVER and row.get("server_id"):
                scope = (
                    str(row.get("provider") or "unknown"),
                    str(row.get("pool") or "unknown"),
                    str(row["server_id"]),
                )
                raw_start = data.get("billing_created_at") or data.get("created_at")
                dimensions = data.get("billing_dimensions", {})
                if not isinstance(dimensions, Mapping) or not all(
                    isinstance(key, str) and isinstance(value, str) for key, value in dimensions.items()
                ):
                    raise ValueError("invalid raw billing dimensions")
                if dimensions.get("created-at-basis") == "observed-create-response":
                    if raw_start:
                        provisional.append((scope, str(row.get("server") or ""), _billing_time(raw_start)))
                    # CreateFleet's local reply clock is not LaunchTime.
                    # Retain the raw receipt, never mint a guessed generation.
                    continue
                if raw_start:
                    generation = _billing_time(raw_start).astimezone(timezone.utc)
                else:
                    generations = {key[3] for key in old if key[:3] == scope} | {
                        r.started_at
                        for r in resources.values()
                        if (r.provider, r.pool, r.server_id) == scope and r.kind != "image"
                    }
                    if len(generations) != 1:
                        raise ValueError("raw billing receipt has no unambiguous exact generation")
                    generation = next(iter(generations))
                    if any(
                        field in data for field in ("server_type", "location", "billing_dimensions", "creator", "kind")
                    ):
                        issues.append(
                            f"raw pricing metadata refused for {scope[2]}: exact provider creation clock absent"
                        )
                    # Sparse operation/phase rows may retain a uniquely known
                    # legacy lifetime, but cannot introduce pricing facts.
                    data = {}
                key = (*scope, generation)
                previous = old.get(key)
                typed = [
                    r
                    for r in resources.values()
                    if (r.provider, r.pool, r.server_id) == scope and r.started_at == generation and r.kind != "image"
                ]
                kind = previous.kind if previous else typed[0].kind if len(typed) == 1 else data.get("kind", "server")
                raw_resource = Resource(
                    *scope,
                    str(row.get("server") or (previous.name if previous else row["server_id"])),
                    generation,
                    _billing_time(row["at"])
                    if row.get("to") in {Phase.GONE.value, Phase.RECLAIMED.value} and row.get("at")
                    else None,
                    data.get("server_type", ""),
                    data.get("location", ""),
                    kind,
                    data.get("billing_dimensions", {}),
                    data.get("creator"),
                )
                old[key] = merge_resource(previous, raw_resource) if previous else raw_resource
            elif event == "transition" and row.get("entity") == RUN and row.get("run_id") and row.get("server_id"):
                key_run = (str(row["server_id"]), str(row["run_id"]))
                if row.get("to") == "live":
                    old_runs.setdefault(key_run, row)
                elif row.get("to") == "ended" and key_run in old_runs:
                    first = old_runs.pop(key_run)
                    # Matched after the full pass below when server facts follow runs.
                    uses[("legacy:" + key_run[0], str(row.get("wid") or ""), key_run[1])] = Usage(
                        "legacy:" + key_run[0],
                        str(row.get("server") or key_run[0]),
                        str(row.get("wid") or ""),
                        key_run[1],
                        _billing_time(first["at"]),
                        _billing_time(row["at"]),
                        None,
                        None,
                        time_basis="observed",
                    )
        except (ValueError, KeyError, TypeError, InvalidOperation, OverflowError) as exc:
            issues.append(
                f"invalid billing evidence for {row.get('server_id') or row.get('run_id') or 'unknown'}: {exc}"
            )
    for (provider, pool, sid, generation), raw_resource in old.items():
        try:
            matching = [
                r
                for r in resources.values()
                if r.provider == provider
                and r.pool == pool
                and r.server_id == sid
                and r.started_at == generation
                and r.kind != "image"
            ]
            if len(matching) == 1:
                existing = matching[0]
                resources[existing.key] = merge_resource(existing, replace(raw_resource, kind=existing.kind))
            elif len(matching) > 1:
                raise ValueError("ambiguous raw billing generation")
            else:
                resources[raw_resource.key] = raw_resource
        except (ValueError, KeyError, TypeError) as exc:
            issues.append(f"unpriced historical server {provider}/{pool}/{sid}: {exc}")
    # An owned builder's first CreateFleet reply has an observed clock,
    # not LaunchTime. Its later positive provider receipt explicitly links
    # that provisional record to the exact generation; no generic ID guess.
    superseded = set()
    for current in resources.values():
        prior_start = current.dimensions.get("supersedes-created-at")
        if current.kind != "builder" or not prior_start:
            continue
        for previous in resources.values():
            if (
                previous.key != current.key
                and previous.kind == "builder"
                and previous.provider == current.provider
                and previous.pool == current.pool
                and previous.server_id == current.server_id
                and previous.started_at.isoformat() == prior_start
                and previous.dimensions.get("created-at-basis") == "observed-create-response"
            ):
                if previous.key in priced_resources and current.key not in priced_resources:
                    # Existing amounts belong to their original interval.
                    # Do not publish a second charge under a corrected key.
                    superseded.add(current.key)
                else:
                    superseded.add(previous.key)
    resources = {key: value for key, value in resources.items() if key not in superseded}
    complete_sets: set[str] = set()
    for envelope_key, envelope in envelopes.items():
        envelope_resource = resources.get(envelope_key)
        try:
            if envelope_resource is None:
                raise ValueError("pricing envelope has no resource identity")
            validate_charges(envelope_resource, envelope)
        except ValueError as exc:
            issues.append(f"incomplete pricing envelope {envelope_key}: {exc}")
            continue
        # A complete envelope supersedes obsolete individually published
        # rows for this resource. A torn envelope is never parseable here.
        charges = {identity: charge for identity, charge in charges.items() if charge.resource_key != envelope_key}
        charges.update({charge.key: charge for charge in envelope})
        complete_sets.add(envelope_key)
        if envelope_key in attempt_failures and envelope_order[envelope_key] > attempt_failures[envelope_key][0]:
            attempt_failures.pop(envelope_key)
    issues.extend(f"pricing attempt failed for {key}: {message}" for key, (_, message) in attempt_failures.items())
    normalized: dict[tuple[str, str, str], Usage] = {}
    for use in uses.values():
        candidates = [
            r
            for r in resources.values()
            if use.resource_key == "legacy:" + r.server_id
            and r.started_at <= use.started_at
            and (r.ended_at is None or use.ended_at is not None and use.ended_at <= r.ended_at)
        ]
        if len(candidates) == 1:
            use = replace(use, resource_key=candidates[0].key)
        key_use = use.resource_key, use.wid, use.run_id
        previous_use = normalized.get(key_use)
        if previous_use is None or previous_use.time_basis != "daemon" or use.time_basis == "daemon":
            normalized[key_use] = use
    for scope, name, observed_create in provisional:
        if not any(
            (r.provider, r.pool, r.server_id) == scope
            and r.name == name
            and r.dimensions.get("created-at-basis") == "provider-launch-time"
            and r.started_at <= observed_create
            and (r.ended_at is None or observed_create <= r.ended_at)
            for r in resources.values()
        ):
            issues.append(f"unpriced provisional create receipt for {scope[2]}: provider launch clock unavailable")
    for sid in carried_servers:
        if not any(r.server_id == sid and r.kind != "image" for r in resources.values()):
            issues.append(f"unpriced carried-only history for server {sid}: original lifetime/rotations unavailable")
    for key_use, message in incomplete_usages.items():
        recovered = normalized.get(key_use)
        if recovered is None or recovered.time_basis != "daemon":
            issues.append(message)
    resolved = []
    paid_by_component: dict[tuple[str, str], list[Charge]] = {}
    for candidate in charges.values():
        if candidate.amount is not None:
            paid_by_component.setdefault((candidate.resource_key, candidate.component), []).append(candidate)
    for paid in paid_by_component.values():
        paid.sort(key=lambda c: c.started_at)
    for charge in charges.values():
        if charge.key in conflicting_charges:
            resolved.append(replace(charge, amount=None, error="conflicting durable charges"))
            continue
        if charge.amount is None:
            paid = paid_by_component.get((charge.resource_key, charge.component), [])
            covered = charge.started_at
            for other in paid:
                if other.started_at <= covered and other.ended_at is not None:
                    covered = max(covered, other.ended_at)
            if charge.ended_at is not None and covered >= charge.ended_at:
                continue
        resolved.append(charge)
    return History(
        tuple(resources.values()),
        tuple(normalized.values()),
        tuple(resolved),
        tuple(dict.fromkeys(issues)),
        frozenset(recorded_resources),
        settlement_cursor,
        frozenset(incomplete_usages),
        frozenset(complete_sets),
    )


def billing_cursor_line(key: str) -> dict[str, Any]:
    return line("billing", CONTROLLER, "settlement-cursor", "cost", {}, reading={"resource_key": key})


def billing_attempt_failure_line(resource: Resource, message: str) -> dict[str, Any]:
    return line(
        "billing",
        CONTROLLER,
        "pricing-attempt-failed",
        "cost",
        {},
        reading={"resource_key": resource.key, "message": message},
    )


def billing_incomplete_usage(
    key: str, server: str, wid: str, run_id: str | None, *, reason: str = "daemon start or run identity unavailable"
) -> dict[str, Any]:
    return line(
        "billing",
        CONTROLLER,
        "billing-incomplete",
        BILLING,
        {"server": server, "wid": wid, "run_id": run_id},
        reading={
            "resource_key": key,
            "message": f"unattributed run {run_id or wid} on {server}: {reason}",
        },
    )


@dataclass(frozen=True)
class FailedDeletion:
    at: str
    why: str


def deletion_failures(lines: Sequence[Mapping[str, Any]]) -> tuple[dict[tuple[str, str, str], FailedDeletion], int]:
    """Last delete result per exact instance, across the bounded full history.

    A later successful/kept result clears an older failure. Malformed diagnostic
    identities are reported without crashing status or attaching them by name.
    """
    latest: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    malformed = 0
    for row in lines:
        if row.get("entity") != SERVER or row.get("verb") != DELETE or row.get("event") != RESULT:
            continue
        provider, pool, server = (row.get(field) for field in ("provider", "pool", "server_id"))
        if not all(isinstance(value, str) and value for value in (provider, pool, server)):
            malformed += 1
            continue
        assert isinstance(provider, str) and isinstance(pool, str) and isinstance(server, str)
        latest[(provider, pool, server)] = row
    found = {}
    for key, row in latest.items():
        reading = row.get("reading")
        why = reading.get("why") if isinstance(reading, Mapping) else None
        if row.get("outcome") == "failed" and isinstance(why, str) and why:
            at = row.get("at")
            found[key] = FailedDeletion(at if isinstance(at, str) else "unknown time", why)
    return found, malformed
