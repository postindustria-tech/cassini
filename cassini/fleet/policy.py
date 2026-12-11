"""The reconcile policy, as pure functions. Standard library only, no I/O.

Which temporary servers the controller stamps busy, keeps, or deletes; when
`cassini fleet kill` refuses; and how many servers `cassini fleet up` asks
for. Standard library only (tests/test_import_boundaries.py), so it reads no
fleet type: fleet/reconcile.py hands it one ServerFacts per machine, taken
from a single snapshot, and acts on what comes back.

Two workload clocks, each a server label in Unix seconds (docs/architecture/fleet.md,
"Sources of truth" and "Deletion"):

- The idle clock, `cassini.busy-at`: the last reading that saw a live run.
  A deletion for idleness needs three things together: a complete reading,
  no live run of any kind on it, and an idle clock older than the idle
  timeout. A missed update can only make the label older, and the clock is
  never enough alone, so a lost update cannot delete a busy server. The
  timeout is the one the run that ended last on the server carried from its
  project's profile, else its pool's (cassini-2i57.62). A server billed for
  every started hour, counted from its creation, is kept past it to the
  last PAID_HOUR_MARGIN_S of its paid hour, since the rest of that hour is
  paid already (idle_goes_at).
- The unreachable clock, `cassini.seen-at`: the last complete reading,
  stamped on every one, a deletion's that does not go ahead included, and
  on a placement's reading by fleet/reconcile.py's stamp_placement()
  (cassini-9rx5.28). An unreadable server never seen is deleted the
  provisioning timeout after its creation, but only while it is younger
  than its unreachable timeout as well: one older than both may have been
  read by a placement whose stamp never landed, so it goes as an
  unreachable server goes, timed from its creation. One seen before is
  deleted the unreachable timeout after its seen-at. Every rule needs an
  incomplete reading, so none can reach a server whose reading shows a
  live run.

An independent deadline in the controller observation store
expires through control_expiry, without workload or preservation holds. Only
a complete applying controller observation renews it; client readings do not.
Its timeout is the pool unreachable timeout, with provider creation as fallback.

Every write of either workload clock keeps the later of the value the server carries
when it is written and the new one (later_stamp(), cassini-9rx5.37), so a
writer acting on an older reading never moves a clock back. A clock more
than ten minutes ahead of the reader's own is unreadable (readable_stamp(),
cassini-9rx5.40): decided on, it restarts as garbage does, and written over,
it gives way, so a fast clock or a hand-written value cannot hold a server.

Every rule the fleet states more than once has its one statement here
(cassini-2i57.4): the `<pool>-<n>` name (server_number), a claim another
run holds (held_by_another), a server's provisioning window
(provisioning_ends and its three readings), a pool's room and whether it can
grow, the step a waiting run takes (grow_step), a stale builder and its
budget, which images a bake prunes, when a write is stuck, the newest-first
order, and the time and duration text every verdict prints (at, span).
fleet/domain.py builds the facts these read from fleet types and delegates
to them.

A deletion copies the server's run directories first, and a failed copy
keeps the server, with one exception (cassini-9rx5.16): a server past its
unreachable timeout, which an ssh copy can rarely reach, is deleted once a
provider snapshot of its disk is ready instead. Only a snapshot taken at or
after the server's last complete reading counts, and a snapshot is deleted
the pool's retention after it was taken. A snapshot the provider fails is
retried once; when the retry fails too and the copy still does not
complete, the server is deleted without its results (cassini-9rx5.20).

Every write the fleet waits on has a deadline from the provider's own
creation time, never a label (cassini-2i57.27). A disk snapshot still being
written 3 hours after it was taken is stuck: a look reports it, and nothing
is deleted on it, its server least of all. An image still being written
past the longest budget any bake can have after its creation is stuck too:
no bake waits on it any more, so the next bake and reconcile delete it.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum


class Action(str, Enum):
    """What the controller does to one machine."""

    KEEP = "keep"
    # Stamp busy-at with the observation's time: the idle clock restarts.
    MARK_BUSY = "mark-busy"
    DELETE = "delete"


class Rule(str, Enum):
    """Which rule decided, for an agent reading the decision."""

    PERMANENT = "permanent"  # declared in configuration; never deleted
    FOREIGN = "foreign"  # no cassini.fleet=ephemeral label; never touched
    NO_POOL = "no-pool"  # no [[pool]] configured, so no idle clock applies
    BUSY = "busy"
    BUSY_AT_UNREADABLE = "busy-at-unreadable"
    IDLE = "idle"
    # An idle server past its idle timeout, kept to the end of the hour its
    # provider bills in full anyway (cassini-2i57.62, idle_goes_at). The idle
    # rule deletes it inside that hour's last PAID_HOUR_MARGIN_S.
    PAID_HOUR = "paid-hour"
    # Unreadable and never seen: timed from creation by the provisioning timeout.
    PROVISIONING = "provisioning"
    # Unreadable, seen before: timed from seen-at by the unreachable timeout.
    UNREACHABLE = "unreachable"
    # Independent resource lifetime: only a complete controller reading renews it.
    CONTROL_TIMEOUT = "controller-timeout"
    SEEN_UNREADABLE = "seen-at-unreadable"
    # A disk snapshot, deleted the pool's retention after it was taken.
    SNAPSHOT_RETENTION = "snapshot-retention"
    # An archive entry, removed the pool's retention after its last copy
    # (cassini-9rx5.44; its own rule since cassini-2i57.13, the review's
    # CON-18: it was reported as a snapshot's).
    ARCHIVE_RETENTION = "archive-retention"
    # An image still being written past the longest budget any bake can
    # have: no bake waits on it, so it is deleted (cassini-2i57.27).
    STUCK = "stuck"
    # An idle server past its own idle timeout, kept warm while its pool is
    # busy (cassini-9rx5.22, keep_warm).
    WARM = "min-idle"
    # An incomplete reading that failed in the controller, before it reached
    # the server: it says nothing about the server, so no rule deletes on
    # it (cassini-2i57.9).
    CONTROLLER_FAILED = "controller-failed"
    # A look in which every machine read incomplete: the controller is the
    # likelier fault, so no rule deletes on an incomplete reading
    # (cassini-2i57.9).
    CONTROLLER_SUSPECT = "controller-suspect"
    # The page's recovery rules, read from the provider's account of the
    # server (cassini-2i57.23). Its provider took it back: the gate at the
    # next look, its results copied first, or its disk snapshotted when the
    # copy cannot reach it.
    RECLAIMED = "reclaim"
    # Its provider reports it failed: the gate at the next look, with no copy
    # only under the page's case 2 (a server no look ever read, no launch
    # record names, whose box holds nothing, young).
    FAILED = "failed"
    # Powered off: the gate the unreachable timeout after it went off, its
    # disk preserved.
    OFF = "powered-off"


@dataclass(frozen=True)
class ServerFacts:
    """What the policy knows about one machine, from one snapshot."""

    name: str
    permanent: bool
    # Carries cassini.fleet=ephemeral. Only such a server is the fleet's.
    fleet_labelled: bool
    # The provider's creation time; None for a permanent machine.
    created_at: datetime | None
    # The raw cassini.busy-at value, or None when the label is absent.
    busy_at_label: str | None
    # The reading vouched for the whole run list.
    complete: bool
    # Unreadable, but still inside its provisioning grace.
    provisioning: bool
    # Live runs of any kind: full runs and slices both.
    live_runs: int
    # The raw cassini.seen-at value, or None when the label is absent: the
    # server has never given a complete reading.
    seen_at_label: str | None = None
    # The claim that holds on the server at the reading's time: which
    # waiting run it was created for (cassini-9rx5.34, domain.claim_on), or
    # None. Only scale-up reads it; no deletion rule does.
    claimed_by: str | None = None
    # Run slots its box reported reserved, for a full run still starting,
    # and held, by a supervisor (cassini-2i57.25). Either keeps the server
    # from idle, as a live run does: a reservation is a run on its way, and
    # a held slot a supervisor that is alive whatever the run list shows.
    reserved: int = 0
    held: int = 0
    # An incomplete reading that failed in the controller (cassini-2i57.9):
    # the probe could not run here, so the reading is no evidence about the
    # server.
    failed_in_controller: bool = False
    # A launch record on the controller names the server: a run was launched
    # on it, so it may hold results (cassini-2i57.9). A record can block a
    # deletion without a copy, never enable one.
    launch_recorded: bool = False
    # Its cassini.phase records a phase that may show a past complete
    # reading, active or any phase after it, or a value this version cannot
    # read (domain.server_facts, cassini-2i57.37). A record, so it can only
    # block the no-copy route, as seen-at and a launch record do.
    phase_shows_a_reading: bool = False
    # What its provider reports, from the observed phase (domain.server_facts,
    # cassini-2i57.23): it took the server back, the server failed, or it is
    # powered off. The recovery rules read these (_decide_down).
    reclaimed: bool = False
    failed: bool = False
    off: bool = False
    # The raw cassini.phase-since of a server whose recorded phase is off:
    # since when it has been off. None: not off, or first observed so now.
    off_since_label: str | None = None
    # The idle timeout, in seconds, that the run which ended last on the
    # machine carried from its project's profile (cassini-2i57.62,
    # domain.last_idle_timeout). None when that run carried none, or the
    # reading shows no ended run: the pool's own timeout applies.
    idle_timeout_s: int | None = None


def occupied(facts: ServerFacts) -> str | None:
    """What keeps a machine from idle in one complete reading, in words, or
    None when nothing does: its live runs, and the run slots its box holds
    for a run (cassini-2i57.25)."""
    parts = [
        f"{count} {what}"
        for count, what in (
            (facts.live_runs, "live run(s)"),
            (facts.reserved, "run slot(s) reserved for a run not started yet"),
            (facts.held, "run slot(s) held by a supervisor"),
        )
        if count
    ]
    return " and ".join(parts) or None


@dataclass(frozen=True)
class Timeouts:
    idle_s: int
    unreachable_s: int
    provision_s: int
    # The pool's provider bills every started hour of a server, counted from
    # its creation, in full (cassini-2i57.62, domain.BILLED_BY_THE_HOUR):
    # the idle rule keeps such a server to the end of its paid hour.
    # False: billed by the second, so an idle one goes at its timeout.
    hourly: bool = False


@dataclass(frozen=True)
class Verdict:
    action: Action
    rule: Rule
    reason: str
    # When a kept server is deleted if nothing changes; None when no clock runs.
    due_at: datetime | None = None
    # Stamp seen-at with the observation's time: the unreachable clock
    # restarts. Set on every complete reading: the idle deletion's too, which
    # stamps it when the deletion does not go ahead (a copy that fails), so
    # the server's own idle guard (cloud-init.yaml), which deletes a server
    # whose busy-at and seen-at are both old, never overtakes a controller
    # that still reads it (cassini-9rx5.28).
    mark_seen: bool = False
    # A deletion that copies the server's run directories to the archive
    # first, and does not go ahead unless the copy completes. Every
    # deletion. The provisioning rule's skips it only by `shortcut`: a server
    # inside its provisioning window that never gave a complete reading most
    # likely never booted, and its copy can only fail; but that is a fact of
    # the machine, which the gate reads, never an absence of records
    # (cassini-2i57.9).
    archive: bool = False
    # When the copy fails, a ready provider snapshot of the disk will do
    # instead (cassini-9rx5.16). The unreachable rule's deletion, and the
    # provisioning rule's: a readable server's copy can be tried again, and
    # must be.
    snapshot: bool = False
    # The deletion may skip the copy, and the snapshot that stands in for
    # it, when the delete gate reads the machine's box and finds its `.slots`
    # holding nothing and its run root empty (cassini-2i57.9): the
    # provisioning rule's, for a server no look ever read completely and no
    # launch record names. The page's no-copy case 2 ("Delete gate"). A box
    # the gate cannot read leaves it to the copy and the snapshot.
    shortcut: bool = False


def stamp_label(now: datetime) -> str:
    """A cassini.busy-at or cassini.seen-at value for `now`: Unix seconds,
    which a provider label value can hold."""
    return str(int(now.timestamp()))


def parse_stamp(raw: str | None) -> datetime | None:
    """The time a cassini.busy-at or cassini.seen-at value names, or None
    when it names none. A clock read for a decision goes through
    readable_stamp(), which also refuses a time that has not come."""
    if raw is None or not re.fullmatch(r"[0-9]{1,10}", raw):
        return None
    return datetime.fromtimestamp(int(raw), timezone.utc)


# How far ahead of the reader's clock a busy-at or seen-at may be and still
# be read (cassini-9rx5.40): two machines' clocks a little apart. One
# further ahead, from a clock that runs fast or a value written by hand,
# names a time that has not come; read as a time, it would be the latest
# clock forever, since every write keeps the later one. The server's own
# idle guard reads its labels by the same rule (cloud-init.yaml).
STAMP_SKEW_S = 10 * 60


def readable_stamp(raw: str | None, now: datetime) -> datetime | None:
    """The time a cassini.busy-at or cassini.seen-at value names, read at
    `now`: None when it names none, or one more than STAMP_SKEW_S ahead of
    `now`. Such a value is unreadable, as garbage is: decide() restarts the
    clock rather than guess, and the next write replaces it."""
    stamp = parse_stamp(raw)
    if stamp is None or stamp > now + timedelta(seconds=STAMP_SKEW_S):
        return None
    return stamp


@dataclass(frozen=True)
class ControlFacts:
    """Provider facts for resource expiry; no SSH/workload reading is required."""

    owned: bool
    permanent: bool
    created_at: datetime | None
    observed_at_stamp: str | None = None


def control_expiry(facts: ControlFacts, timeouts: Timeouts | None, now: datetime) -> Verdict:
    """The controller observation deadline, independent of idle/snapshot policy.

    Only complete applying-controller observations renew this clock. Creation
    anchors a missing/untrusted deadline; a bad clock never grants a new lifetime.
    After expiry preservation cannot veto resource deletion indefinitely.
    """
    if facts.permanent:
        return Verdict(Action.KEEP, Rule.PERMANENT, "a permanent machine; no controller expiry applies")
    if not facts.owned:
        return Verdict(Action.KEEP, Rule.FOREIGN, "not this configured pool's ephemeral resource")
    if timeouts is None or facts.created_at is None:
        return Verdict(Action.KEEP, Rule.NO_POOL, "no configured lifetime or provider creation time")
    observed = readable_stamp(facts.observed_at_stamp, now)
    since = max(observed or facts.created_at, facts.created_at)
    due = since + timedelta(seconds=timeouts.unreachable_s)
    if now < due:
        return Verdict(
            Action.KEEP,
            Rule.CONTROL_TIMEOUT,
            f"controller observation deadline expires at {at(due)} unless a complete controller reading renews it",
            due,
        )
    return Verdict(
        Action.DELETE,
        Rule.CONTROL_TIMEOUT,
        f"no complete controller observation since {at(since)}; its {_hm(timeouts.unreachable_s)} deadline expired; "
        "final results may be unavailable",
        due,
    )


def later_stamp(listed: str | None, new: str, now: datetime) -> str:
    """The cassini.busy-at or cassini.seen-at value a write at `now` leaves
    on a server that carries `listed` now: the later of the two, so no write
    moves a clock back (cassini-9rx5.37). A clock written by a placement or
    another controller since the writer's own reading stays. One absent or
    unreadable at `now`, far ahead of it included (readable_stamp), gives
    way to `new`, as decide() restarts an unreadable clock."""
    was = readable_stamp(listed, now)
    if listed is None or was is None:
        return new
    given = parse_stamp(new)
    return listed if given is None or was > given else new


def busy_since(facts: ServerFacts, now: datetime) -> datetime | None:
    """When the server's idle clock started, read at `now`: its busy-at, or
    its creation when it has never been seen busy. Never earlier than its
    creation, since a label cannot make a server older than it is. None when
    the label is unreadable (readable_stamp): that says nothing about
    idleness, and a deletion on it would be a deletion on a guess."""
    if facts.created_at is None:
        return None
    if facts.busy_at_label is None:
        return facts.created_at
    stamp = readable_stamp(facts.busy_at_label, now)
    return None if stamp is None else max(stamp, facts.created_at)


def _unreadable(raw: str | None) -> str:
    """Why readable_stamp() read nothing in `raw`, for a verdict's reason."""
    if parse_stamp(raw) is None:
        return "is unreadable"
    return f"is unreadable: more than {_hm(STAMP_SKEW_S)} ahead of this reading's clock"


