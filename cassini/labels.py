"""The label schema. Docker's own metadata channel, used as the source of truth.

The enabling fact, confirmed on the box: compose-created containers already
carry rich labels. Cassini's sidecar has `Labels: {}` — cassini is the only party not
using a channel Docker already provides, which is why every runtime question
had to be answered from a file instead.

## The rule this module enforces

**A resource carries only facts that are true for its whole lifetime.**

Docker labels are IMMUTABLE — there is no `docker container update --label`.
And `ensure_sidecar()` reuses a running `<wid>-pg` across many runs. So a
`run-id` or `branch` stamped on a sidecar at first create would freeze while
reality moved on: `sa-run.meta`'s exact failure, relocated into the mechanism
built to replace it, and harder to doubt because a label looks authoritative.

So `build()` REFUSES run-scoped fields for worktree-scoped roles rather than
dropping them silently. A silently ignored `run_id=` would leave the caller
believing something was recorded.

`worktree` is NOT run-scoped, despite travelling with `branch` everywhere else:
`worktree` and `wid` are both pure functions of the same immutable root path,
so it is exactly as stable as `wid`. It has to be here, because `wid` is a sha1
and one-way — without it every idle row in a monitor prints `sa-0c74d963`
instead of `salesagent-1210`.

## Constraints verified against a live daemon, not assumed

- Label filters are exact-match and AND-ed. No prefix matching, no `label!=`,
  no comparisons. A TTL therefore cannot be expressed as a filter — the reaper
  must fetch Docker's own timestamps and compare them itself.
- docker-py's `filters={"label": {...}}` DICT form silently returns `[]`. Not
  an error — just nothing, which reads as "no resources" rather than "wrong
  shape". Hence `owned_filter()` returns the list form and a test pins it.
- `(str, Enum)` f-string drift: on 3.11+ `f"{Role.SLICE}"` renders
  `Role.SLICE`; on 3.10 it renders `slice`. `requires-python` is `>=3.10`, so
  an f-string-built value would differ BY PYTHON VERSION between the Mac and
  the box and the filter would match nothing. Every value here is taken via
  `.value` explicitly.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

NS = "cassini"

OWNER = f"{NS}.owner"
RUN_ID = f"{NS}.run-id"
WORKTREE = f"{NS}.worktree"
BRANCH = f"{NS}.branch"
WID = f"{NS}.wid"
ROLE = f"{NS}.role"
KIND = f"{NS}.kind"
# Stamped by build() and read by nothing (cassini-rmo4.2): every expiry is
# derived from Docker's own clock. cassini-02cw deletes it;
# tests/test_guards_no_label_decides_expiry.py keeps it unread until then.
EXPIRES = f"{NS}.expires-at"
# Who launched the run. On a shared box this is the first question asked about a
# row nobody recognises, and nothing recorded it.
BY = f"{NS}.by"
PROJECT = f"{NS}.project"
INITIATOR = f"{NS}.initiator"
CANONICAL_IDENTITY = f"{NS}.billing-identity"
# WHERE it ran. Slices and full runs live under different roots, and a reader
# that reconstructs the path instead of asking the run gets a stale answer from
# the other root (cassini-03k.37).
WORKDIR = f"{NS}.workdir"
# Stamped on a BUILT IMAGE (via `docker build --label`), not a container --
# lifecycle.py's own content-hash freshness check reads it back to tell "this
# image was built from the source on disk right now" from "this image is
# stale". Moved here from lifecycle.py (cassini-mbsr): a second cassini.*
# namespace key living outside this module is the same disease as a re-spelled
# label VALUE, just on a key nothing else in this module happened to declare.
SRC_FINGERPRINT = f"{NS}.src-fingerprint"
# WHICH SERVICES MATTER. A container healthcheck answers "is this process
# responsive right now"; the operator's question is "what is this run doing".
# Twice in one day a run that was PASSING was shown as `⚠ UNHEALTHY …` because
# a busy container failed an aggressive probe (cassini-qay.6), and an alarm
# that fires on healthy work trains the reader to ignore alarms.
#
# The repo is the only party that knows which of its services a run genuinely
# depends on, so it says so in its profile and the fact travels HERE — on the
# supervisor, whose life equals the run's. It cannot travel on the containers
# it describes: `docker compose` creates those inside the run and they carry
# ten of compose's labels and none of ours.
REQUIRED = f"{NS}.required-services"

# WHICH SERVICES MEAN THE STACK IS COMING UP. A SECOND roster, deliberately, and
# not a second reader of the one above — the two questions want opposite
# breadth. `required-services` is narrow on purpose, because over-declaring it
# turns a busy sidecar into a false alarm (cassini-qay.6). This one wants to be
# wide, because under-declaring it makes a run DISAPPEAR: a stack whose service
# names nothing recognises projects "nothing is happening" while it comes up,
# which is the failure model._PROVISIONING_PREFIXES was written to prevent for
# one repo and could not prevent for any other (cassini-os0).
#
# salesagent's own answers differ, which is the concrete proof they are not one
# list: its profile deliberately keeps `creative-pg` and `postgres` OUT of
# required-services and they belong HERE, because a database coming up is what
# "coming up" looks like even when its healthcheck is nobody's alarm.
PROVISIONING = f"{NS}.provisioning-services"

# HOW LONG ITS MACHINE MAY STAY IDLE AFTER IT, in whole minutes, from the
# project's profile (`idle_timeout_minutes`, cassini-2i57.62). The fleet's
# controller has no profile: it reads this off the run's supervisor in its
# own look of the machine (`cassini top --once`), and the run that ended
# last there sets the machine's idle timeout. On the supervisor because its
# life equals the run's and its corpse outlives it, until the reaper removes
# it (reaper.CORPSE_TTL after it finished), so it holds at most that long:
# IDLE_TIMEOUT_MAX_MINUTES. Absent: the run said nothing, and the pool's own
# timeout applies.
IDLE_TIMEOUT = f"{NS}.idle-timeout-minutes"

# SPACE, not comma, for every multi-valued label. `lifecycle._reap_candidates`
# reads `docker ps --format {{.Labels}}` and splits the whole blob on commas —
# so a comma inside a label VALUE silently corrupts the label AFTER it. state.py
# already documents the same hazard and takes its labels as JSON; the reap
# listing does not.
SERVICES_SEP = " "

OWNER_VALUE = "cassini"

# `git rev-parse --abbrev-ref HEAD` returns this literal when detached. It is
# not a branch, and storing it as one makes every detached run look like the
# same branch.
DETACHED = "HEAD"
UNKNOWN_BRANCH = "(detached)"


class Role(str, Enum):
    """What a resource IS. Determines which facts may be stamped on it."""

    SUPERVISOR = "supervisor"  # P5 — the first resource whose life EQUALS a run
    SIDECAR = "sidecar"
    SLICE = "slice"
    NET = "net"


class Kind(str, Enum):
    """Which kind of invocation created this.

    Requested by the owner (cassini-03k.2.3): sa-top cannot today tell a full
    run from an ad-hoc test slice except by inference, and works around it with
    an `ad_hoc` heuristic reading `sa-run.meta` — the two-sources-of-truth
    pattern this epic exists to end. The concrete bug: a worktree carrying a
    stale `sa-run.meta` from an old crashed run gets its CURRENT `cassini test`
    activity misclassified as a real run.
    """

    RUN = "run"  # a full offload via salesagent-remote-run
    TEST = "test"  # an ad-hoc slice via `cassini test`


# Roles whose resources outlive any single run, so run-scoped facts would go stale.
WORKTREE_SCOPED = frozenset({Role.SIDECAR, Role.NET})

# The complement, defined AS a complement rather than its own enumeration
# (cassini-oyls): lifecycle.containers_for used to decide "does this belong to
# the run" by asking for role=supervisor specifically, one hand-written filter
# per entry point. A plain `docker run` slice (role=slice, no supervisor label,
# no compose project) matched neither of that lookup's two entry points and
# was invisible to `cassini kill` by construction — kill_supervisor removed the
# supervisor, found no stack, and reported success while the slice's work
# container kept running. Spelling this as `frozenset(Role) - WORKTREE_SCOPED`
# means a role added to `Role` later lands on one side of this line or the
# other automatically; the bug was a missing enum member, not a missing
# filter, so the fix has to be "there is no enumeration to forget", not a
# third `--filter` line next to the two that already existed.
RUN_SCOPED = frozenset(Role) - WORKTREE_SCOPED

# One hour, because no healthy run exceeds it — an owner-confirmed fact about
# this box, not a guess. `build()` still takes a `ttl` and stamps it, but since
# cassini-rmo4.2 that stamp decides nothing (cassini-02cw deletes it): the
# reaper derives every expiry from TTL_BY_ROLE below and Docker's own clock. No
# CLI flag and no slice path lengthens it: a slice that needs longer than the
# hour is reaped mid-suite, and its supervisor reports that as a reap at the
# TTL (cassini-fcfa). The owner's ruling is that the hour stays and such a
# slice should be split.
#
# A work container's clock is its OWN State.StartedAt, and that is what makes a
# pure age check safe here. The box's previous reaper measured age from before
# the work began and swept in the slot-wait and the image build, so a
# contended run that queued for 40 minutes looked an hour old before running a
# single test — and it reaped live runs mid-suite (salesagent-ljoc). Slot-wait
# and build both happen BEFORE the work container starts, so measuring from
# its start excludes them for free.
DEFAULT_TTL = timedelta(hours=1)

# The longest idle timeout a run carries (IDLE_TIMEOUT, cassini-2i57.62): the
# reaper removes a finished supervisor reaper.CORPSE_TTL after it ended, which
# is DEFAULT_TTL, and the value goes with it; cassini-2i57.66 owns carrying it
# further. reaper.py imports this module, so it cannot be read from there;
# tests/test_a_projects_idle_timeout_rides_its_run.py holds the two equal.
IDLE_TIMEOUT_MAX_MINUTES = DEFAULT_TTL // timedelta(minutes=1)

# The supervisor's own expiry is deliberately looser than the work it launches:
# it covers queue wait + image build + the run, where the work containers carry
# the honest hour. A backstop against a wedged supervisor, not a measure of how
# long work takes. Lives here with the other expiry policy rather than in
# supervisor.py, which lifecycle.py would otherwise have to import.
SUPERVISOR_TTL_HOURS = 6

# ONE mapping, so `build()`'s caller-supplied ttl and `derive_expiry()`'s
# role-keyed lookup cannot silently disagree about how long a role gets
# (cassini-rmo4.1). Every `Role` must resolve to a real policy here — a
# member this mapping does not cover would make derive_expiry() unable to
# price a resource the rest of the package already knows how to build.
TTL_BY_ROLE: dict[Role, timedelta] = {
    Role.SUPERVISOR: timedelta(hours=SUPERVISOR_TTL_HOURS),
    Role.SIDECAR: DEFAULT_TTL,
    Role.SLICE: DEFAULT_TTL,
    Role.NET: DEFAULT_TTL,
}


@dataclass(frozen=True)
class Parsed:
    """What a resource's labels say. Every field optional: pre-migration
    resources carry none of them, and a reader that raises on those cannot ship."""

    owner: str | None = None
    role: Role | None = None
    kind: Kind | None = None
    wid: str | None = None
    worktree: str | None = None
    branch: str | None = None
    run_id: str | None = None
    by: str | None = None
    project: str | None = None
    initiator: str | None = None
    canonical_identity: str | None = None
    workdir: str | None = None
    # Empty means "this run never said", which is NOT the same as "nothing
    # matters" — readers must keep treating an undeclared run the way they did
    # before the label existed. Every resource created before cassini-qay.6
    # carries none of these, and so does every repo whose profile declares none.
    required_services: tuple[str, ...] = ()
    # Same rule, same reason (cassini-os0): empty means "this run never said",
    # and a reader must then fall back to what it did before the label existed —
    # model._PROVISIONING_PREFIXES — rather than conclude that no service here
    # means the stack is coming up.
    provisioning_services: tuple[str, ...] = ()
    # The idle timeout its project's profile set, in minutes (IDLE_TIMEOUT,
    # cassini-2i57.62). None when the run said nothing, or said something
    # that is not a positive whole number, which no build() writes.
    idle_timeout_minutes: int | None = None
    # No `expires_at` (cassini-rmo4.2): the stamped `cassini.expires-at` is a
    # deadline frozen at creation, and a field holding it would be an
    # invitation to decide on it. Every expiry is derived instead
    # (`reaper.expiry()`).


def derive_expiry(*, role: Role | None, started_at: datetime | None) -> datetime | None:
    """Expiry computed from a fact Docker already keeps, not one written down.

    The role's TTL added to the moment it counts from: a container's
    `State.StartedAt` (cassini-rmo4.1), or a network's `.Created`, the one
    clock a resource that cannot start has (cassini-rmo4.2). So a deadline
    is re-derived correctly the moment `State.StartedAt` itself changes (a
    restarted sidecar, say), which a stamped `expires-at` cannot be, because
    labels are immutable.

    The living rule of `reaper.expiry()`, the one derivation every reap
    decision and the supervisor's reaped-at-TTL verdict read. `None`
    propagates rather than raises for EITHER missing input: `started_at is
    None` is a moment Docker did not report, and `role is None` is a resource
    this version cannot even identify. Both are "nothing to derive", not
    "expired" or "immortal".
    """
    if role is None or started_at is None:
        return None
    ttl = TTL_BY_ROLE.get(role)
    if ttl is None:
        return None
    return started_at + ttl


def normalise_branch(branch: str | None) -> str | None:
    """Detached HEAD is not a branch. Today's bash records `branch=HEAD`."""
    if not branch:
        return None
    return UNKNOWN_BRANCH if branch == DETACHED else branch


