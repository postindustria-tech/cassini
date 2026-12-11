"""The kill: what it reads, what it removes, and what it came to (cassini-zz1l).

One procedure for every surface that kills on a user's word: `cassini kill`
(main.py) and the stats TUI's 'k' key (stats_app.py) call `kill_run` and render
`Killed.verdict`; neither builds, merges or grades a kill record itself.

## Why the kill is not in lifecycle.py

A kill reads, removes, and reads again: the attribution lookup, the removals,
the networks and volumes of each project it earned, and the liveness poll that
says whether the worktree stopped. `lifecycle.py` receives a mutator and no
observer (docs/architecture/daemon-boundary.md, design step 4, cassini-ry7g.2),
so a read that has to come AFTER a removal cannot happen there, and a callable
handed in to make it would be a daemon handle under another name.

So this module sequences, and decides only what the kill came to. Every read is
`state.py`'s, through the `daemon.Observer` it is handed; every removal is
`lifecycle.py`'s, through the `daemon.Mutator` it is handed, deciding from the
attribution passed to it. Nothing here builds docker argv or chooses what to
remove.

Liveness is ONE predicate, `model.PollStatus.is_live()`, asked of one poll
(`state.is_live`, `state.run_work_still_live`). An attempt that found nothing of
its own scope used to OR the attribution's live siblings with that answer by
hand; a sibling is a running supervisor or slice, which the poll already
counts, and the poll taken after the removal is the newer fact.
"""

from __future__ import annotations

import enum
from collections.abc import Callable
from dataclasses import dataclass, replace

from cassini import daemon, lifecycle, model, runtime, state, top


class KillOutcome(str, enum.Enum):
    """What a kill came to, once, for every surface that reports it (cassini-zz1l)."""

    STOPPED = "stopped"  # supervisors removed, and the worktree no longer reads as in flight
    CLEANED_UP = "cleaned-up"  # no supervisor of this scope, but its leftover stack was removed
    STILL_IN_FLIGHT = "still-in-flight"  # something was removed, and work is still running
    NOT_STOPPED = "not-stopped"  # nothing removed, and the worktree still reads as live
    NOTHING = "nothing"  # nothing removed, and nothing is live


class Tone(str, enum.Enum):
    """How much a line of a verdict weighs. A renderer maps it to its channel
    (a colour, a toast severity); it never decides it."""

    DONE = "done"  # what the kill did
    DETAIL = "detail"  # an itemised fact under it
    WARNING = "warning"  # what it could not do, or deliberately did not


@dataclass(frozen=True)
class KillVerdict:
    """A kill's outcome and the sentences that state it, in order.

    cassini-zz1l. `cassini kill` and the stats TUI's 'k' key each used to derive
    this from the kill's result themselves, and their copies drifted: the TUI
    never said which stack it had spared. Both now print exactly these lines;
    the CLI exits on `ok`, the TUI colours its toast by `warns`.
    """

    outcome: KillOutcome
    lines: tuple[tuple[Tone, str], ...]

    @property
    def ok(self) -> bool:
        """Whether the kill did what it was asked: the worktree stopped reading as
        in flight, or a leftover stack was cleared. A sibling spared on purpose is
        not a failure (cassini-gm1)."""
        return self.outcome in (KillOutcome.STOPPED, KillOutcome.CLEANED_UP)

    @property
    def warns(self) -> bool:
        return any(tone is Tone.WARNING for tone, _text in self.lines)


def _unique(*groups: tuple) -> tuple:
    """Every item of `groups`, in order, once."""
    return tuple(dict.fromkeys(item for group in groups for item in group))