def _hm(seconds: int) -> str:
    """A timeout in hours and minutes: `2h00m`, `15m`."""
    hours, rest = divmod(seconds // 60, 60)
    return f"{hours}h{rest:02d}m" if hours else f"{rest}m"


def at(when: datetime) -> str:
    """A moment as every fleet verdict and listing prints it: `2026-11-23 14:05 UTC`."""
    return when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def span(seconds: int) -> str:
    """A retention as every fleet verdict prints it: `14-day` for whole
    days, else hours and minutes."""
    days, rest = divmod(seconds, 24 * 3600)
    return f"{days}-day" if not rest else _hm(seconds)


# --- A server's provisioning window ---------------------------------------
#
# One window, stated once (provisioning_ends): a temporary server's creation
# plus its pool's provision timeout. It is read three ways, each on purpose,
# and each has its own name so no caller restates the arithmetic
# (cassini-9rx5.46, cassini-2i57.4):
#
# - within_provisioning: by age alone. A waiting run's own server is on its
#   way while its reading is incomplete and it is within the window,
#   whatever state that reading gives it; and the provisioning rule of
#   decide() deletes a never-seen server once it is not.
# - provisioning: never seen (no seen-at) and within the window. The
#   PROVISIONING state domain.assess derives: one complete reading ends it,
#   so a server that went quiet after booting reads unreachable.
# - claim_window_open: within the window plus CLAIM_GRACE_S. How long a
#   claim holds (domain.claim_on): the claimer's next look once the server
#   is ready, and its sync onto it.

# How long a claim outlasts its server's provisioning window: the claimer's
# next look once the server is ready, and its sync onto it until the run
# reads live there (cassini-9rx5.34).
CLAIM_GRACE_S = 10 * 60


def provisioning_ends(created_at: datetime, provision_s: int) -> datetime:
    """When a server created at `created_at` leaves its provisioning window."""
    return created_at + timedelta(seconds=provision_s)


def within_provisioning(created_at: datetime, provision_s: int, now: datetime) -> bool:
    """Whether a server is still inside its provisioning window at `now`, by
    its age alone."""
    return now < provisioning_ends(created_at, provision_s)


def provisioning(created_at: datetime, provision_s: int, now: datetime, *, seen: bool) -> bool:
    """Whether an unreadable server still counts as provisioning at `now`:
    never seen (no complete reading has stamped it) and inside its window."""
    return not seen and within_provisioning(created_at, provision_s, now)


def claim_window_open(created_at: datetime, provision_s: int, now: datetime) -> bool:
    """Whether a claim on a server created at `created_at` can still hold at
    `now`: inside its provisioning window and CLAIM_GRACE_S after it."""
    return now < provisioning_ends(created_at, provision_s) + timedelta(seconds=CLAIM_GRACE_S)


# --- When an idle server goes ---------------------------------------------
#
# Its idle timeout after its idle clock started (busy_since), and, for a
# server whose provider bills every started hour in full, not before the
# last PAID_HOUR_MARGIN_S of the hour that is paid then (cassini-2i57.62,
# the owner's decision of 2026-11-25). EC2 bills a Linux instance by the
# second with a 60-second minimum, so every idle minute there costs; the
# rest of a Hetzner server's started hour is paid whether it runs or not,
# and a run may as well use it. idle_goes_at says when, and decide() names
# the rule that holds it (Rule.IDLE before the timeout, Rule.PAID_HOUR past
# it).

# A provider that bills by the hour bills this many seconds at a time,
# counted from the server's creation.
PAID_HOUR_S = 60 * 60

# The controller's tick: scripts/fleet-cron.sh runs `cassini fleet reconcile
# --apply` every 2 minutes, and skips a tick while the previous one still
# runs (its flock -n). tests/test_fleet_idle_paid_hour.py holds the two
# together.
RECONCILE_TICK_S = 2 * 60

# How long before its paid hour ends an idle server billed by the hour is
# deleted: four ticks. The deletion must land before the hour turns, or a
# whole new hour is billed. The first tick inside the margin starts within
# one tick of its opening. Its look reads every machine (`top --once`, 14 s
# measured under load, 120 s at the probe's bound), and the gate fences,
# copies what no client pulled (one full run's results compress to 14.2 MB,
# well inside two minutes, docs/architecture/fleet-state.md), reads again
# and deletes, which takes seconds: a second tick. The other two are spare,
# for a tick cron's lock skipped while a long look still ran, or a look
# that read the server incomplete and so judged nothing idle. A larger
# margin saves nothing, since the hour is paid either way; it only costs
# the minutes in which a run would have found the server warm.
PAID_HOUR_MARGIN_S = 4 * RECONCILE_TICK_S

# The longest idle timeout a run carries from its project's profile: an hour,
# the reaper's CORPSE_TTL (cassini/reaper.py), after which the supervisor that
# carries it is gone (cassini-2i57.66 owns carrying it further). This module
# reads no cassini module, so tests/test_a_projects_idle_timeout_rides_its_run.py
# holds the two equal. domain.parse_top_once reads a reading's value past it
# as none, so no reading can time a server past what a datetime holds.
CARRIED_IDLE_TIMEOUT_MAX_S = 60 * 60


def paid_hour_ends(created_at: datetime, when: datetime) -> datetime:
    """When the paid hour that `when` falls in ends, for a server created
    at `created_at` and billed for every started hour counted from then. An
    hour starts the moment the one before it ends, so at that moment the
    next hour is paid."""
    started = max(int((when - created_at).total_seconds() // PAID_HOUR_S), 0) + 1
    return created_at + timedelta(seconds=started * PAID_HOUR_S)


def idle_goes_at(created_at: datetime, due: datetime, hourly: bool) -> datetime:
    """When an idle server whose idle timeout passes at `due` is deleted,
    unless a run starts first: at `due` for a server billed by the second;
    for one billed by the hour (`hourly`), PAID_HOUR_MARGIN_S before the
    paid hour `due` falls in ends, or at `due` when that is later. So the
    deletion always falls inside the last margin of a paid hour, never
    after it turns."""
    if not hourly:
        return due
    return max(due, paid_hour_ends(created_at, due) - timedelta(seconds=PAID_HOUR_MARGIN_S))


def held_by_another(claimed_by: str | None, claim: str | None) -> bool:
    """Whether a claim other than `claim` holds on a server: one created for
    another waiting run, which this one neither places on nor counts as
    capacity on its way (cassini-9rx5.34). A claim is its worktree's id, so a
    rerun of that worktree holds the server its earlier wait created."""
    return claimed_by is not None and claimed_by != claim


def decide(facts: ServerFacts, timeouts: Timeouts | None, now: datetime) -> Verdict:
    """What the controller does to one machine at `now`.

    A complete reading decides by the idle clock, and stamps seen-at unless
    the server is deleted. An incomplete one never counts as idle and decides
    by the unreachable clock: never seen, the server is deleted the
    provisioning timeout after its creation while younger than its
    unreachable timeout, and the unreachable timeout after its creation
    once older; seen before, the unreachable timeout after its seen-at,
    never earlier than its creation.

    Before either, the provider's own account (cassini-2i57.23, the page's
    "Server" table): a reclaimed or failed server goes to the gate at this
    look, and a powered-off one the unreachable timeout after it went off
    (_decide_down). A reading that shows a run still marks it busy first.
    """
    if facts.permanent:
        return Verdict(Action.KEEP, Rule.PERMANENT, "a permanent machine; the fleet never deletes one")
    if not facts.fleet_labelled:
        return Verdict(Action.KEEP, Rule.FOREIGN, "no cassini.fleet=ephemeral label; not the fleet's to touch")
    busy = occupied(facts)
    if facts.complete and busy:
        return Verdict(Action.MARK_BUSY, Rule.BUSY, f"{busy}; the idle clock restarts now", mark_seen=True)
    if timeouts is None or facts.created_at is None:
        return Verdict(Action.KEEP, Rule.NO_POOL, "no [[pool]] configured, so no idle clock applies")
    down = _decide_down(facts, facts.created_at, timeouts, now)
    if down is not None:
        return down
    if facts.complete:
        return _decide_readable(facts, facts.created_at, timeouts, now)
    verdict = _decide_unreadable(facts, facts.created_at, timeouts, now)
    if facts.failed_in_controller and verdict.action is Action.DELETE:
        # Invariant 13 of docs/architecture/fleet-state.md (cassini-2i57.9):
        # a failure here, in the controller, reads every machine
        # incomplete, and must not delete one.
        return Verdict(
            Action.KEEP,
            Rule.CONTROLLER_FAILED,
            "its reading failed in the controller, before it reached the server, so it says nothing about "
            f"the server; kept, though the {verdict.rule.value} rule would delete it: {verdict.reason}",
            verdict.due_at,
        )
    return verdict


# The rules that delete a server on an incomplete reading.
_INCOMPLETE_RULES = frozenset({Rule.PROVISIONING, Rule.UNREACHABLE})


def _decide_down(facts: ServerFacts, created: datetime, timeouts: Timeouts, now: datetime) -> Verdict | None:
    """The recovery rule for a server its provider reports reclaimed,
    failed, or powered off (cassini-2i57.23), or None for any other.

    Each deletes through the gate, its results copied first, and its disk
    snapshotted when the copy cannot reach it: a reclaim that keeps its
    disk and an off server take that path, since no copy reaches either.
    Only a failed server may skip the copy, and only under the page's case
    2: never read completely, no record of a reading (no seen-at, and no
    recorded phase that shows one, cassini-2i57.37), no launch record naming
    it, younger than both its provision and unreachable timeouts, and, as
    the gate reads it, its box holding nothing (`shortcut`). An off server waits the unreachable
    timeout after it went off, by its recorded phase-since; one first
    observed off now is timed from now, and a phase-since this version
    cannot read restarts at its last complete reading, as the unreachable
    rule times it, so a bad label never holds a server."""
    if facts.reclaimed:
        return Verdict(
            Action.DELETE,
            Rule.RECLAIMED,
            "its provider took it back (a reclaim); deleted at this look, its results copied first, or its disk "
            "snapshotted when no copy reaches it",
            now,
            archive=True,
            snapshot=True,
        )
    if facts.failed:
        young = now < created + timedelta(seconds=max(timeouts.provision_s, timeouts.unreachable_s))
        read_on_record = facts.seen_at_label is not None or facts.phase_shows_a_reading
        shortcut = not read_on_record and not facts.launch_recorded and young
        how = (
            "with no copy if its box reads empty, since no look ever read it"
            if shortcut
            else "its results copied first, or its disk snapshotted"
        )
        return Verdict(
            Action.DELETE,
            Rule.FAILED,
            f"its provider reports it failed; deleted at this look, {how}",
            now,
            archive=True,
            snapshot=True,
            shortcut=shortcut,
        )
    if not facts.off:
        return None
    if facts.off_since_label is None:
        since = now
    else:
        stamp = readable_stamp(facts.off_since_label, now)
        if stamp is None:
            stamp = readable_stamp(facts.seen_at_label, now) or created
        since = max(stamp, created)
    due = since + timedelta(seconds=timeouts.unreachable_s)
    if now >= due:
        return Verdict(
            Action.DELETE,
            Rule.OFF,
            f"powered off since {at(since)}, past the {_hm(timeouts.unreachable_s)} unreachable timeout; its "
            "results copied first, or its disk snapshotted",
            due,
            archive=True,
            snapshot=True,
        )
    return Verdict(
        Action.KEEP, Rule.OFF, f"powered off since {at(since)}; deleted at {at(due)} unless it runs again", due
    )


def controller_suspect(machines: Sequence[ServerFacts]) -> bool:
    """Whether one look's readings make the controller itself suspect: every
    machine in it read incomplete (cassini-2i57.9). One machine that cannot
    be read is that machine's fault; all of them is likelier the
    controller's own, its network or its probe, whatever each reading
    blames."""
    return bool(machines) and not any(m.complete for m in machines)


def held_for_a_suspect_controller(verdict: Verdict) -> Verdict:
    """`verdict` in a look whose controller is suspect (controller_suspect):
    a deletion on an incomplete reading is kept; every other verdict
    stands."""
    if verdict.action is not Action.DELETE or verdict.rule not in _INCOMPLETE_RULES:
        return verdict
    return Verdict(
        Action.KEEP,
        Rule.CONTROLLER_SUSPECT,
        "every machine in this look read incomplete, so the controller itself is suspect; kept, though the "
        f"{verdict.rule.value} rule would delete it: {verdict.reason}",
        verdict.due_at,
    )


def _decide_readable(facts: ServerFacts, created: datetime, timeouts: Timeouts, now: datetime) -> Verdict:
    """A complete reading with nothing occupying it (occupied()): the idle
    rule, by the timeout its last run carried or else its pool's, and for a
    server billed by the hour, to the end of its paid hour (idle_goes_at)."""
    since = busy_since(facts, now)
    if since is None:
        return Verdict(
            Action.MARK_BUSY,
            Rule.BUSY_AT_UNREADABLE,
            f"busy-at label {facts.busy_at_label!r} {_unreadable(facts.busy_at_label)}; "
            "the idle clock restarts now rather than guess",
            mark_seen=True,
        )
    idle_s = facts.idle_timeout_s or timeouts.idle_s
    whose = "its last run's" if facts.idle_timeout_s else "the pool's"
    timeout = f"{whose} {_hm(idle_s)} idle timeout"
    due = since + timedelta(seconds=idle_s)
    if now < due:
        goes = idle_goes_at(created, due, timeouts.hourly)
        paid = f", the end of its paid hour after {timeout} passes at {at(due)}" if goes > due else ""
        return Verdict(
            Action.KEEP,
            Rule.IDLE,
            f"no live run; deleted at {at(goes)}{paid} unless a run starts",
            goes,
            mark_seen=True,
        )
    past = f"no live run since {at(since)}, past {timeout}"
    if timeouts.hourly:
        # Timed from `now`, not from `due`: a look that comes after the hour
        # turned finds the next hour already paid.
        ends = paid_hour_ends(created, now)
        goes = ends - timedelta(seconds=PAID_HOUR_MARGIN_S)
        if now < goes:
            return Verdict(
                Action.KEEP,
                Rule.PAID_HOUR,
                f"{past}; kept to the end of its paid hour at {at(ends)}: deleted at {at(goes)} unless a run starts",
                goes,
                mark_seen=True,
            )
        past += f", inside the last {_hm(PAID_HOUR_MARGIN_S)} of its paid hour, which ends at {at(ends)}"
        due = max(due, goes)
    return Verdict(Action.DELETE, Rule.IDLE, past, due, mark_seen=True, archive=True)


def _decide_unreadable(facts: ServerFacts, created: datetime, timeouts: Timeouts, now: datetime) -> Verdict:
    """An incomplete reading: never idle, timed by the unreachable clock."""
    if facts.seen_at_label is None:
        due = provisioning_ends(created, timeouts.provision_s)
        lost = created + timedelta(seconds=max(timeouts.provision_s, timeouts.unreachable_s))
        if now >= lost:
            # Past the provisioning window: placement may have put a run on
            # it whose seen-at never landed, and the provisioning rule
            # deletes without a copy (cassini-9rx5.28).
            return _lost(
                f"never stamped seen-at, but created {at(created)}, past its {_hm(timeouts.unreachable_s)} "
                "unreachable timeout, so it may hold runs",
                lost,
            )
        if now >= due:
            # The page's no-copy case 2 (cassini-2i57.9): with no copy
            # only when the gate reads its box and finds it holding nothing;
            # a launch record naming it blocks that, and so does a box the
            # gate cannot read. Otherwise its copy, or a snapshot, comes first.
            shortcut = not facts.launch_recorded
            how = (
                "deleted with no copy if its box reads empty"
                if shortcut
                else "a launch record names it, so it is copied first"
            )
            return Verdict(
                Action.DELETE,
                Rule.PROVISIONING,
                f"no complete reading since its creation at {at(created)}, "
                f"past the {_hm(timeouts.provision_s)} provisioning timeout; {how}",
                due,
                archive=True,
                snapshot=True,
                shortcut=shortcut,
            )
        return Verdict(
            Action.KEEP,
            Rule.PROVISIONING,
            f"not readable yet, inside its provisioning grace; deleted at {at(due)} if it stays unreadable",
            due,
        )
    stamp = readable_stamp(facts.seen_at_label, now)
    if stamp is None:
        return Verdict(
            Action.KEEP,
            Rule.SEEN_UNREADABLE,
            f"seen-at label {facts.seen_at_label!r} {_unreadable(facts.seen_at_label)}; "
            "the unreachable clock restarts now rather than guess",
            mark_seen=True,
        )
    seen = max(stamp, created)
    due = seen + timedelta(seconds=timeouts.unreachable_s)
    if now >= due:
        return _lost(
            f"no complete reading since {at(seen)}, past the {_hm(timeouts.unreachable_s)} unreachable timeout", due
        )
    return Verdict(
        Action.KEEP,
        Rule.UNREACHABLE,
        f"no complete reading since {at(seen)}, so never counted idle; deleted at {at(due)} if it stays unreadable",
        due,
    )


def _lost(reason: str, due: datetime) -> Verdict:
    """The unreachable rule's deletion: the server's runs copied first, or
    covered by a disk snapshot when the copy fails."""
    return Verdict(Action.DELETE, Rule.UNREACHABLE, reason, due, archive=True, snapshot=True)


@dataclass(frozen=True)
class SnapshotFacts:
    """What the policy knows about one disk snapshot, from one listing."""

    id: str
    # Carries the fleet's snapshot labels for the pool being judged. Only
    # such a snapshot is the fleet's to delete.
    fleet_labelled: bool
    # The provider's id of the server it is a disk of; None when unlabelled.
    server_id: str | None
    created_at: datetime
    # A server can boot from it.
    ready: bool = False
    # The provider gave up writing it (cassini-9rx5.20).
    failed: bool = False
    # The provider says it is still writing it (ports.CloudImage.writing,
    # cassini-2i57.27). None of the three: a state no rule ages out.
    writing: bool = False


class SnapshotStep(str, Enum):
    """What a snapshot-eligible deletion does next, by the server's snapshots."""

    # None taken since the last complete reading: copy, and on a failed
    # copy take one.
    TAKE = "take"
    # One is ready: delete the server without a copy.
    USE = "use"
    # One is still being written: keep the server. A large first EBS
    # snapshot can take over an hour. Past SNAPSHOT_WRITE_S the snapshot is
    # stuck, which a look reports; the server is still kept, since a
    # deletion while the snapshot is written loses the results it stands in
    # for (cassini-2i57.27).
    WAIT = "wait"
    # Every one failed, but only one: copy, and on a failed copy take one
    # fresh snapshot, the only retry.
    RETRY = "retry"
    # The retry failed too: copy, and on a failed copy delete the server
    # anyway, recording that its results were not preserved. Waiting longer
    # would bill a dead server until retention removed the snapshots.
    GIVE_UP = "give-up"


@dataclass(frozen=True)
class SnapshotCover:
    step: SnapshotStep
    # The snapshot the step rests on: the ready one, the one being written,
    # or the newest failed one. None for TAKE.
    snapshot: SnapshotFacts | None = None
    # The server's failed snapshots since its last complete reading, oldest
    # first.
    failed: tuple[SnapshotFacts, ...] = ()


# The first snapshot and its one retry.
_SNAPSHOT_ATTEMPTS = 2


def newest_key(created_at: datetime, ident: str) -> tuple[datetime, int, str]:
    """The key that orders the fleet's images, snapshots, and builders from
    oldest to newest: by creation, then by id, a shorter id first so a
    provider's numeric ids (Hetzner's) order as numbers. An id that is not a
    number orders by its text, never as 0 (cassini-2i57.4, cassini-muhx)."""
    return (created_at, len(ident), ident)


def newest_first(images: Sequence[SnapshotFacts]) -> list[SnapshotFacts]:
    return sorted(images, key=lambda i: newest_key(i.created_at, i.id), reverse=True)


def newest_ready(images: Sequence[SnapshotFacts]) -> SnapshotFacts | None:
    """The image a pool's next server boots: the newest ready one of those
    labelled the pool's."""
    ready = newest_first([i for i in images if i.fleet_labelled and i.ready])
    return ready[0] if ready else None


def prunable(images: Sequence[SnapshotFacts], keep: int, new: str | None, now: datetime) -> tuple[SnapshotFacts, ...]:
    """The images a bake deletes at `now` (cassini-9rx5.6, cassini-9rx5.41):
    the pool's ready ones past the newest `keep`, counting the image the
    bake just made (`new`) as the newest, then every one the provider gave
    up writing, since a failed image is never ready and nothing else would
    ever delete it, then every one stuck in writing (stuck_image). One still
    being written inside its deadline may be another bake's, and is neither
    counted nor deleted; one without the pool's labels is never the bake's."""
    own = [i for i in images if i.fleet_labelled and i.id != new]
    ready = [i for i in own if i.ready]
    return (
        *newest_first(ready)[keep - 1 :],
        *newest_first([i for i in own if i.failed]),
        *newest_first([i for i in own if stuck_image(i, now)]),
    )


# --- A builder a killed bake left (cassini-9rx5.23, cassini-9rx5.39) --------

# How long a bake's builder may take to power itself off, and then its
# snapshot to be written, unless --timeout-minutes says otherwise
# (fleet/bake.py's DEFAULT_TIMEOUT_S). A bake past it has failed.
BAKE_TIMEOUT_S = 75 * 60
# The most --timeout-minutes takes (cassini-2i57.27): four times the
# default. The longest budget below rests on it.
MAX_BAKE_TIMEOUT_S = 300 * 60
# What a bake spends outside its two waits, at most: the sweep, the create,
# the snapshot request, a poll past each wait.
DEADLINE_SLACK_S = 10 * 60


def builder_budget(timeout_s: float = BAKE_TIMEOUT_S) -> timedelta:
    """How long a bake with `timeout_s` can own its builder: its two waits
    and the calls around them. The deadline the bake labels its builder with
    is its creation plus this."""
    return timedelta(seconds=2 * timeout_s + DEADLINE_SLACK_S)


# The longest any bake can own its builder or wait on its image: the budget
# of a bake at MAX_BAKE_TIMEOUT_S, 610 minutes (cassini-2i57.27). A builder
# whose deadline cannot be read, and an image still being written, which
# records no timeout at all, are no live bake's past it, and may be before.
LONGEST_BAKE = builder_budget(MAX_BAKE_TIMEOUT_S)


def stale_builder(*, of_pool: bool, deadline_label: str | None, created_at: datetime, now: datetime) -> bool:
    """Whether no live bake can still own a builder at `now`, so the next
    bake and reconcile's sweep delete it. Only a builder labelled the pool's
    own (`of_pool`): a bake of another pool may still be running. Past the
    deadline its bake labelled it with, and in any case once older than
    LONGEST_BAKE: no bake owns its builder longer, so neither a missing or
    unreadable label nor one however far ahead holds it past that, whatever
    the judging bake's own budget (cassini-2i57.27). A deadline is meant to
    lie ahead, so the ten-minute rule of readable_stamp() does not apply to
    it; LONGEST_BAKE is its cap."""
    if not of_pool:
        return False
    if now - created_at > LONGEST_BAKE:
        return True
    deadline = parse_stamp(deadline_label)
    return deadline is not None and now > deadline


# --- A write the fleet waits on (cassini-2i57.27) ----------------------------

# How long a disk snapshot may be written before it is stuck. A large first
# EBS snapshot can take over an hour (cassini-9rx5.20). Its exit is a report
# only: the server waiting for it is kept.
SNAPSHOT_WRITE_S = 3 * 60 * 60


def writing(facts: SnapshotFacts) -> bool:
    """Being written, in the provider's own word for it (EC2's `pending`,
    Hetzner's `creating`), as its adapter reads it. Never inferred from
    neither ready nor failed: a disabled or `transient` AMI, an
    `unavailable` Hetzner snapshot, and a state no adapter knows are
    neither, and no deadline deletes them (cassini-2i57.27)."""
    return facts.writing


def image_stuck_at(facts: SnapshotFacts) -> datetime | None:
    """When an image still being written is stuck: LONGEST_BAKE after its
    creation. Its bake waits on it for at most its --timeout-minutes after
    asking for it, then deletes it unless it is ready; the image records no
    timeout, so only the longest budget is one no live bake outlasts. None
    for an image not being written."""
    return facts.created_at + LONGEST_BAKE if writing(facts) else None


def snapshot_stuck_at(facts: SnapshotFacts) -> datetime | None:
    """When a disk snapshot still being written is stuck: SNAPSHOT_WRITE_S
    after it was taken. None for one not being written."""
    return facts.created_at + timedelta(seconds=SNAPSHOT_WRITE_S) if writing(facts) else None


def stuck(stuck_at: datetime | None, now: datetime) -> bool:
    """Whether a write with that deadline is past it at `now`."""
    return stuck_at is not None and now > stuck_at


def stuck_image(facts: SnapshotFacts, now: datetime) -> bool:
    """One of the pool's images, still being written past image_stuck_at."""
    return facts.fleet_labelled and stuck(image_stuck_at(facts), now)


def image_verdict(facts: SnapshotFacts, now: datetime) -> Verdict:
    """Whether reconcile deletes one of a pool's images at `now`: only one
    stuck in writing. A ready image is the bake's to prune (--keep), a
    failed one the next bake's, and one in none of the three states is
    kept, however old."""
    if not facts.fleet_labelled:
        return Verdict(Action.KEEP, Rule.FOREIGN, "not labelled as this pool's image; not the fleet's to touch")
    due = image_stuck_at(facts)
    if due is None:
        if facts.failed:
            why = "failed; the next bake deletes it"
        elif facts.ready:
            why = "ready; a bake prunes it past --keep"
        else:
            why = "kept: the provider calls it neither ready, being written, nor failed, and no deadline deletes it"
        return Verdict(Action.KEEP, Rule.STUCK, why)
    if stuck(due, now):
        longest = _hm(int(LONGEST_BAKE.total_seconds()))
        return Verdict(
            Action.DELETE,
            Rule.STUCK,
            f"stuck: still being written since {at(facts.created_at)}, past the {longest} any bake can wait on it",
            due,
        )
    return Verdict(
        Action.KEEP, Rule.STUCK, f"being written since {at(facts.created_at)}; stuck, and deleted, at {at(due)}", due
    )


def snapshot_cover(
    snapshots: Sequence[SnapshotFacts], server_id: str, seen_at_label: str | None, now: datetime
) -> SnapshotCover:
    """What the fleet's snapshots of the server, taken at or after its
    seen-at as read at `now`, say a snapshot-eligible deletion does next.

    Only those count: an older snapshot lacks whatever ran since, so it
    neither covers the server nor uses its retry, and with the seen-at
    unreadable none counts. The provider's listing is the only record, so
    how many attempts failed is read from it: one failed snapshot leaves the
    retry, a second means it was used. A failed snapshot stays listed until
    retention removes it, which is what keeps that count.
    """
    seen = readable_stamp(seen_at_label, now)
    mine = sorted(
        (
            s
            for s in snapshots
            if seen is not None and s.fleet_labelled and s.server_id == server_id and s.created_at >= seen
        ),
        key=lambda s: newest_key(s.created_at, s.id),
    )
    failed = tuple(s for s in mine if s.failed)
    ready = [s for s in mine if s.ready]
    if ready:
        return SnapshotCover(SnapshotStep.USE, ready[-1], failed)
    writing = [s for s in mine if not s.failed]
    if writing:
        return SnapshotCover(SnapshotStep.WAIT, writing[-1], failed)
    if not failed:
        return SnapshotCover(SnapshotStep.TAKE)
    step = SnapshotStep.RETRY if len(failed) < _SNAPSHOT_ATTEMPTS else SnapshotStep.GIVE_UP
    return SnapshotCover(step, failed[-1], failed)


def snapshot_verdict(facts: SnapshotFacts, retention_s: int, now: datetime) -> Verdict:
    """Whether reconcile deletes one snapshot at `now`: once the pool's
    retention has passed since it was taken, ready or not."""
    if not facts.fleet_labelled:
        return Verdict(Action.KEEP, Rule.FOREIGN, "not labelled as this pool's snapshot; not the fleet's to touch")
    due = facts.created_at + timedelta(seconds=retention_s)
    if now >= due:
        return Verdict(
            Action.DELETE,
            Rule.SNAPSHOT_RETENTION,
            f"taken {at(facts.created_at)}, past the {span(retention_s)} retention",
            due,
        )
    return Verdict(Action.KEEP, Rule.SNAPSHOT_RETENTION, f"taken {at(facts.created_at)}; deleted at {at(due)}", due)


def keep_warm(
    judged: Sequence[tuple[ServerFacts, Verdict]], min_idle: int, idle_s: int, now: datetime, hourly: bool = False
) -> dict[str, Verdict]:
    """Which of one pool's idle deletions are kept instead, by server name
    (cassini-9rx5.22, the pool's `min_idle_servers`).

    `judged` is every server of the pool with decide()'s verdict on it. The
    pool is busy while one of its servers is occupied (a live run, or a run
    slot reserved or held, cassini-2i57.25), or its idle clock started less
    than `idle_s` ago. While it is, up to `min_idle` idle servers (a
    complete reading, nothing occupying it) stay: those decide() keeps
    anyway count first, then the ones the idle rule would delete, the most
    recently busy first, ties by name. A kept one is deleted once the whole
    pool has been idle for `idle_s`, and on a pool billed by the hour
    (`hourly`) inside the last minutes of its paid hour then (idle_goes_at,
    cassini-2i57.62). No other deletion is reconsidered: an unreadable
    server is never a warm one.
    """
    if min_idle <= 0:
        return {}
    clocks = [now if facts.complete and occupied(facts) else busy_since(facts, now) for facts, _ in judged]
    last = max((clock for clock in clocks if clock is not None), default=None)
    if last is None or now >= last + timedelta(seconds=idle_s):
        return {}
    cold_at = last + timedelta(seconds=idle_s)
    idle = [(facts, verdict) for facts, verdict in judged if facts.complete and not occupied(facts)]
    warm = sum(1 for _, verdict in idle if verdict.action is not Action.DELETE)
    due = [facts for facts, verdict in idle if verdict.action is Action.DELETE and verdict.rule is Rule.IDLE]
    # busy_since is never None here: the idle rule deleted on it.
    due.sort(key=lambda facts: (-(busy_since(facts, now) or now).timestamp(), facts.name))
    kept: dict[str, Verdict] = {}
    for facts in due[: max(min_idle - warm, 0)]:
        goes = cold_at if facts.created_at is None else idle_goes_at(facts.created_at, cold_at, hourly)
        kept[facts.name] = Verdict(
            Action.KEEP,
            Rule.WARM,
            f"idle past its {_hm(idle_s)} timeout, kept warm by min_idle_servers = {min_idle}: the pool was busy "
            f"at {at(last)}; deleted at {at(goes)} unless a run starts",
            goes,
            mark_seen=True,
        )
    return kept


class Refuse(str, Enum):
    """Why `cassini fleet kill` refused a server, as the code an agent
    switches on (outcome.Outcome.reason, cassini-2i57.13)."""

    PERMANENT = "permanent"
    FOREIGN = "foreign"
    NO_COMPLETE_READING = "no-complete-reading"
    OCCUPIED = "occupied"
    # Its busy-at may be a placed run's that is not live yet.
    PLACED = "placed"


@dataclass(frozen=True)
class KillRefusal:
    """Why `cassini fleet kill` refuses a server: the code, and the
    sentence that says it."""

    code: Refuse
    why: str


def kill_refusal(facts: ServerFacts, force: bool, now: datetime, placement_window_s: int) -> KillRefusal | None:
    """Why `cassini fleet kill` refuses this machine at `now`, or None when
    it may delete it. A permanent machine and a server the fleet does not
    own are refused even with --force; a busy or unreadable one only without
    it.

    So is one a run may have just been placed on (cassini-2i57.9, the
    review's TQ-01): a placement stamps busy-at, and its run is not live
    until it has synced and its supervisor started, which takes at most
    `placement_window_s` (the reservation's TTL). A busy-at younger than
    that at `now`, the reading's own fresh clock, refuses without --force,
    and so does one that cannot be read (readable_stamp: more than ten
    minutes ahead of `now`), which may be such a stamp. A server's creation
    stamps busy-at too, so a server that young is refused alike."""
    if facts.permanent:
        return KillRefusal(Refuse.PERMANENT, f"{facts.name} is a permanent machine; the fleet never deletes one")
    if not facts.fleet_labelled:
        return KillRefusal(
            Refuse.FOREIGN, f"{facts.name} has no cassini.fleet=ephemeral label; the fleet does not own it"
        )
    if force:
        return None
    if not facts.complete:
        what = "is still provisioning" if facts.provisioning else "gave no complete reading"
        return KillRefusal(
            Refuse.NO_COMPLETE_READING,
            f"{facts.name} {what}, so it cannot be shown idle; pass --force to delete it anyway",
        )
    busy = occupied(facts)
    if busy:
        return KillRefusal(Refuse.OCCUPIED, f"{facts.name} has {busy}; pass --force to delete it anyway")
    placed = _placed(facts, now, placement_window_s)
    return KillRefusal(Refuse.PLACED, placed) if placed is not None else None


def _placed(facts: ServerFacts, now: datetime, window_s: int) -> str | None:
    """Why a busy-at read at `now` may be a placed run that is not live yet,
    or None when it cannot be one."""
    raw = facts.busy_at_label
    if raw is None:
        return None
    window = f"the {_hm(window_s)} a placed run may take to go live"
    stamp = readable_stamp(raw, now)
    if stamp is None:
        return (
            f"{facts.name}'s cassini.busy-at {raw!r} {_unreadable(raw)}, so it may be a placed run's stamp "
            f"inside {window}; pass --force to delete it anyway"
        )
    age = now - stamp
    if age < timedelta(seconds=window_s):
        ago = max(int(age.total_seconds()), 0)
        return (
            f"{facts.name}'s cassini.busy-at was stamped {at(stamp)}, {ago // 60}m{ago % 60:02d}s ago: a placed run "
            f"may be syncing to it, inside {window}; pass --force to delete it anyway"
        )
    return None


@dataclass(frozen=True)
class PoolFacts:
    """One pool as scale-up sees it, from one snapshot."""

    name: str
    max_servers: int
    # Every listed server of the pool, readable or not. None when the pool
    # could not be listed: how many it holds, and so whether one more fits
    # under max_servers, is unknown.
    servers: Sequence[ServerFacts] | None
    # Why it could not be listed.
    error: str | None = None


@dataclass(frozen=True)
class ScaleUp:
    # How many servers to create, at most the room every listed pool has.
    count: int
    reason: str
    # Per pool, in the order they are tried: the names it would give its
    # next servers, as many as `count` or its room allows, whichever is
    # fewer. A pool that refuses one create is passed over for the rest,
    # so each pool's list is how far the request can fall through to it.
    candidates: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # How many servers the request wanted beyond those already provisioning:
    # `count`, unless the pools' room ran out first.
    need: int = 0

    @property
    def names(self) -> tuple[str, ...]:
        """The servers a request no pool refuses creates: the first `count`
        candidates, in pool order."""
        return tuple(name for _, names in self.candidates for name in names)[: self.count]


# --- Server names (cassini-9rx5.21) ----------------------------------------
#
# Every temporary server is `<pool>-<n>`: the one grammar the fleet writes a
# name in and reads one back by, so a reclaimed launch host is recognised by
# the pool it belongs to.


def server_name(pool: str, number: int) -> str:
    """The name of server number `number` of `pool`."""
    return f"{pool}-{number}"


def server_number(pool: str, name: str) -> int | None:
    """The number of `pool`'s server called `name`, or None when `name` is
    not one of that pool's (`<pool>-<n>`, n all digits)."""
    head, sep, tail = name.rpartition("-")
    if not sep or head != pool or not re.fullmatch(r"[0-9]+", tail):
        return None
    return int(tail)


def next_names(pool: str, existing: Sequence[str], count: int) -> tuple[str, ...]:
    """`count` new server names, `<pool>-<n>` past every number the pool uses.

    Past the highest rather than the lowest free number, so a name just
    deleted is not handed straight to a new server: the provider may still
    hold it, and an ssh alias would point at a new host key.
    """
    used = [n for name in existing if (n := server_number(pool, name)) is not None]
    start = max(used, default=0) + 1
    return tuple(server_name(pool, n) for n in range(start, start + count))


def room(pool: PoolFacts) -> int | None:
    """How many more servers `pool` may hold under its max_servers, every
    listed server counted; None when it could not be listed."""
    if pool.servers is None:
        return None
    return max(pool.max_servers - len(pool.servers), 0)


def scale_up(
    *, pools: Sequence[PoolFacts], free_slots: int, requested: int | None, claim: str | None = None
) -> ScaleUp:
    """Which servers to create, and in which pools (cassini-9rx5.18).

    `pools` are in the order they are tried. Each listed server counts
    toward its own pool's `max_servers`. With `requested` None, ask for one
    server only when no machine has a free run slot (`free_slots`, counted
    by the caller on the machines it may take). A server still provisioning,
    in any pool, is capacity already asked for, so it counts toward the
    request, unless another waiting run's claim holds it (cassini-9rx5.34):
    it was created for that run, so this request is not met by it. `claim`
    is the asker's own, whose servers count. An unlisted pool is never
    created in: its room is unknown.
    """
    if requested is None:
        if free_slots > 0:
            return ScaleUp(0, f"{free_slots} free run slot(s) already; no server needed")
        wanted, why = 1, "asked for 1, since no machine has a free run slot"
    else:
        wanted, why = requested, f"asked for {requested}"
    coming = [s for pool in pools for s in pool.servers or () if s.provisioning]
    theirs = sorted(s.name for s in coming if held_by_another(s.claimed_by, claim))
    provisioning = sorted(s.name for s in coming if s.name not in theirs)
    need = max(wanted - len(provisioning), 0)
    parts = [why]
    if provisioning:
        parts.append(f"{', '.join(provisioning)} already provisioning")
    if theirs:
        parts.append(f"{', '.join(theirs)} provisioning for another waiting run")
    candidates = []
    for pool in pools:
        left = room(pool)
        if pool.servers is None or left is None:
            parts.append(f"pool {pool.name} not listed, so not created in: {pool.error}")
            continue
        if left < max(need, 1):
            parts.append(f"pool {pool.name} holds {len(pool.servers)} of max_servers {pool.max_servers}")
        candidates.append((pool.name, next_names(pool.name, [s.name for s in pool.servers], min(need, left))))
    count = min(need, sum(len(names) for _, names in candidates))
    parts.append(f"creating {count}")
    return ScaleUp(count, "; ".join(parts), tuple(candidates), need)


def growable(plan: ScaleUp) -> tuple[str, ...]:
    """The pools `plan` would create a server in, in order: every listed
    pool with room for the request, and none when the plan creates nothing.
    `cassini run --fleet-wait 0` says a pool can still grow exactly when
    the growth of a run that waits creates (cassini-2i57.4): its plan asks
    for one server under the run's claim (service.growable), and a server
    provisioning that no other run claimed is capacity already asked for."""
    if plan.count <= 0:
        return ()
    return tuple(pool for pool, names in plan.candidates if names)


# --- The step a waiting run takes when nothing fits (cassini-9rx5.22) ------


@dataclass(frozen=True)
class CreatedFacts:
    """One server a waiting run created, as one look read it. No assessed
    state: an incomplete reading of a server carrying seen-at reads
    unreachable to domain.assess, and the wait must not buy a second server
    on it (cassini-9rx5.46)."""

    name: str
    created_at: datetime | None
    # Its pool's provision timeout; 0 when its pool is not configured.
    provision_s: int
    # Where the look's listing has it, in the listing's order; None when the
    # listing does not have it yet (a provider's listing can lag a create).
    listed_at: int | None
    # The look read it completely.
    complete: bool
    # Its provider reports it going or gone: reclaimed, deleting, powered
    # off, failed, or gone (phases.going, cassini-2i57.23).
    down: bool
    mem_total_gb: float = 0.0
    mem_available_gb: float | None = None
    live_runs: int = 0


def on_its_way(server: CreatedFacts, now: datetime) -> bool:
    """Whether a server the wait created is still coming at `now`: within
    its provisioning window by age alone, and not listed yet or listed
    without a complete reading. A complete reading is the server as it is,
    for placement to take or too_small() to judge, and a server its provider
    reports going or gone (reclaimed, deleting, off, failed) is not coming
    back, so neither is on its way."""
    if server.listed_at is not None and (server.complete or server.down):
        return False
    return server.created_at is not None and within_provisioning(server.created_at, server.provision_s, now)


def too_small(server: CreatedFacts, mem_gb: float | None) -> str | None:
    """Why a server the wait created cannot take one run of `mem_gb`, in a
    few words, or None. Judged by its size, not by what other runs leave
    free (cassini-9rx5.36): listed and read completely, its total memory is
    below `mem_gb`, or no live run is on it and its available memory still
    is. A big enough server another run took first is not too small: what
    is short is room on it. An unread server is never judged."""
    if mem_gb is None or server.listed_at is None or not server.complete:
        return None
    total, available = server.mem_total_gb, server.mem_available_gb
    if 0 < total < mem_gb:
        return f"{server.name} {total:.0f} GB in all, needs {mem_gb:.0f}"
    if not server.live_runs and available is not None and available < mem_gb:
        return f"{server.name} {available:.0f} GB available with no run on it, needs {mem_gb:.0f}"
    return None


def undersized(created: Sequence[CreatedFacts], mem_gb: float | None) -> tuple[str, ...]:
    """too_small() of every listed server in `created`, in the listing's order."""
    listed = sorted((c for c in created if c.listed_at is not None), key=lambda c: c.listed_at or 0)
    return tuple(why for c in listed if (why := too_small(c, mem_gb)) is not None)


class GrowStep(str, Enum):
    """What a waiting run's look does when no machine fits."""

    # A server this wait created is on its way: create nothing, wait for it.
    WAIT = "wait"
    # Every listed pool is passed over, each having made a server too small
    # for the run: create nothing more, wait for a run slot.
    STOP = "stop"
    # Ask scale-up for one server.
    GROW = "grow"


@dataclass(frozen=True)
class Grow:
    step: GrowStep
    # The servers on their way, in the order the wait created them (WAIT).
    coming: tuple[str, ...] = ()
    # The servers that arrived too small, as too_small() says each.
    undersized: tuple[str, ...] = ()


def grow_step(
    created: Sequence[CreatedFacts],
    pools: Sequence[str],
    passed_over: Sequence[str],
    mem_gb: float | None,
    now: datetime,
) -> Grow:
    """The step a waiting run's look takes when no machine fits at `now`
    (the owner's policy, bd memory cassini-fleet-optimizes-for-fastest-
    execution: never queue a run while a pool can grow). `created` is every
    server this wait created, in the order it created them; `pools` the
    listed pools in order; `passed_over` those a server of this wait arrived
    too small in. While one of its servers is on its way it waits for it;
    once every pool is passed over it stops creating; otherwise it grows."""
    coming = tuple(c.name for c in created if on_its_way(c, now))
    if coming:
        return Grow(GrowStep.WAIT, coming=coming)
    small = undersized(created, mem_gb)
    left = [pool for pool in pools if pool not in passed_over]
    if small and not left:
        return Grow(GrowStep.STOP, undersized=small)
    return Grow(GrowStep.GROW, undersized=small)
