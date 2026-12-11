"""The follow: stream a supervisor's output and read how it ended (cassini-ry7g.2).

`cassini follow`, `cassini run --nodetach` and `cassini test` stream a
supervisor's logs to the terminal and exit with the run's own exit code. That
is a read from start to finish: find the supervisor (`state.resolve_supervisor`),
stream its output in bounded slices, poll between slices for a run stuck
provisioning, and read the exit code the container recorded. It used to live
in lifecycle.py, which removes and creates and so is handed a mutator and no
observer (docs/architecture/daemon-boundary.md, design step 4).

Every read goes through the `daemon.Observer` the command built, and the
lookups and the poll are `state.py`'s. This module holds what the follow alone
decides: when to give up on a run stuck provisioning, and that an unreadable
result is never an exit code.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

from cassini import daemon, labels, model, runtime, state, top
from cassini.state import SupervisorCount, resolve_supervisor


class Unobserved(RuntimeError):
    """Raised when a run's result could not be read at all.

    Distinct from any exit code on purpose. Every integer this module returns is
    an OBSERVATION — 127 means "nothing is running", which is a fact — and the
    one thing that must never be representable as an integer is "I do not know",
    because callers turn integers into process exit codes.
    """


class AmbiguousSupervisor(Unobserved):
    """Raised when two-or-more live supervisors share a wid and there is no
    further scope (a container=, a run_id, a kind) to pick between them.

    A SUBCLASS of Unobserved, deliberately: not knowing WHICH of several live
    supervisors to read from is exactly Unobserved's own invariant — "the one
    thing that must never be representable as an integer is I do not know" —
    so `follow()`'s and `run()`'s EXISTING `except Unobserved` handlers in
    main.py already catch this with no new exit code, and
    `bin/salesagent-remote-run`'s own `case "$_supervisor_rc"` (which treats
    any code it does not recognise as the suite's real result, cassini-wxzn)
    needs no change either.

    Previously this shape was silent: `follow_supervisor`'s wid-only ATTACH
    fallback took `ids[0]` of a wid-filtered query and guessed — an arbitrary
    choice between, for example, a full run's supervisor and a test slice's,
    since both carry the same `cassini.wid` (main.py's own follow() docstring
    names this "the disease this module keeps finding").
    """


# How long a run may sit PROVISIONING with a DECLARED required service
# unhealthy before `follow_supervisor` gives up waiting on it (cassini-afyh,
# split from cassini-fmm's second acceptance clause). The reported pathology
# hung 19 and 30+ minutes on a replica that could never recover — its own
# dependency's container was already gone, so no amount of further waiting
# would help. Ten minutes sits well clear of ordinary healthcheck startup
# noise (model.py's own "30s unhealthy during startup is noise" example) and
# well inside the reported hangs, so a genuinely stuck run is caught long
# before an operator would notice by hand.
PROVISIONING_STUCK_AFTER = timedelta(minutes=10)

# How often `follow_supervisor` interrupts its own stream to re-check whether
# the run it is following is still making progress. Coarse enough not to
# hammer the daemon; fine enough that PROVISIONING_STUCK_AFTER is never
# overshot by more than one interval.
FOLLOW_CHECK_INTERVAL = timedelta(seconds=30)


class ProvisioningStuck(RuntimeError):
    """Raised when a followed run has been PROVISIONING, with a declared
    required service unhealthy, for longer than PROVISIONING_STUCK_AFTER.

    Distinct from Unobserved: that means "the result could not be read at
    all"; this means "cassini gave up waiting because no amount of further
    waiting would help". The RUN itself is untouched — nothing on the box is
    killed, the supervisor and its compose stack keep running exactly as
    before. This only ends `follow_supervisor`'s own local wait, which is the
    literal "waits indefinitely" cassini-afyh is named for.

    Scoped to PROVISIONING on purpose, per the Core Invariant main.py already
    states elsewhere: health never gates whether a RUNNING run may continue.
    `provisioning_timeout_message` answers None the instant a run's phase
    leaves PROVISIONING, so this can never fire against a run that has moved
    on to testing.
    """


def provisioning_timeout_message(
    run: model.RunState, *, stuck_after: timedelta = PROVISIONING_STUCK_AFTER
) -> str | None:
    """A fail-fast message naming the stuck container, or None if not stuck.

    PURE — reuses `RunState.phase` and `RunState.unhealthy_required`, both
    already computed by the one poll pipeline (state.py/model.py), rather
    than re-deciding what "unhealthy" or "provisioning" mean here. Gated on
    `Phase.PROVISIONING` specifically: once work starts this always answers
    None, which is what keeps a RUNNING run's health from ever gating whether
    it may continue.
    """
    if run.phase is not model.Phase.PROVISIONING:
        return None
    unhealthy = run.unhealthy_required
    if not unhealthy:
        return None
    worst = max(unhealthy, key=lambda svc: svc.since_s or 0)
    if worst.since_s is None or worst.since_s < stuck_after.total_seconds():
        return None
    at_least = "at least " if not worst.exact else ""
    duration = top.format_elapsed(timedelta(seconds=worst.since_s))  # the rendering unhealthy_required_text uses
    return (
        f"giving up: {worst.service} has been unhealthy for {at_least}{duration} while still "
        f"provisioning — it cannot recover on its own. The run itself is untouched; "
        f"check it with `cassini status`, or stop it with `cassini kill`."
    )


def _run_for_supervisor(observer: daemon.Observer, wid: str, cid: str) -> model.RunState | None:
    """The RunState owning the supervisor container `cid` of worktree `wid`,
    via the one canonical poll (state.list_runs()).

    Deliberately NOT `main.latest_of`'s wid-arbitration — that answers "which
    run is this WORKTREE's latest among several", a real question when the
    caller only has a wid. Here the caller already knows exactly which
    supervisor it is following, so this only needs to find that container's
    OWN run.

    Checks membership across EVERY supervisor-role container of a run, not
    just the first (cassini-phdh) — `RunState.supervisor` returns the first
    `is_supervisor` match in container order, so a run whose first supervisor
    happened not to be `cid` read as owning nothing, even though `cid` was
    one of its own containers. The same ids[0]-shaped disease
    `find_supervisor()` had before cassini-0xop, just reached through an
    already-fetched RunState instead of a fresh docker query.

    Deliberately NOT `RunState.supervisors` either: that property is
    RUNNING-only (`model.live_supervisors`), and this lookup must still find
    an EXITED supervisor's own run — following raced against exit, and a
    caller reading None here treats it as "nothing to report yet", not as
    proof the run is gone. Checking `is_supervisor` directly over
    `run.containers` preserves that any-running-state contract exactly.

    `cid` carries two different shapes depending on which branch of
    `follow_supervisor` produced it, and BOTH are checked, never just one
    (cassini-gfwe):

    * the ATTACH path's `cid` really is the daemon's own short_id
      (`docker ps -q`'s own output) — the first branch below, unchanged since
      before this ticket.
    * the LAUNCH path's `cid` is instead the container's NAME
      (`launch()`/`start_run()`'s own return value,
      `<wid>-supervisor-<run_id[:8]>`) — a name can never equal a short_id,
      so checking only the first branch made `ProvisioningStuck`
      (cassini-afyh's 10-minute give-up) dead code for every run THIS
      invocation itself launched; only ATTACH could ever reach it. The second
      branch below parses that SAME construction back out — `wid` scopes it,
      because several runs of one worktree can be live at once (a full run
      and a test slice share a wid, and slices of the same kind run
      several-at-once up to the slot cap), so an unscoped run-id prefix could
      match the wrong sibling.

    No new daemon query either way — this reads only the SAME already-fetched
    `state.list_runs()` reply both branches already needed, not a second
    `docker inspect` to translate one representation into the other. A fresh
    `docker inspect` per provisioning check would also be invisible to
    tests/test_write_side_queries.py's own replay of `follow_supervisor`'s
    exact recorded call sequence — a new query there fails as "issued MORE
    docker queries than the recording holds", not as a passing test.

    None on any failure (unreachable daemon, container already gone): a poll
    that could not be read must never be read as "not stuck", but it must
    also never crash a stream that was otherwise progressing normally, so the
    caller treats None exactly like "nothing to report yet".
    """
    try:
        runs = state.list_runs(observer).runs
    except Exception:
        return None
    marker = f"{wid}-supervisor-"
    name_run_id_prefix = cid[len(marker) :] if cid.startswith(marker) else None
    for run in runs.values():
        if any(c.short_id == cid for c in run.containers if c.is_supervisor):
            return run
        if name_run_id_prefix and run.wid == wid and run.run_id and run.run_id.startswith(name_run_id_prefix):
            return run
    return None


def follow_supervisor(
    observer: daemon.Observer,
    wid: str,
    *,
    container: str | None = None,
    kind: labels.Kind | None = None,
    check_provisioning: Callable[[], model.RunState | None] | None = None,
    stuck_after: timedelta = PROVISIONING_STUCK_AFTER,
    check_interval: timedelta = FOLLOW_CHECK_INTERVAL,
) -> int:
    """Stream a supervisor's logs to this terminal, then return its exit code.

    `kind`, when given, scopes the wid-only ATTACH fallback (below) to
    supervisors of that one kind — a full RUN and a TEST slice of the same
    worktree share one wid, so an unscoped caller that wants specifically
    "the full run" (e.g. `cassini run`'s own non-detached ATTACH-and-block
    path, which already knows it means RUN) must say so, same reasoning as
    `container=` naming an exact id. Ignored entirely when `container` is
    given. Default None preserves every existing caller's unscoped behavior.

    The wrapper's ATTACH branch used to tail `.sa-run.log` and poll
    `.sa-run.exit` — artefacts only the OLD payload writes. Once ATTACH became
    cross-path (cassini-03k.5.5) it started detecting supervisor runs it could
    not then follow: an empty tail and a poll that says RUNNING forever
    (cassini-03k.22).

    Neither file is needed. The logs are the container's, and the exit code is
    on the container itself — durable on the daemon regardless of what happens
    to this shell.

    Bounded, not unbounded (cassini-afyh): the stream is issued in
    `check_interval`-sized slices rather than one indefinite call, so a
    supervisor whose remote suite is blocked forever on a structurally
    unhealthy dependency (cassini-fmm's tls-gw3/proxy.adcp.test shape) no
    longer hangs this call for as long as the box hangs. Each slice that ends
    on its own timeout (the container is still running) triggers ONE
    provisioning check; a genuinely progressing run — including one that is
    simply slow to build/pull — sees no behaviour change at all, because
    `provisioning_timeout_message` only ever fires on Phase.PROVISIONING with
    a DECLARED required service unhealthy past `stuck_after`. `check_provisioning`
    exists for tests; production callers leave it at its default (a real poll).
    """
    # RUNNING only. Following an EXITED supervisor replays a finished run's
    # output and returns its exit code — presenting old results as this
    # invocation's, which is precisely cassini-03k.16, the bug this whole area
    # exists to prevent. Reproduced: a container that had exited 17 the previous
    # day streamed "OLD-RUN-OUTPUT-FROM-YESTERDAY" and returned 17.
    #
    # 127 when nothing is running, so the wrapper falls back to the file path
    # rather than inventing a result. The exit code is read AFTER the stream
    # ends, from the container we actually followed.
    if container:
        # Following THIS run, named by the launcher. Safe even once it has
        # exited: the name embeds the run-id, so it cannot be an earlier run.
        # A suite that finishes between launch and follow is ordinary — the
        # fake-fast case reported "NOT FINISHED" until this existed.
        cid = container
    else:
        # Following whatever is in flight for a WORKTREE (the ATTACH case).
        # Running-only, because an exited supervisor here would be a PREVIOUS
        # run, and replaying its output and exit code as the current one is
        # cassini-03k.16 (reproduced: a container that exited 17 the day before
        # streamed its logs and returned 17).
        #
        # Through the shared resolver, not a bare list — a MANY match (two or
        # more live supervisors sharing this wid) is a fact this call is
        # structurally forced to look at, never silently `ids[0]`-picked.
        match = resolve_supervisor(observer, wid, running_only=True, kind=kind)
        if match.count is SupervisorCount.NONE:
            return 127
        if match.count is SupervisorCount.MANY:
            raise AmbiguousSupervisor(
                f"{len(match.ids)} live supervisors share wid {wid} ({', '.join(match.ids)}) — "
                "cannot tell which one to follow without a container id, a run_id, or a kind. "
                "Pass container= explicitly, or narrow with `cassini status`/`cassini stats`."
            )
        # SupervisorCount.ONE already ruled out NONE/MANY above, so `.one` is
        # never None here — asserted, not cast, so the type checker's proof
        # stays honest rather than papered over.
        assert match.one is not None
        cid = match.one

    poll = check_provisioning if check_provisioning is not None else lambda: _run_for_supervisor(observer, wid, cid)
    cursor = daemon.LogCursor()
    while True:
        try:
            observer.follow_logs(cid, since=cursor, timeout=check_interval.total_seconds())
            break  # the stream ended on its own — the container exited
        except runtime.TimeoutExpired:
            # The observer retains the last visible daemon log timestamp and
            # deduplicates its inclusive boundary, even across a silent slice.
            run = poll()
            if run is not None:
                message = provisioning_timeout_message(run, stuck_after=stuck_after)
                if message is not None:
                    raise ProvisioningStuck(message) from None
            continue
    rc = observer.exit_code_said(cid)
    try:
        return int(rc)
    except ValueError:
        # NOT zero. `check=False` means a failed inspect — daemon unreachable,
        # container already gone — returns empty stdout, and int("") raising was
        # being caught into `return 0`. Both callers do typer.Exit(rc)
        # immediately, so a docker failure reported as a PASSING test run
        # (cassini-03k.39).
        #
        # Third call site of one disease: a non-observation read as a result.
        # cassini-03k.16 presented an old run's exit code as this one's;
        # cassini-03k.32 had ten containers up with nothing under test alive.
        # Raising is what makes this one structurally different from those —
        # there is no value a caller could mistake for an answer.
        raise Unobserved(
            f"could not read an exit code for {cid}: docker inspect returned {rc!r}. "
            f"The run's result is UNKNOWN — this is not a pass."
        ) from None