@dataclass(frozen=True)
class Killed:
    """What a kill actually did — and what it refused to do, and why.

    Iterates and lens as the supervisor-id list it used to return, so existing
    callers keep working; the extra fields are what stops `cassini kill` from
    asserting an outcome it was never told (main.py printed "removed leftover
    compose stack for this worktree, if any owned it alone" UNCONDITIONALLY
    while this function returned only ids — a sentence that was a lie exactly
    when a conflict spared the stack, and the one cassini-fmm is named after).

    cassini-zz1l made it the kill's ONE record: `kill_run` builds it, `verdict`
    states what it came to, and `cassini kill` and the stats TUI only render
    that. `members` is what the kill's own lookup found, as it was BEFORE the
    removal -- the kind and the alive-or-corpse state of each entry are only
    readable while the container exists, which is why `cassini kill` used to
    take a second attribution query of its own just to label its summary.
    """

    supervisors: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    spared: tuple[str, ...] = ()
    conflicts: tuple[model.Member, ...] = ()
    # True only when `supervisors` is empty AND the poll taken after the
    # removal still reads the wid as live (`model.PollStatus.is_live`,
    # unscoped): a live sibling this call's run_id/kind scope never touched, or
    # an orphaned run with no supervisor left. Exists so a caller reading an empty `supervisors` never
    # has to guess whether that means "genuinely nothing here" or "this
    # specific query missed something that is still alive" (cassini-21hq) —
    # the two used to be indistinguishable from `Killed` alone, and the
    # absence of a "killed supervisor ..." line was the only, easy-to-miss,
    # signal of the second.
    still_live: bool = False
    wid: str = ""
    members: tuple[model.Member, ...] = ()
    # The question a kill exists to change the answer to, asked again AFTER it
    # (state.run_work_still_live, cassini-souh/cassini-5kxe): True when the kill
    # removed something, spared no sibling, and the worktree still reads as
    # having a full run in flight. Set by `kill_run`, never by the primitive,
    # which reports only what it attempted.
    in_flight_after: bool = False

    def __iter__(self):  # noqa: ANN204
        return iter(self.supervisors)

    def __len__(self) -> int:
        return len(self.supervisors)

    def __bool__(self) -> bool:
        # `.removed` too, not `.supervisors` alone (cassini-myky): a kill that
        # found no supervisor of its OWN scope but DID remove real leftover
        # compose-stack containers/resources is a genuine, successful
        # cleanup — reading it as falsy is what let `cassini kill` and
        # stats_app's TUI kill handler both report "nothing happened" for a
        # real cleanup that just happened.
        return bool(self.supervisors or self.removed)

    def merged(self, later: Killed) -> Killed:
        """This attempt and a `later` one as one record.

        Both attempts' work, because the first really did kill what it killed
        and leaving it out would be the lie cassini-fmm is named after; each item
        once, because a project-only container both attempts reported is one
        container. Liveness is the later attempt's reading: it is the newer fact.
        """
        return Killed(
            supervisors=_unique(self.supervisors, later.supervisors),
            removed=_unique(self.removed, later.removed),
            spared=_unique(self.spared, later.spared),
            conflicts=_unique(self.conflicts, later.conflicts),
            still_live=later.still_live,
            wid=later.wid or self.wid,
            members=tuple({m.id: m for m in (*self.members, *later.members)}.values()),
            in_flight_after=later.in_flight_after,
        )

    @property
    def outcome(self) -> KillOutcome:
        if not self:
            return KillOutcome.NOT_STOPPED if self.still_live else KillOutcome.NOTHING
        if self.in_flight_after:
            return KillOutcome.STILL_IN_FLIGHT
        return KillOutcome.STOPPED if self.supervisors else KillOutcome.CLEANED_UP

    @property
    def verdict(self) -> KillVerdict:
        """The outcome and its sentences, built here and only here (cassini-zz1l)."""
        wid = self.wid
        outcome = self.outcome
        lines: list[tuple[Tone, str]] = []
        was = {m.id: (model.kind_from_workdir(m.workdir), m.running) for m in self.members}

        def entries(ids: tuple[str, ...]) -> None:
            # One labelled line per entry (cassini-7950). An id the lookup never
            # described (a network or a volume) still gets a line, saying "?":
            # silence is what caused the misread.
            for cid in ids:
                kind, was_running = was.get(cid, (None, False))
                lines.append((Tone.DETAIL, f"  {cid} — {top.entry_label(kind, was_running)}"))

        if outcome is KillOutcome.NOTHING:
            # Both surfaces' sentences for this case in one, so neither loses its
            # vocabulary: `cassini kill`'s "no in-flight run found" and the TUI's
            # "nothing to kill (already gone?)".
            lines.append((Tone.WARNING, f"no in-flight run found for {wid} — nothing to kill (already gone?)"))
        elif outcome is KillOutcome.NOT_STOPPED:
            # cassini-21hq: an empty `supervisors` is not a quiet worktree. Its own
            # loud sentence, never the ordinary "nothing here" one, and no "retry":
            # kill_run already tried the widest scope there is (cassini-fca5).
            lines.append(
                (
                    Tone.WARNING,
                    f"found no supervisor to kill for {wid}, but it is still registered as live on the "
                    f"daemon — this run was NOT stopped. Run `cassini status {wid}` to find the run that "
                    "is actually live, then kill that id directly.",
                )
            )
        else:
            if self.supervisors:
                # The summary line keeps its exact wording: it is what a caller
                # greps for (tests/test_kill_still_live.py).
                lines.append((Tone.DONE, f"killed supervisor {' '.join(self.supervisors)} for {wid}"))
                entries(self.supervisors)
            else:
                # cassini-myky: no supervisor of this scope, but real leftovers
                # removed -- a successful cleanup, not "nothing happened".
                lines.append((Tone.DONE, f"no supervisor found for {wid}, but removed its leftover compose stack"))
            if self.removed:
                lines.append(
                    (Tone.DETAIL, f"removed {len(self.removed)} container(s)/resource(s) of its compose stack")
                )
                entries(self.removed)
            else:
                lines.append((Tone.DETAIL, "no compose stack of its own to remove"))
        # What the kill deliberately did not touch is part of what it did, on
        # every outcome: a live sibling's stack (cassini-gm1), named with its
        # kind, because sparing a SLICE and sparing a FULL run are different
        # decisions (cassini-7950), and the stats TUI never said it at all.
        for c in self.conflicts:
            lines.append(
                (
                    Tone.WARNING,
                    f"spared the {top.kind_from_workdir_label(c.workdir)} compose stack under "
                    f"{c.workdir or '(unknown workdir)'}: run {c.run_id or '?'} is live there ({c.id}). "
                    "`cassini kill --force` overrides.",
                )
            )
        if self.spared and not self.conflicts:
            lines.append(
                (
                    Tone.DETAIL,
                    f"{len(self.spared)} container(s) share this compose project but were created "
                    "elsewhere — reported, not removed (the project name is not ours to own).",
                )
            )
        if outcome is KillOutcome.STILL_IN_FLIGHT:
            # cassini-souh's invariant: success only when the worktree stopped
            # reading as in flight, or a sentence saying why not.
            lines.append(
                (
                    Tone.WARNING,
                    f"{wid} STILL reads as in flight after this kill — work is running that this kill could "
                    "not remove. `cassini run` will keep refusing until it is gone. Inspect it with "
                    "`cassini stats`, and remove it directly if it is not yours to keep.",
                )
            )
        return KillVerdict(outcome=outcome, lines=tuple(lines))


