"""Removes what cassini abandoned, and nothing else.

## What this replaces, and why the scoping is the whole point

The previous cleanup was `docker network prune -f`. That command has no concept
of ownership: it removes any network whose containers are merely stopped, which
on a shared box means a sibling tenant's stack — argilla, agent-stark, vikunja
all live on the same daemon. A band-aid for one leak was given blast radius
over every project on the machine.

For every `Candidate` this module walks — everything `plan()` and
`previous_runs()` decide on — the rule is absolute and enforced first, before
any other consideration: **nothing without `cassini.owner=cassini` is ever a
candidate.** Pre-migration containers that cassini genuinely created but
cannot prove it owns are therefore left alone too. Acting on a name heuristic
(`sa-<hash>-*`) would work, and would be precisely the guessing the label
schema exists to replace.

Two adjacent decisions judge things that were never `Candidate`s and so
never carry that label at all, and each resolves the same gap differently.
`docker compose` containers and per-worktree build images carry none of
cassini's labels, but `stale_images()` and `orphaned_stacks()` still act on
them — condemned and removed — because a bounded, cassini-controlled signal
stands in for the label: a worktree-id prefix on the image name, a run
directory on the compose container. Everything else that can only be judged
by a bare NAME pattern (`foreign_but_recognizable()`) is report-only —
surfaced to a human, never removed by this module — because a name match
alone cannot rule out a sibling tenant's own resource on the same shared
box.

## One expiry rule, over Docker's own clock (cassini-rmo4.2)

A resource expires at a Docker timestamp plus a policy constant, read when the
reaper asks (`expiry()`), and is condemned once `expired()` says the reap's one
`now` has reached it:

- a stopped container at its `State.FinishedAt` plus `CORPSE_TTL`;
- a living container at its `State.StartedAt` plus its role's TTL
  (`labels.TTL_BY_ROLE`);
- a network, which neither starts nor finishes, at its `.Created` plus its
  role's TTL.

No label value enters it. The `cassini.expires-at` label is still stamped
(cassini-02cw deletes it) and decides nothing: a stamp frozen at creation is how
a restarted sidecar's expiry outran the facts it was computed from. The listing
hands each resource over with only the timestamps Docker gave it, so a network
has no exit time for the corpse rule to read (cassini-18ht), by construction.

## Why age alone is enough for a run, and not for a sidecar

A run-scoped container's clock is its own `State.StartedAt`, and that is what
makes a pure age check safe: the slot-wait and the image build happen before
the work container starts, so an expired slice really has been *working* for
longer than any healthy run takes. The box's previous reaper measured age from
before the slot, swept in that dead time, and reaped live runs mid-suite.

A worktree-scoped resource (a sidecar and its network) is reused indefinitely.
Expiry there means "idle long enough to discard", not "overdue" — so it is
necessary but not sufficient, and the reaper must also confirm nothing is using
it. That second question is answered by Docker, never by a label.

## Failure direction

Every ambiguity resolves toward leaving things alone. A timestamp Docker did not
give, a role this version does not recognise — all mean "skip". A reaper that
leaks is an inconvenience; a reaper that deletes what it cannot read is the
thing nobody can trust to run unattended.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from cassini import labels

# Parsed is imported by NAME because `Candidate.labels` (the field) shadows the
# `labels` module inside the class body, so `labels.Parsed` there resolves to a
# Mapping. Third instance of this collision in the package: `docker()` vs
# `import docker` forced a rename in runtime.py, and main.py's `sync` command vs
# `import sync` forced an alias. A field named after its module is a small trap
# that only surfaces under a type checker.
from cassini.labels import Parsed

if TYPE_CHECKING:
    from cassini.daemon import ContainerRef, NetworkName


@dataclass(frozen=True, slots=True)
class Candidate:
    """One resource the reaper may consider.

    Deliberately not a docker-py object: the reaper's decision depends on a
    few facts, and taking them as data makes the policy testable without a
    daemon and keeps `plan()` free of any ability to remove anything.

    The three timestamps are Docker's own, each None when Docker gave none,
    which is absent DATA and never a zero OBSERVATION (cassini-18ht). The
    container listing (`state.reap_candidates`) sets the first two and the
    network listing only the third, so which formula `expiry()` applies
    follows from what was observed, not from a role check a refactor could
    drop.
    """

    name: str
    labels: Mapping[str, str]
    running: bool = False
    attachments: int = 0  # containers still joined to this network / using this sidecar
    # `State.StartedAt` (cassini-rmo4.1): when a container last started.
    started_at: datetime | None = None
    # `State.FinishedAt`, for a container that is not running: when it
    # stopped. Never set for a running one, whose FinishedAt (if any) is a
    # previous run's.
    finished_at: datetime | None = None
    # A network's `.Created`: the one clock a resource that cannot start or
    # exit has (cassini-rmo4.2).
    created_at: datetime | None = None
    # The daemon's reference to this resource, from the listing that produced
    # the candidate (cassini-ry7g.1). Never read here: a decision is about
    # labels and times, and only lifecycle hands this to the Mutator, which
    # removes only what the daemon listed. Not compared, so two candidates
    # that decide alike are equal however they were listed.
    ref: ContainerRef | NetworkName | None = field(default=None, compare=False, repr=False)

    @property
    def parsed(self) -> Parsed:
        return labels.parse(dict(self.labels))

    @property
    def is_ours(self) -> bool:
        return self.parsed.owner == labels.OWNER_VALUE


# A worktree id is a per-repo prefix plus eight hex characters (main.worktree_id).
# Matched here rather than passed in because the alternative is a caller handing
# this function a pattern, and a policy that takes its own scope as an argument
# can be pointed at anything.
_WID_IMAGE = re.compile(r"^([a-z]+-[0-9a-f]{8})-")


def stale_images(images: Iterable[tuple[str, int]], *, active_wids: set[str] | None) -> list[str]:
    """Which per-worktree images may be removed. Decides only; removes nothing.

    An image is a CACHE, which is what separates this from a network: removing
    one costs the next slice in that worktree a full rebuild, and that rebuild is
    most of what the fast path exists to avoid. So the rule is DORMANCE rather
    than age — a worktree still being synced keeps its cache however old it is,
    and one nobody has touched for weeks is not paying for it.

    `active_wids=None` means the probe that lists them FAILED, and the answer is
    then NOTHING. Purging on a non-observation is the disease this epic is named
    after, and here it would empty every cache on the box in one sweep.

    An unrecognised name is never touched. This box is not exclusively cassini's,
    and a name that matches no worktree id is somebody else's.
    """
    if active_wids is None:
        return []
    doomed = []
    for name, _size in images:
        m = _WID_IMAGE.match(name)
        if m and m.group(1) not in active_wids:
            doomed.append(name)
    return doomed


@dataclass(frozen=True, slots=True)
class ComposeContainer:
    """One container the RUN made, rather than one cassini made.

    These carry compose's labels and none of ours — `docker compose` creates
    them inside the run — so the owner-label filter the reaper uses cannot see
    them at all. Attribution is by run directory, the same signal state._group
    already uses to show them.

    No `running` field (cassini-qay.29): lifecycle._compose_candidates lists
    via `docker ps`, which only ever returns running containers, so every
    instance this type has ever carried was running=True — a fact this class
    once tracked but could never vary. orphaned_stacks() is about work still
    burning the box; an exited container costs nothing and is the ordinary
    residue of a finished run, which this type can no longer even represent.
    """

    name: str
    wid: str
    running_minutes: int
    # The daemon's reference to the container, as on `Candidate.ref`.
    ref: ContainerRef | None = field(default=None, compare=False, repr=False)


# How long a stack may run with no supervisor before it is considered abandoned.
# A launch brings the stack up around the same moment as its supervisor, so a
# short window would sweep runs as they start; an hour is far outside that and
# far inside the 3h43m an orphaned stack was observed burning CPU.
ORPHAN_GRACE_MINUTES = 60


def orphaned_stacks(
    containers: Iterable[ComposeContainer], *, live_supervisor_wids: set[str] | None
) -> list[ComposeContainer]:
    """Which of a run's own containers are running with nobody owning them.

    The leak the supervisor's docstring says the reaper exists for, and the one
    thing the reaper could not see: work still burning the box after whatever
    launched it is gone. Observed live at 3h43m, 11.1% CPU and 1.1GiB, while
    `cassini top` showed it in red and nothing acted.

    The model already had this concept — RunState.orphaned is "work running and
    no live supervisor". This is the same question asked by the component that
    can do something about it.

    `live_supervisor_wids=None` means the probe FAILED, and the answer is then
    nothing: condemning every run's stack on a reading that did not happen is
    this epic's own disease with the worst available blast radius.
    """
    if live_supervisor_wids is None:
        return []
    return [c for c in containers if c.wid not in live_supervisor_wids and c.running_minutes >= ORPHAN_GRACE_MINUTES]


# How long a finished container may linger. The SAME limit that applies to
# living resources, because a corpse outliving them is backwards: a supervisor
# that ran for 13 seconds sat on the box for six hours, because six hours is
# the grace a LIVING supervisor gets to survive a long run.
#
# Six hours is right for something WORKING and nonsense for something done. This
# is measured from when it finished (State.FinishedAt), not from when it started.
#
# Trade-off, stated rather than discovered later: `cassini top --history` reads
# exited supervisors, so container-derived history now covers about the last
# hour. The durable record is the manifest each run writes into its own
# directory, which `cassini status` reads and this does not touch.
CORPSE_TTL = labels.DEFAULT_TTL


def is_corpse(c: Candidate) -> bool:
    """Whether `c` is a container that stopped and stayed stopped.

    Not running, Docker reported when it finished, and that finish is not
    older than its latest start. A container stopped once and started again
    keeps the old FinishedAt, so one that is now paused (not "running", yet
    not done) would otherwise be judged on an exit it has since started over
    from, and lose the protections a living resource gets.
    """
    if c.running or c.finished_at is None:
        return False
    return c.started_at is None or c.finished_at >= c.started_at


def expiry(c: Candidate) -> datetime | None:
    """When `c` expires, derived from Docker's own timestamps. Decides nothing.

    THE one derivation (cassini-rmo4.2), for every role, read by `plan()` and,
    through `labels.derive_expiry()`, by the supervisor's verdict on a slice
    that died (lifecycle.reaped_at_ttl). Which formula applies follows from
    which timestamp the listing observed:

      - a corpse (`is_corpse()`: stopped, with a FinishedAt no older than its
        last start): that finish plus CORPSE_TTL;
      - otherwise a StartedAt: that moment plus the role's TTL, so a stopped
        container whose exit Docker did not report, or a paused one whose
        FinishedAt belongs to an earlier run, is judged from its start;
      - otherwise a `.Created` (only a network has one): that plus the role's
        TTL.

    None when there is nothing to derive from (a container that never
    started; see cassini-rmo4.5) or a role this version does not know, and
    `expired()` never condemns None. No label is read.
    """
    role = c.parsed.role
    if role is None:
        return None
    if is_corpse(c) and c.finished_at is not None:
        return c.finished_at + CORPSE_TTL
    if c.started_at is not None:
        return labels.derive_expiry(role=role, started_at=c.started_at)
    if c.created_at is not None:
        # A network's TTL counts from its creation, the moment it began.
        return labels.derive_expiry(role=role, started_at=c.created_at)
    return None


def expired(expires_at: datetime | None, now: datetime) -> bool:
    """Whether an expiry has been reached at `now`. Public because it is the
    ONE answer to that question: plan() asks it before removing a resource,
    and the supervisor asks it about a slice that died, to say whether this
    reaper is what killed it (cassini-fcfa). A second spelling of the
    comparison could disagree with this one at the boundary.

    `>=`, for every rule (cassini-rmo4.2): a resource exactly one TTL old is
    expired. An absent expiry never is: nothing to derive is never "expired"."""
    if expires_at is None:
        return False
    return now >= expires_at


def previous_runs(
    candidates: Iterable[Candidate],
    *,
    wid: str,
    run_id: str,
    occupied_wids: Iterable[str] = (),
    live_run_ids: Iterable[str] = (),
) -> list[Candidate]:
    """What the PREVIOUS run of this worktree left behind. Decides only.

    Cleanup that runs at the START of a run rather than at the end of the last
    one. `trap cleanup EXIT` cannot fire on SIGKILL or a host panic -- by
    construction, not oversight -- so every leak in this system lives on the
    crash path. This acts on LABELS, which survive in Docker's own store across
    a reboot, so it works regardless of whether the previous run executed any
    cleanup code at all.

    Four things it must never take:
      - the CURRENT run's containers (a run whose first act is to kill itself)
      - another worktree's run (the 2-slot cap makes concurrency normal)
      - a warm sidecar or its network, reused across runs BY DESIGN and
        carrying no run-id precisely because they outlive runs
      - a CONCURRENTLY LIVE sibling run of the SAME worktree

    That fourth one is cassini-fu1, and it is why this function lived in
    lifecycle.py unwired: as written it condemned every container of this wid
    with a different run-id and no liveness check whatsoever, so wiring it would
    have made a subagent's slice delete an in-flight baseline run's containers
    -- the exact state cassini-zn0 documents as reachable, since `cassini wid`
    is a pure function of the worktree path and a slice and a full run share one.

    It lives HERE now, not in lifecycle: this is a pure decision over data, which
    is what this module is, and keeping it beside `plan` means the two cannot
    drift about what "still busy" means. `occupied_wids` and `live_run_ids` come
    from the SAME canonical ownership lookup kill reads, so clean-at-start and
    kill cannot disagree about whether a worktree is free (cassini-fudf).
    """
    occupied = {w for w in occupied_wids if w}
    live = {r for r in live_run_ids if r}
    doomed: list[Candidate] = []
    for c in candidates:
        parsed = c.parsed
        if parsed.owner != labels.OWNER_VALUE:
            continue  # not ours, or pre-migration and unprovable
        if parsed.wid != wid:
            continue  # another worktree's business
        if parsed.role in labels.WORKTREE_SCOPED:
            continue  # warm by design; no run-id to be stale against
        if parsed.run_id is None or parsed.run_id == run_id:
            continue  # unidentifiable, or the run doing the cleaning
        if parsed.run_id in live:
            continue  # a CONCURRENT sibling of this worktree is using it
        if parsed.wid in occupied and not live:
            # Something of this worktree is still up and we could not say which
            # run owns it. Refuse rather than guess: the guess that can be wrong
            # is the one that destroys a running baseline.
            continue
        doomed.append(c)
    return doomed


def launch_time_leftovers(candidates: Iterable[Candidate], *, occupied_wids: Iterable[str] = ()) -> list[Candidate]:
    """Which run-scoped leftovers `previous_runs()` would remove the instant
    their own worktree's next run launches -- computed here with no launch
    actually pending, which is exactly what `plan()` cannot do.

    `plan()` and `previous_runs()` are not two strictnesses of one rule; they
    answer genuinely different questions, and this exists to make that
    difference visible rather than declare one of them wrong (cassini-hi9b).
    `plan()` needs no launch to anchor "stale" to -- its one expiry rule
    (`expiry()`) is a promise about AGE alone, so a
    corpse that is minutes old is correctly spared, and a reap that ran the
    instant such a corpse appeared would have nothing truthful to say about
    it yet. `previous_runs()`'s question has an instantaneous trigger
    instead: a launch of THIS wid is itself the proof that everything else of
    the wid is obsolete, no age required at all -- but that trigger has not
    happened when this runs. So there is no single rule to fold these into;
    the honest thing a reap can do is preview `previous_runs()`'s own answer,
    which is exactly what this does, reusing that function rather than
    re-deriving a second copy of its judgement.

    Grouped by wid and passed through `previous_runs()` one worktree at a
    time, with `run_id=""` -- a sentinel no real run carries, so the
    "identify the run doing the cleaning" branch never fires and EVERY
    previous-run-shaped resource of that wid is a candidate, the same as
    `previous_runs()` would see if a fresh run of that wid asked it right
    now. Every role reaches `previous_runs()` here, matching `start_run`'s own
    call (it hands `previous_runs()` the WHOLE `_reap_candidates()` list, not
    just supervisors) -- a stale SLICE corpse of an idle worktree is exactly
    as much a launch-time leftover as an exited supervisor, and reporting
    only the latter would just move the "different rule, no diagnostic" gap
    down one level instead of closing it.

    `live_run_ids` is deliberately SUPERVISOR-only, mirroring `start_run`'s
    own `mine.supervisors if m.running` -- a live slice's run-id is not what
    tells a launch "this worktree is spoken for", only a live supervisor is.
    `occupied_wids` carries the SAME compose-stack-occupancy signal `plan()`
    already takes as a parameter, so a stack left running with no supervisor
    to name it (cassini-fmm's shape) is refused here exactly as
    `previous_runs()` would refuse it for a real launch — reporting "the next
    launch would remove this" when it demonstrably would not is its own kind
    of dishonest output.

    Reports only. Nothing returned here is ever removed by this function.
    """
    by_wid: dict[str, list[Candidate]] = {}
    for c in candidates:
        if not c.is_ours:
            continue
        wid = c.parsed.wid
        if not wid:
            continue
        by_wid.setdefault(wid, []).append(c)

    occupied = {w for w in occupied_wids if w}
    found: list[Candidate] = []
    for wid, members in by_wid.items():
        live_run_ids = {
            m.parsed.run_id
            for m in members
            if m.running and m.parsed.run_id and m.parsed.role is labels.Role.SUPERVISOR
        }
        found.extend(previous_runs(members, wid=wid, run_id="", occupied_wids=occupied, live_run_ids=live_run_ids))
    return found


def plan(
    candidates: Iterable[Candidate],
    *,
    now: datetime | None = None,
    occupied_wids: Iterable[str] = (),
) -> list[Candidate]:
    """Which candidates should be removed. Decides only; removes nothing.

    Separated from execution on purpose — the interesting property of this
    module is its refusals, and a pure function is something a test can
    interrogate exhaustively without a daemon and without risk.

    One expiry rule decides (`expired(expiry(c), now)`, cassini-rmo4.2);
    what follows it are refusals to remove something still in use.
    """
    now = now or datetime.now(timezone.utc)
    items = [c for c in candidates if c.is_ours]

    # A running slice keeps its worktree's sidecar and network alive regardless
    # of their own expiry. Both may be long past it — the sidecar is warm and
    # reused, so it usually is — but removing a postgres out from under a
    # running test is the failure this whole design exists to avoid.
    protected_wids = {
        c.parsed.wid
        for c in items
        if c.running and c.parsed.role in (labels.Role.SLICE, labels.Role.SUPERVISOR) and c.parsed.wid
    }
    # ...and any worktree whose COMPOSE stack is still up, which the roles above
    # cannot see: a compose container carries none of cassini's labels, so it is
    # not a Candidate at all. Without this the rule was blind to a run whose
    # supervisor had EXITED while its stack kept running — exactly the state
    # cassini-fmm reported — and would pull the warm postgres out from under it.
    # A sixth private answer to "is this worktree busy" (cassini-fudf); the
    # caller now supplies ONE answer derived from the same lookup kill uses.
    protected_wids |= {w for w in occupied_wids if w}

    doomed: list[Candidate] = []
    for c in items:
        role, parsed = c.parsed.role, c.parsed
        if role is None:
            continue  # a role this version does not know: leave it to a newer reaper
        if not expired(expiry(c), now):
            continue
        # A CORPSE (stopped, and Docker said when) is past its hour since it
        # finished, and nothing runs in it to protect: it goes, as it always
        # did. Without that rule a 13-second supervisor lingered for six hours.
        corpse = is_corpse(c)
        # Only WORKTREE_SCOPED roles are spared below. A RUN-scoped container
        # past its expiry is condemned even while it is RUNNING: a slice that
        # outlives its hour is removed mid-suite, by design (the owner's
        # ruling in cassini-fcfa: the hour is the ceiling, and a slice that
        # needs longer should be split). The slice's own supervisor outlives
        # that removal and reports it as a reap at the TTL, not as a bare
        # SIGKILL (slices.run_slice_supervised).
        if role in labels.WORKTREE_SCOPED and not corpse:
            if parsed.wid in protected_wids:
                continue
            if c.attachments > 0:
                continue  # something is still using it — Docker's answer, not a label's
        doomed.append(c)
    return doomed


# cassini-qay.19. A stack started OUTSIDE cassini — `run_all_tests.sh` run
# directly on someone's laptop, bypassing `cassini run`/`cassini test`
# entirely — carries no cassini.* labels (so _reap_candidates cannot see it)
# and no working_dir under a cassini root (so _compose_candidates cannot
# either). Both listings are blind to it BY CONSTRUCTION, which is why 19
# containers and 3 networks reached four weeks unnoticed: nothing in the
# system had ever been able to see them, let alone reap them.
#
# `docker network prune -f` was refused for exactly this shared-box reason
# (this module's own opening docstring) — a blanket sweep by name or age
# would take a colleague's `adcp-*`-shaped container from argilla, vikunja
# or any other tenant right along with it. So this REPORTS, never removes:
# a name pattern is evidence a human can act on, not permission to act on it
# ourselves. The acceptance this satisfies is "visible to a human", not
# "reaped" — the bead's own words, and its own explicit refusal of the
# alternative: "NOT DONE IF the answer is a blanket prune".
#
# The prefix is deliberately narrow (salesagent's own project-name family,
# stated in the bead as "unambiguous") rather than a heuristic that would
# also catch a same-shaped stack another tenant legitimately owns.
FOREIGN_BUT_RECOGNIZABLE_PREFIXES = ("adcp-",)


def foreign_but_recognizable(projects: Iterable[tuple[str, bool]]) -> list[str]:
    """Compose project names matching a known family, but not cassini's own.

    Takes (project_name, is_cassini_owned) pairs — the caller already knows
    which containers carry cassini's owner label; this only judges the NAME.
    Cassini-owned projects are excluded even if the name would otherwise
    match, so a project this tool itself created is never reported as
    foreign to itself.
    """
    return sorted(
        {
            name
            for name, owned in projects
            if not owned and any(name.startswith(p) for p in FOREIGN_BUT_RECOGNIZABLE_PREFIXES)
        }
    )