def _join_services(services: tuple[str, ...], *, field: str) -> str:
    """One label value out of a roster of service names.

    REFUSED rather than joined when a name carries the separator, for the reason
    the whole module exists: it would come back out as two services, one of which
    nothing is called — a fact that reads authoritative and is wrong. Compose
    service names cannot contain a space, so this can only fire on a profile
    typo, which is exactly when saying so helps.

    Shared by both rosters rather than written twice: the encoding is the same
    question, and two copies is how the second one drifts (cassini-os0).
    """
    bad = [s for s in services if SERVICES_SEP in s or not s]
    if bad:
        raise ValueError(
            f"{field} entries are joined by {SERVICES_SEP!r} and must not contain it "
            f"or be empty; got {bad!r}. A name that splits would name a service nothing is called."
        )
    return SERVICES_SEP.join(services)


def build(
    *,
    role: Role,
    wid: str,
    worktree: str,
    branch: str | None = None,
    run_id: str | None = None,
    kind: Kind | None = None,
    by: str | None = None,
    project: str | None = None,
    initiator: str | None = None,
    canonical_identity: str | None = None,
    workdir: str | None = None,
    required_services: tuple[str, ...] = (),
    provisioning_services: tuple[str, ...] = (),
    idle_timeout_minutes: int | None = None,
    ttl: timedelta = DEFAULT_TTL,
    now: datetime | None = None,
) -> dict[str, str]:
    """The labels for one resource. Raises if asked to record a fact that
    cannot stay true for that resource's lifetime."""
    minutes = idle_timeout_minutes
    if minutes is not None and (
        isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= IDLE_TIMEOUT_MAX_MINUTES
    ):
        raise ValueError(
            f"idle_timeout_minutes must be a positive whole number of minutes up to {IDLE_TIMEOUT_MAX_MINUTES}; "
            f"got {minutes!r}"
        )
    if role in WORKTREE_SCOPED:
        if project is not None or initiator is not None or canonical_identity is not None:
            raise ValueError("run billing metadata cannot be stamped on a worktree-scoped resource")
        if idle_timeout_minutes is not None:
            raise ValueError(
                f"role={role.value} outlives any single run, so the idle timeout one run's profile set would go stale."
            )
        if run_id is not None:
            raise ValueError(
                f"role={role.value} outlives any single run, so a run-id would freeze and go stale "
                f"(labels are immutable). Run-scoped facts belong on run-scoped resources."
            )
        if branch is not None:
            raise ValueError(
                f"role={role.value} outlives the branch that created it, so a branch label would go stale."
            )
        if by is not None:
            raise ValueError(
                f"role={role.value} outlives the identity that created it, so a `by` label would go stale."
            )
        if workdir is not None:
            raise ValueError(
                f"role={role.value} outlives the run whose directory that is, so a `workdir` label would go stale."
            )
    elif run_id is None:
        raise ValueError(f"role={role.value} is run-scoped and requires a run_id")

    stamp = (now or datetime.now(timezone.utc)) + ttl
    out = {
        OWNER: OWNER_VALUE,
        ROLE: role.value,
        WID: wid,
        WORKTREE: worktree,
        EXPIRES: stamp.isoformat(),
    }
    if run_id is not None:
        out[RUN_ID] = run_id
    if by is not None:
        out[BY] = by
    if project is not None:
        out[PROJECT] = project
    if initiator is not None:
        out[INITIATOR] = initiator
    if canonical_identity is not None:
        out[CANONICAL_IDENTITY] = canonical_identity
    if workdir is not None:
        out[WORKDIR] = workdir
    if required_services:
        out[REQUIRED] = _join_services(required_services, field="required_services")
    if provisioning_services:
        out[PROVISIONING] = _join_services(provisioning_services, field="provisioning_services")
    if idle_timeout_minutes is not None:
        out[IDLE_TIMEOUT] = str(idle_timeout_minutes)
    normalised = normalise_branch(branch)
    if normalised is not None:
        out[BRANCH] = normalised
    if kind is not None:
        out[KIND] = kind.value
    return out