def kill_supervisor(
    observer: daemon.Observer, mutator: daemon.Mutator, wid: str, *, run_id: str | None = None, force: bool = False
) -> Killed:
    """Stop this run's supervisor(s) AND its compose stack. Reports what it spared.

    A caller of `state.attributed` (the lookup behind `containers_for`), which
    is the whole point: this function used
    to reach the compose stack ONLY through `find_supervisor(...)` with
    `running_only=True` defaulted, so

      - a run whose supervisor had EXITED yielded no supervisor, hence no
        workdir, hence the stack was never reached at all (cassini-fmm: an
        exited supervisor beside an `Up 53 minutes (unhealthy)` tls-gw3), and
      - a supervisor carrying no `cassini.workdir` label was skipped for the
        same reason (cassini-8uii: eight compose services left running after
        kill reported success).

    Both were one structural fault — the chain was entered only through a live,
    correctly-labelled supervisor — and both disappear now the workdir is
    resolvable from the wid itself, under EITHER mirror root.

    The stack is removed only for members the lookup reached by LABEL or by
    WORKDIR. A member reached only by compose PROJECT is reported and left
    alone: the project name is not cassini's to control (test-stack.sh exports
    `adcp-test-$$`, a PID from the supervisor's own namespace), so authorising
    a removal on it would let killing one worktree destroy another's stack.

    `conflicts` — live RUN_SCOPED siblings (supervisors AND slices, cassini-sxfp)
    of this wid outside this query's scope — are reported rather than silently
    obeyed. Their workdirs are spared unless `force`, which is the "owned it
    alone" guard promoted from an invisible inline `if` to something a caller
    must look at and CAN print. A conflicting SLICE carries no workdir label
    (`run_slice_supervised` never stamps one), so surfacing it here widens
    nothing this function actually removes — see `containers_for`'s own
    comment on the `conflicts` block for why.

    cassini-ockg: a WRITE-side operation (removes containers/networks/
    volumes), so it refuses on a failed handshake — raised directly, matching
    this function's existing contract (it already raises on a lookup
    failure; killing is never a courtesy that swallows its own errors).
    """
    runtime.verified_daemon()
    found, refs = state.attributed(observer, wid, run_id=run_id)
    removal = lifecycle.remove_for_kill(mutator, found, refs, wid=wid, force=force)

    removed = list(removal.removed)
    # Networks and volumes carry the project label but NOT working_dir, so they
    # cannot be bounded the same way: cleared only for the projects the removal
    # earned, read after its containers went, in the order a removal needs.
    for project in removal.earned_projects:
        removed += [
            f"network {n}" for n in lifecycle.remove_networks(mutator, state.compose_networks(observer, project))
        ]
        removed += [f"volume {v}" for v in lifecycle.remove_volumes(mutator, state.compose_volumes(observer, project))]

    # Nothing of THIS call's own scope was found -- a fact about the QUERY (the
    # wid/run_id label filter), not necessarily about the box: a stale run_id
    # picked by a caller's own `latest_of` (cassini-21hq) or an orphaned run
    # whose supervisor is already gone (cassini-fmm). The one liveness
    # predicate answers it, asked after the removal; a normal kill that found
    # and removed its own supervisor never pays for that round trip.
    still_live = not removal.supervisors and state.is_live(observer, wid)

    return Killed(
        supervisors=removal.supervisors,
        removed=tuple(removed),
        spared=removal.spared,
        conflicts=found.conflicts,
        still_live=still_live,
        wid=wid,
        # What each container WAS, from the lookup this kill already made: the
        # summary's kind and alive-or-corpse labels (cassini-7950) need no second
        # query, and could not get one afterwards -- the containers are gone.
        members=found.members,
    )


def kill_run(
    observer: daemon.Observer,
    mutator: daemon.Mutator,
    wid: str,
    *,
    run_id: str | None = None,
    force: bool = False,
    before_widening: Callable[[str], None] | None = None,
) -> Killed:
    """Kill one run of `wid` and return the ONE record of what that did (cassini-zz1l).

    `cassini kill` and the stats TUI's 'k' key each ran this procedure
    themselves: they merged two kill results by hand, re-polled liveness for a
    verdict of their own, and the TUI never ran the fallback below. Both now
    call this and render `Killed.verdict`.

    1. The kill, scoped to `run_id` when the caller named one.
    2. cassini-souh: the scoped kill removed something but the worktree still
       reads as in flight. The SIGKILL itself created the leftover
       (run_all_tests.sh's `trap cleanup EXIT` never fires) and those compose
       containers carry no run-id label, so only the unscoped kill reaches
       them. `before_widening` hears a sentence first, because this is a second
       round trip and in a live TUI an unexplained pause reads as a hang.
    3. cassini-fca5: the scoped kill found nothing of its own, yet the wid still
       reads live and no other run explains it -- the scope can be stale while
       the work is not gone, so the unscoped kill tries once more.
    Neither widens past a live sibling (`conflicts`, cassini-gm1): a run the
    caller never named is never swept up by surprise.
    4. The question the kill exists to change the answer to, asked again
       (cassini-5kxe): does the worktree still read as having a full run in
       flight. Asked only when something was removed and no sibling was spared;
       an empty kill's `still_live` already answers it.
    """
    killed = kill_supervisor(observer, mutator, wid, run_id=run_id, force=force)
    if killed and run_id is not None and not killed.conflicts and state.run_work_still_live(observer, wid):
        if before_widening is not None:
            before_widening(f"{wid} still reads as in flight — retrying without the run scope")
        killed = killed.merged(kill_supervisor(observer, mutator, wid, force=force))
    elif not killed and killed.still_live and run_id is not None and not killed.conflicts:
        killed = killed.merged(kill_supervisor(observer, mutator, wid, force=force))
    in_flight = bool(killed) and not killed.conflicts and state.run_work_still_live(observer, wid)
    return replace(killed, wid=wid, in_flight_after=in_flight)