def parse(raw: dict[str, str] | None) -> Parsed:
    """Read a resource's labels. Never raises on unfamiliar or absent ones."""
    raw = raw or {}

    def enum_or_none(cls, key):
        try:
            return cls(raw[key])
        except (KeyError, ValueError):
            return None

    # The stamped expires-at is not read back (cassini-rmo4.2): no decision
    # may rest on it, so this hands it to nobody. build() alone writes it,
    # until cassini-02cw deletes it.
    return Parsed(
        owner=raw.get(OWNER),
        role=enum_or_none(Role, ROLE),
        kind=enum_or_none(Kind, KIND),
        wid=raw.get(WID),
        worktree=raw.get(WORKTREE),
        branch=raw.get(BRANCH),
        run_id=raw.get(RUN_ID),
        by=raw.get(BY),
        project=raw.get(PROJECT),
        initiator=raw.get(INITIATOR),
        canonical_identity=raw.get(CANONICAL_IDENTITY),
        workdir=raw.get(WORKDIR),
        required_services=tuple(raw.get(REQUIRED, "").split(SERVICES_SEP)) if raw.get(REQUIRED) else (),
        provisioning_services=tuple(raw.get(PROVISIONING, "").split(SERVICES_SEP)) if raw.get(PROVISIONING) else (),
        idle_timeout_minutes=_minutes(raw.get(IDLE_TIMEOUT)),
    )


def _minutes(raw: str | None) -> int | None:
    """A whole number of minutes from 1 to IDLE_TIMEOUT_MAX_MINUTES from a
    label value, or None for an absent one or one that is not that: it says
    nothing, as an absent label does, and the reader falls back to what it
    did without one. A value longer than the cap's own digits is never handed
    to int(), so a label of thousands of digits breaks no reader."""
    if raw is None or not raw.isascii() or not raw.isdigit() or len(raw) > len(str(IDLE_TIMEOUT_MAX_MINUTES)):
        return None
    minutes = int(raw)
    return minutes if 1 <= minutes <= IDLE_TIMEOUT_MAX_MINUTES else None


def owned_filter(
    *,
    wid: str | None = None,
    role: Role | None = None,
    kind: Kind | None = None,
    run_id: str | None = None,
) -> dict[str, list[str]]:
    """A docker-py filter for resources cassini owns.

    LIST form deliberately — the dict form silently returns nothing. Filters
    are AND-ed and exact-match only, so expiry cannot be expressed here; the
    reaper fetches Docker's own timestamps and compares them itself.

    `run_id` exists because its ABSENCE is why this constructor was bypassed at
    the most important call site in the package: find_supervisor hand-built
    these same terms plus a run-id term for want of the parameter, and every
    ownership query that grew from it inherited a private spelling (cassini-fudf).
    """
    terms = [f"{OWNER}={OWNER_VALUE}"]
    if wid:
        terms.append(f"{WID}={wid}")
    if role:
        terms.append(f"{ROLE}={role.value}")
    if kind:
        terms.append(f"{KIND}={kind.value}")
    if run_id:
        terms.append(f"{RUN_ID}={run_id}")
    return {"label": terms}
