"""What a run IS, projected from what the daemon says. Nothing is stored twice.

The bug this module exists to make impossible, stated once: a monitor reported
`phase=testing` next to an `elapsed` copied from a file belonging to a run that
had already died. Phase and elapsed were derived from different sources and
were free to disagree, so they did.

The fix is structural, and it took two review passes to actually land. Both
earlier attempts claimed the bad state was "unrepresentable" while a dataclass
still generated an `__init__` that accepted the offending value — the second
one was broken in review by constructing
`Observation(running=True, started_at=<a dead run's value>)` and getting
`phase testing / elapsed 3:13:49` back out. Moving a fact behind a named
constructor does not make it unconstructible. Convention dressed as a type.

So the rule here is stronger and checkable:

    **No fact about a run enters this model except inside a payload the daemon
    produced.**

`Observation` takes the raw `inspect` mapping. `DaemonTime` takes the raw
`info` mapping. Neither takes a timestamp, a phase, or a duration — there is no
argument through which a value from somewhere else could arrive. Everything
observable is a property computed from those payloads on read, so two derived
values cannot drift apart: they are recomputed from the same bytes every time.

## Why the clock comes from the daemon

`elapsed` subtracts two times. If "now" came from this machine and `StartedAt`
from the box, the difference would carry the skew between them — and clamping a
negative result to zero would render that skew as a confident `0m00s`. Today
the whole subtraction happens on the box inside sa-top's probe, so skew cannot
enter; that property must survive the move. `info["SystemTime"]` is the
daemon's own clock, so both operands come from the same machine.
"""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from cassini import labels, manifest

# Docker emits RFC3339Nano with a `Z` suffix, and Go strips trailing zeros — so
# the fractional part can be any width (live values on the box carry 8 digits).
# CPython 3.10's fromisoformat accepts exactly 3 or 6, and rejects every shape
# Docker actually produces. requires-python is >=3.10, so this normalisation is
# mandatory rather than defensive: it must PAD as well as truncate.
_TS = re.compile(r"^(?P<head>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(?P<frac>\d+))?(?P<tz>Z|[+-]\d{2}:\d{2})?$")

# The two mirror roots, and the ONE place either is spelled. Here rather than in
# state.py because a root is part of what a wid MEANS, and state.py imports this
# module — but the deeper reason is cassini-fudf: these had TEN names across the
# package (state.RUN_BASE aliased this one, lifecycle.SLICE_BASE and main.BASE
# and main.RUN_BASE re-spelled them, main.run_base() could override one at
# runtime), and a caller that knew only /srv/sa-runs was structurally blind to
# every slice. One immutable pair, no runtime override: an override produced
# containers no ownership lookup could ever attribute.
RUN_ROOT = "/srv/sa-runs"
SLICE_ROOT = "/srv/sa-tests"


# REMOTE_TEST_BASE is the salesagent repo's contract (tests/test_main_pure.py::
# TestTheRunRootHasOneDefinition pins it) and it is honoured HERE rather than
# only in main.run_base(). That placement is the fix, not a concession: an
# override that the attribution path could not see produced containers under a
# root no ownership lookup would ever walk — unattributable by construction.
# One definition, resolved in one place; the value may vary, the rule may not.
#
# cassini-20i0: the value must ALSO be a genuine, distinct root, not just any
# string. cassini_roots() below is documented as "every root a run may live
# under" and only holds that shape if run_root() and SLICE_ROOT never coincide
# — if they do, the tuple silently collapses to ONE root, and every consumer
# built on it (wid_from_workdir, kind_from_workdir, lifecycle's own walks)
# goes blind to the slice half without raising anything. A full `cassini run`
# that inherits REMOTE_TEST_BASE=SLICE_ROOT from its environment is exactly
# how a run silently launches into the slice-scratch namespace — shared,
# concurrently-mutated space no full run owns — and still reports exit=0
# after pulling nothing. Refusing here, once, at the one place the override
# is resolved, covers every caller instead of guarding each one individually.
#
# The override's NAME, spelled once (cassini-sh0c). It was a bare literal inside
# `run_root()` -- exactly the shape `HOST_ENV` had before cassini-dche named it,
# and for the same reason: `run_root()` and the provenance line that says where
# its answer came from are two readers of one variable, and two spellings is how
# a provenance comes to name a variable the value did not come from.
BASE_ENV = "REMOTE_TEST_BASE"


def run_root() -> str:
    root = os.environ.get(BASE_ENV, RUN_ROOT)
    if root == SLICE_ROOT:
        raise ValueError(
            f"{BASE_ENV}={root!r} resolves to the SAME path as the slice "
            "scratch root (SLICE_ROOT) -- refusing rather than silently routing "
            "a run into space every `cassini test <suite>` slice shares and "
            "mutates concurrently. Unset "
            f"{BASE_ENV} to use the default "
            f"run root ({RUN_ROOT!r}), or point it at a root that is not SLICE_ROOT."
        )
    return root


def cassini_roots() -> tuple[str, ...]:
    """Every root a run of this box may live under, override included."""
    return (run_root(), SLICE_ROOT)


# Compose writes these on every container/network/volume it creates. They are
# the ownership signal for the app's stack, which carries no label of ours — so
# they are vocabulary, not an implementation detail of whoever reads them. Four
# copies collapsed here (lifecycle.py twice, state.py, and two raw literals in
# this very module).
COMPOSE_PROJECT = "com.docker.compose.project"
COMPOSE_WORKDIR = "com.docker.compose.project.working_dir"
COMPOSE_SERVICE = "com.docker.compose.service"


def wid_from_workdir(workdir: str) -> str | None:
    """The wid a run directory belongs to, under EITHER mirror root.

    The inverse of `<root>/<wid>`, and the only correct one: a reader that knows
    a single root cannot see half the population. Returns None for a path under
    neither root — that is what bounds every ownership lookup built on it, since
    a recognisable NAME is not ownership (reaper.foreign_but_recognizable).
    """
    for root in cassini_roots():
        prefix = f"{root}/"
        if workdir.startswith(prefix):
            rest = workdir[len(prefix) :].split("/", 1)[0]
            if rest:
                return rest
    return None


def kind_from_workdir(workdir: str) -> labels.Kind | None:
    """Which KIND of run owns this directory, derived from its root.

    The root already carries the kind, and throwing it away is what made a
    `kind=` scope unsafe: a container attributed by workdir carries no
    cassini.kind label, so asking "is a RUN live" of an orphaned full-run stack
    answered False while the stack was plainly up.
    """
    for root, kind in ((run_root(), labels.Kind.RUN), (SLICE_ROOT, labels.Kind.TEST)):
        if workdir.startswith(f"{root}/"):
            return kind
    return None


# A container that never started: Docker reports a zero timestamp
# (0001-01-01T00:00:00Z) rather than null. Matched by DATE alone, because only
# the date is stable — the tail varies for the reason _TS above exists.
#
# The constant used to hold the full timestamp and the check below used its own
# copy of the date, so nothing read this name at all: the same one-fossil-two-
# copies shape as cassini-qay.22's DEFAULT_XDIST_N, one module over.
_NEVER_STARTED_DATE = "0001-01-01"


class Reach(str, Enum):
    """HOW a container was attributed — and therefore what may be done to it.

    The bound has to be a property of the ANSWER, not a filter every caller
    remembers to add. `remove()` acts on LABEL and WORKDIR members only; a
    PROJECT_ONLY member is reported and never destroyed.

    That distinction is not theoretical. A compose project name is not
    cassini's to control: scripts/test-stack.sh exports
    COMPOSE_PROJECT_NAME="adcp-test-$$" unconditionally, where $$ is a PID
    inside the supervisor container's own namespace — a small integer from a
    fresh namespace per run. Two of the box's five concurrent supervisors can
    trivially both be `adcp-test-30`. Removing by project name alone would let
    killing worktree A destroy worktree B's stack, with neither the workdir nor
    the wid entering the decision.
    """

    LABEL = "label"  # carries cassini.wid — ours beyond doubt
    WORKDIR = "workdir"  # compose working_dir resolves under one of our roots
    PROJECT_ONLY = "project"  # shares a compose project, but nothing else says it is ours


@dataclass(frozen=True)
class Member:
    """One container in an attribution, with how it was reached."""

    id: str
    reach: Reach
    running: bool = False
    run_id: str | None = None
    workdir: str = ""
    role: labels.Role | None = None
    service: str = ""

    @property
    def removable(self) -> bool:
        """PROJECT_ONLY is never destroyed — see Reach."""
        return self.reach in (Reach.LABEL, Reach.WORKDIR)


@dataclass(frozen=True)
class Attribution:
    """Every container belonging to one run of one worktree.

    The single answer every command reads. Liveness is NOT a field here: it is
    a named projection over this value (has_running_supervisor /
    has_running_work / occupies_box), because those are three genuinely
    different questions and collapsing them broke the launch path — the
    wrapper's ATTACH gate skips the rsync, so a wide "live" makes it attach to
    a supervisor-less run and grade code that was never synced.

    Furniture is deliberately absent. Sidecars and networks outlive any single
    run (labels.WORKTREE_SCOPED; labels.build RAISES if asked to stamp a run-id
    on one), so putting them in a run-scoped value and defending them with a
    comment would be a rule kept by every caller remembering. `kill` never
    HOLDS furniture, so it cannot kill it.
    """

    wid: str
    run_id: str | None = None
    kind: labels.Kind | None = None
    supervisors: tuple[Member, ...] = ()
    stack: tuple[Member, ...] = ()
    workdirs: tuple[str, ...] = ()
    projects: tuple[str, ...] = ()
    # Live supervisors of this wid that this query did NOT scope to. A verdict
    # about the QUERY ("could I attribute cleanly?"), not an inventory. There is
    # deliberately no `sole_owner` boolean: `not conflicts` is the exact form a
    # caller would branch on, which restores the invisible `if` that conflicts
    # exists to expose.
    conflicts: tuple[Member, ...] = ()

    @property
    def members(self) -> tuple[Member, ...]:
        return self.supervisors + self.stack

    @property
    def removable(self) -> tuple[Member, ...]:
        return tuple(m for m in self.members if m.removable)

    # -- the three projections. Each caller names the one it takes. --

    @property
    def has_running_supervisor(self) -> bool:
        """Something is here to FOLLOW. The wrapper's ATTACH gate and
        main's in-flight warning read this one."""
        return any(m.running for m in self.supervisors)

    @property
    def has_running_work(self) -> bool:
        """A tests/app container or slice is EXECUTING."""
        return any(m.running and (m.service == _WORK_SERVICE or m.role is labels.Role.SLICE) for m in self.members)

    @property
    def occupies_box(self) -> bool:
        """ANY attributed container is up, so the workdir is not free.

        What clean-at-start and the reaper must read. This is the question the
        old `is_running_work` answered wrongly for cassini-fmm: an exited
        supervisor beside a running tls-gw3 read NOT live while physically
        blocking the next run.
        """
        return any(m.running for m in self.members)


def parse_docker_time(raw: str | None) -> datetime | None:
    """A tz-aware datetime, or None when Docker is telling us 'never'."""
    if not raw or raw.startswith(_NEVER_STARTED_DATE):
        return None
    m = _TS.match(raw.strip())
    if not m:
        return None
    frac = (m.group("frac") or "")[:6].ljust(6, "0")
    tz = m.group("tz") or "+00:00"
    if tz == "Z":
        tz = "+00:00"
    try:
        return datetime.fromisoformat(f"{m.group('head')}.{frac}{tz}")
    except ValueError:
        return None


# The poll (daemon._POLL_SCRIPT) samples `docker info`'s SystemTime AFTER `docker
# inspect` (cassini-uew6 moved it there — StartedAt and Health.Log are read no
# later than the SystemTime that anchors them now), but still BEFORE `docker
# logs --timestamps`, further down the same script. A container whose last
# line of output lands in that remaining gap gets a `mark` newer than the
# `observed` this run was even measured against, and a bare subtraction goes
# negative — cassini-s7tw's `quiet: -1h59m` for the clock-disagreement shape,
# or a few hundred milliseconds of ordinary round-trip for the honest one.
#
# That gap is real and is at most a few hundred milliseconds (the round trip
# this script makes, not a clock disagreement) — clamping a negative inside
# it to zero is honest: a run cannot have been quiet, or have been running,
# for less than no time. A negative FAR past this tolerance is not that race.
# It is two clocks that disagree — the CEST/UTC shape cassini-s7tw reported —
# and clamping THAT to zero renders a two-hour disagreement as the calmest,
# freshest-looking value the display has, which is worse than the negative
# number it replaced. Past the tolerance, None says "untrustworthy", the same
# word this module uses everywhere else a reading could not honestly be
# taken, rather than fabricating a confident duration off a comparison that
# already looks wrong.
_CLOCK_SKEW_TOLERANCE = timedelta(seconds=30)


def _since(observed: datetime, mark: datetime) -> timedelta | None:
    """`observed - mark`, floored at the known two-read race, honest past it.

    The ONE place this subtraction happens, so `elapsed`, `age` and
    `quiet_for` cannot drift into three different tolerances for the same
    race the way they drifted into four definitions of liveness before
    state.py existed.
    """
    diff = observed - mark
    if diff >= timedelta(0):
        return diff
    if diff >= -_CLOCK_SKEW_TOLERANCE:
        return timedelta(0)
    return None


class Reading(str, Enum):
    """A fact the poll may or may not have established, in THREE states.

    The epic this closes (cassini-n782) is one sentence long: nothing in the
    polling pipeline distinguished "I don't know" from "I checked and it's
    fine". A bool cannot carry that distinction, so every place that needed it
    invented a different substitute -- `error=null`, `cores == 0`, an empty
    string, a caught exception -- and each substitute read as "fine" on the
    path where it mattered.

    UNKNOWN is not a failure state and not a hedge. It is the honest answer
    when the reading itself could not be taken: a payload that carried no
    census header at all (a recorded capture, a truncated reply) genuinely
    does not say whether the box was whole, and answering YES there is the
    fabrication C1 forbids.
    """

    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class PollStatus:
    """ONE poll, and every fact that is about the POLL rather than about a run.

    Runs are reachable ONLY through `.runs`. That is the whole point of the
    type and it is not a style preference: `_parse` used to return
    `(when, observations)`, so every poll-level fact had nowhere to live and
    each one found a different smuggling route -- the daemon clock copied into
    every RunState, the census disagreement printed to stderr, the transport
    failure raised in one caller and silently absent from the other two,
    reachability re-derived from a /proc core count two modules away. Handing
    back `(status, runs)` would preserve exactly that: a caller may take the
    runs and drop the status, which is how `when` was lost in the first place.

    All four facts evaporate in the case every bug under cassini-n782 shares --
    ZERO runs -- where the only value type that existed (RunState) has no
    instances to carry anything.
    """

    reachable: Reading
    poll_complete: Reading
    container_census: int
    observed_at: DaemonTime
    runs: dict[str, RunState]

    @property
    def unhealthy_required(self) -> tuple[tuple[str, UnhealthyService], ...]:
        """Every declared service in trouble, across every run of this poll."""
        return tuple((key, svc) for key, run in self.runs.items() for svc in run.unhealthy_required)

    def is_live(self, wid: str, *, kind: labels.Kind | None = None) -> bool:
        """THE definition of "is this worktree's run happening right now".

        One predicate over one poll. Every consumer asks this one: the four
        definitions `state.py`'s docstring lists could not import each other,
        so they were kept in step by hand, and they were not. A kill used to
        OR a list of live siblings with this answer by hand
        (docs/architecture/runtime-state.md); a sibling it saw is a running
        supervisor or slice, which this already counts, and the poll taken
        after the kill is the newer fact.

        Running WORK or a running SUPERVISOR -- a sidecar or a network is
        workspace furniture, not a run (RunState.is_running). Deliberately NOT
        "any attributed container is running": `bin/salesagent-remote-run`
        sets ATTACH=1 from this answer and then SKIPS the rsync, so widening it
        would make the wrapper attach to a run with no supervisor to follow and
        grade code that was never synced. "Is anything of this run still
        occupying the box" is a DIFFERENT question, answered by
        Attribution.occupies_box, and clean-at-start and the reaper are the
        callers that want that one.

        A SEARCH, not a lookup, since the map became run-keyed: a worktree is
        busy while ANY of its runs is running. As a dict lookup this was
        answered by whichever of the worktree's runs happened to own the key,
        which is the same coarse-identity bug one layer down.

        `kind` narrows to full runs or to slices (cassini-0rz). It is
        answerable at all only because RunState.kind falls back to the mirror
        ROOT -- a compose container carries no cassini.kind, so a kind-scoped
        question would otherwise answer False for an orphaned full-run stack
        that is plainly running.
        """
        return any(r.wid == wid and r.is_running and (kind is None or r.kind is kind) for r in self.runs.values())


@dataclass(frozen=True, slots=True)
class UnhealthyService:
    """A declared service that is failing, and since when.

    `since` is the START of the current failing streak, read from the daemon's
    own `Health.Log` -- not measured here, because this process keeps no
    history and must not start. Docker caps that log at five entries, so once
    `FailingStreak` runs past it the true start has scrolled away: `exact` goes
    False and every renderer must say "at least", never a number it cannot
    justify. A duration is the whole point of the signal (30s unhealthy during
    startup is noise; 58m is a dead run), and an overstated one would be the
    same fabrication in a friendlier font.
    """

    service: str
    since_s: int | None = None
    exact: bool = True

    def as_dict(self) -> dict[str, Any]:
        """The --once payload shape, identical in top's and stats' JSON.

        Emitted by BOTH payloads on purpose: `unhealthy` (docker's raw verdict)
        already reached both, while `unhealthy_required` -- the roster-filtered
        signal that is the RUN's state rather than probe noise -- reached only
        the text renderers. A fact one surface has and another lacks is exactly
        the C2 violation this epic exists to end.
        """
        return {"service": self.service, "since_s": self.since_s, "exact": self.exact}


class Phase(str, Enum):
    """What a workspace is doing.

    BUILDING was documented here as unreachable — the window where the image is
    being built and no container exists yet — with the note that it "becomes
    observable once P5's supervisor exists for the whole run including its
    build". That has now happened, so it IS reachable: a running supervisor
    with no work containers yet. It covers the queue wait as well as the build,
    which from outside are the same observation.

    FAILED (cassini-kloa): every branch above tests for something RUNNING, so a
    supervisor that has exited with nothing left running fell through to IDLE
    by default — IDLE's own next paragraph says explicitly that is not what
    IDLE means. Reported live: a total provisioning failure (every container
    exit 255) and, separately, a run that provisioned cleanly and then died
    mid-suite — mechanically different, both read `phase: idle, orphaned:
    false` with nothing anywhere saying a run had ever existed here. FAILED is
    the honest default for "a run happened (a supervisor was observed) and it
    is now over, unsuccessfully" — never chosen from a specific exit code or
    container shape, only from RunState.exit_code being a KNOWN nonzero value,
    so it covers any future way a supervisor can die the same way it covers
    the two shapes already reported. A supervisor that exited 0 (or whose exit
    code this poll could not read) stays IDLE: that is not a fabricated
    "nothing happened" claim the way the original bug was, because
    `top._phase_cell` already tells a successfully-finished run apart from a
    genuinely-unused workspace by name ("finished (residue)" vs
    "idle (sidecar)") — a distinction made once cassini-qay.3, not reinvented
    here, and not a claim IDLE was ever asked to carry on its own.

    IDLE describes a WORKSPACE, not a run: a warm sidecar with nothing using it
    — OR the ordinary, successful end of a run, per the paragraph above. It has
    no clock, which is why `elapsed` is None there rather than zero.
    """

    BUILDING = "building"
    PROVISIONING = "provisioning"
    TESTING = "testing"
    FAILED = "failed"
    IDLE = "idle"


# The signals worth naming: the ones a cassini run actually dies of, and whose
# names say something a reader can act on. Anything else (a SIGHUP, a SIGSEGV in
# some tool) is left unnamed rather than guessed at -- a wrong signal name is
# worse than a bare integer, because a reader believes it.
_NAMED_SIGNALS = {9: "SIGKILL", 15: "SIGTERM"}


def decode_signal(exit_code: int) -> tuple[int, str] | None:
    """The signal number an exit code encodes and the arithmetic that shows
    it, or None when it encodes none. The three encodings are listed on
    `signal_death()` below; this is the one place that reads them."""
    if exit_code < 0:
        return -exit_code, str(exit_code)
    if 128 < exit_code <= 192:
        return exit_code - 128, f"128+{exit_code - 128}"
    if 192 < exit_code < 256:
        return 256 - exit_code, f"256-{256 - exit_code}"
    return None


def signal_name(exit_code: int) -> str | None:
    """The known signal named by this exit, without assigning a cause."""
    decoded = decode_signal(exit_code)
    return _NAMED_SIGNALS.get(decoded[0]) if decoded is not None else None


def signal_death(exit_code: int) -> str | None:
    """One sentence naming the signal an exit code encodes, or None when it
    encodes no signal this can name.

    Evidence, not a diagnosis. "The process was killed by signal 9" is what the
    integer actually says; WHY it was killed is a separate question this
    deliberately does not answer beyond naming the overwhelmingly common cause.

    THREE encodings, all reachable for the SAME kill, which is exactly why
    reading one of them by hand has never been a reasonable thing to ask of an
    operator:

        -9    `subprocess.run().returncode` for a directly-signalled child,
              recorded straight into `manifest.exit_code` by supervisor._tee_command
        137   128+9, docker's own convention for a signalled container
        247   256-9, what -9 becomes on the way through `sys.exit()` (or a shell
              script's own `exit -9`) -- and 247 is what the run in cassini-78ep's
              report actually showed

    A code that is none of these -- 0, 1, 2, 100 -- is not a signal death and
    gets None, so an ordinary failing run is untouched by this.
    """
    decoded = decode_signal(exit_code)
    if decoded is None:
        return None
    signal_number, arithmetic = decoded
    name = _NAMED_SIGNALS.get(signal_number)
    if name is None:
        return None
    # Only SIGKILL earns the OOM sentence. A SIGTERM is what an orderly stop
    # looks like (`cassini kill`, a reaper sweep, `docker stop`), and attaching
    # the kernel to it would be fabricating a cause.
    oom = " On a memory-starved box this is usually the kernel's OOM-killer." if signal_number == 9 else ""
    return (
        f"exit={exit_code} is a signal death ({arithmetic} = {name}): the process was killed rather "
        f"than exiting on its own.{oom}"
    )


class Ended(str, Enum):
    """How a finished run ended, from its exit and its own record (cassini-i8uj).

    `Phase.FAILED` comes from a known nonzero exit code, and an exit code
    cannot tell "the suite ran and some tests failed" from "the run broke":
    a run that executed 6513 tests and exited 1 read exactly like one whose
    stack never came up. The run's manifest can. The supervisor writes the
    number of tests that ran and any provisioning error into it
    (docs/architecture/runtime-state.md, "A finished run speaks for itself").

    A separate value rather than new phases, because `runs[].phase` is a
    contract the fleet's probe reads, and because this answers a different
    question: what the record says, not whether anything is running.

    KILLED: the observed exit names a signal (signal_name), even if some
    tests already executed. This names the ending, never the cause of the kill.
    TESTS_RAN: the record says tests executed, records no provisioning
    error, and the exit names no signal. A passed run reads this too.
    BROKE: the record names a provisioning error (which takes precedence),
    or says no test executed and the exit names no signal.
    Specific recorded errors take precedence as in `main.reconcile()`,
    which reads the same record for `cassini status`.
    UNKNOWN: the poll holds no record of this run, or the record does not say
    how many tests ran (a provisional record, or one written before the count
    existed), and the exit names no signal.

    The record carries no count of FAILED tests, so this cannot say how many
    failed; `cassini status` grades the suites from their reports.
    """

    TESTS_RAN = "tests_ran"
    KILLED = "killed"
    BROKE = "broke"
    UNKNOWN = "unknown"


# Compose services that mean "the stack is coming up", for a run that did not
# SAY. Matched as a PREFIX, because the real box runs `server-gw0` …
# `server-gw7` (fast-bdd-path instances) alongside `server` itself. An
# exact-match set drops those, and a full run that is booting would project
# IDLE — "nothing is happening" while a run comes up, the same class of
# disappearance as the cold-build window.
#
# THE FALLBACK, no longer the answer (cassini-os0). Every name here is
# salesagent's, so the tuple did to every other repo precisely what it exists to
# prevent: a second repo's stack matches none of it and its boot reads as an
# idle workspace. A repo now declares its own roster in its profile and it rides
# the supervisor's labels (labels.PROVISIONING), on the channel cassini-qay.6
# built for `required-services`.
#
# Kept rather than deleted, and salesagent's profile now declares these same
# seven names, so nothing about salesagent's display changes by the move. A run
# that declares nothing — every run created before the label existed, and every
# repo with no profile — must go on being read exactly as it was: absence of a
# declaration is not a statement that no service here means anything.
_PROVISIONING_PREFIXES = ("adcp-server", "server", "proxy", "tls-proxy", "creative-agent", "creative-pg", "postgres")

# How many distinct suites one run's banner channel is sized to carry.
#
# It is not a launch gate and never was: `cassini run` execs the repo's own
# command and the repo decides what runs. It is the arithmetic input to
# `state.BANNER_TAIL_LINES`, the `| tail -N` on the box-side poll -- so a run
# with MORE suites than this silently loses the oldest announcement lines, and
# a suite whose announcement fell off the tail reads as never-started.
#
# Was 7, sized against salesagent's seven tox envs, which is precisely the
# assumption that went stale: that repo declared an eighth (cassini-5lzl), and
# the fast-bdd path splits `bdd` into two, so nine is reachable on the repo
# this was measured against. 12 leaves real room rather than tracking the
# roster of the day -- and the roster is not cassini's to track, which is this
# whole ticket's point. Still a CAP: the poll rides every TUI frame, so an
# unbounded tail would trade a correctness bug for a payload one.
#
# Lives HERE rather than in state.py so `RunState.suites_may_be_truncated`
# below can read the same number state.py sizes the tail from. state.py
# imports model; model importing state would invert the dependency, and two
# copies of this number is how the first one went stale.
SUITES_OBSERVED_MAX = 12

# tox announces each env it enters: "bdd_inprocess: commands[0]> pytest ...".
# pytest run directly says nothing of the sort, so the second alternative reads
# the test path instead — `cassini test integration` runs `pytest tests/…`.
_SUITE_RE = re.compile(
    # Ours FIRST, because it is the only one that is a statement rather than an
    # inference. A slice runs pytest directly — no tox banner exists — and until
    # the first test path is printed there is nothing to read at all, which for
    # an 8-second slice is most of its life.
    r"\[cassini\] suite=(?P<suite>[a-z][a-z0-9_]*)"
    r"|(?:^|\s)(?P<suite2>[a-z][a-z0-9_]*): (?:commands|recreate|install)"
    r"|tests/(?P<suite3>[a-z][a-z0-9_]*)/"
)


# The SHELL spelling of the same vocabulary _SUITE_RE reads, and the ONLY one.
# The poll greps the box's logs for these lines so a chatty suite cannot scroll
# the announcement out of the 40-line tail (cassini-d7z) -- but that grep runs
# inside a string piped to the box, where it physically cannot import this
# module. state.py's own docstring opens by naming that exact shape as this
# epic's founding bug: "four hand-synchronised copies of a rule that physically
# cannot import each other, because two of them live inside strings piped into
# `ssh host python3 -`". So the ERE is DERIVED here and f-stringed in, rather
# than hand-written there a second time.
#
# A hand-written copy is not a hypothetical risk: the first draft of the d7z fix
# covered the tox alternative and omitted `[cassini] suite=` -- the one
# _SUITE_RE calls "a statement rather than an inference" -- so a chatty SLICE
# would have kept losing its suite while the tox-path test went green.
def live_supervisors(containers: tuple[Observation, ...] | list[Observation]) -> tuple[Observation, ...]:
    """The supervisors of these containers that are RUNNING RIGHT NOW.

    ONE definition, because the codebase already proved what happens without
    one: a codebase-wide scan for this epic found five separate re-derivations
    of "does this run have a live supervisor" inside the rendering module alone
    (top.py:176, 290, 349, 383, 386), and TWO of them were wrong rather than
    merely duplicated — they reached for `RunState.supervisor`, which returns
    the FIRST supervisor regardless of state, so a run whose first supervisor
    had exited beside a second running one read as having none and vanished
    from the dashboard.

    An EXITED supervisor cannot own a container that is running right now. That
    sentence is the whole rule, and it is the one `state._group` needs to decide
    which run owns a work container carrying no run id of its own.
    """
    return tuple(c for c in containers if c.is_supervisor and c.running)


SUITE_BANNER_ERE = (
    r"\[cassini\] suite=[a-z][a-z0-9_]*|(^|[[:space:]])[a-z][a-z0-9_]*: (commands|recreate|install|OK|FAIL|exit)"
)

# cassini-kka: under `tox -p -o` (the real invocation, run_all_tests_host.sh's
# own `tox -p -o`), envs run concurrently and their output genuinely
# interleaves — a suite that FINISHES while another is still running leaves
# its own last line as the most-recent _SUITE_RE match until the still-running
# suite next prints. Live-verified against tox 4.49.1: every completion line,
# whether the live per-env announcement ("unit: OK ✔ in 0.94 seconds",
# "fail: FAIL ✖ in 0.04 seconds") or the "commands[0]>"-style live exit line
# ("fail: exit 1 (0.01 seconds) ..."), or the final indented summary block
# ("  unit: OK (0.94=setup[..]+cmd[..] seconds)", "  fail: FAIL code 1 (...)"),
# starts with "<suite>: " followed by OK/FAIL/exit.
#
# `outcome`/`code` (cassini-v1l) are ADDITIVE named groups: `suite` keeps its
# name and position, so `RunState.suite`'s own `done_m.group("suite")` call
# is untouched by this. They exist so `RunState.suites` (below) can tell a
# FAILED suite from a PASSED one rather than merely a "done" one -- "exit"
# covers tox's live commands[0]> exit line, which reports a real exit code
# rather than the word OK/FAIL, so a suite is only PASSED there if that code
# is exactly "0".
_SUITE_DONE_RE = re.compile(r"(?:^|\s)(?P<suite>[a-z][a-z0-9_]*): (?P<outcome>OK|FAIL|exit)(?: (?P<code>\d+))?")

# The service that means work is actually running.
_WORK_SERVICE = "tests"


class SuiteStatus(str, Enum):
    """One suite's current state, as `RunState.suites` reports it.

    Tri-valued on purpose (design point 3, cassini-v1l): a table that could
    only say running/finished would discard the single most useful fact in
    a real run's log -- `unit: FAIL code 1` beside six `OK` lines. Collapsing
    FAILED into a generic "finished" would be the same information loss
    wearing a friendlier name.
    """

    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class SuiteProgress:
    """One entry in `RunState.suites`: a suite's name and its own state.

    Deliberately as plain as `UnhealthyService` above -- a name and a small
    enum, not a step further toward inventing a new rendering surface. The
    RENDERING of a table of these belongs entirely to top.py (design point
    5); this type only carries the fact.
    """

    name: str
    status: SuiteStatus

    def as_dict(self) -> dict[str, str]:
        """The --once payload shape, matching `UnhealthyService.as_dict`'s
        own convention: JSON never sees the Python enum, only its value."""
        return {"name": self.name, "status": self.status.value}


def _suite_outcome(outcome: str | None, code: str | None) -> SuiteStatus:
    """Classify one `_SUITE_DONE_RE` match into the tri-valued state above.

    `exit` alone is ambiguous -- tox's live commands[0]> line reports a real
    exit code, not the word OK/FAIL -- so it is only PASSED when that code is
    exactly "0"; every other case (a missing code, or a real failure) reads
    as the SAFER answer, FAILED, rather than silently defaulting to green.
    """
    if outcome == "OK":
        return SuiteStatus.PASSED
    if outcome == "exit" and code == "0":
        return SuiteStatus.PASSED
    if outcome in ("FAIL", "exit"):
        return SuiteStatus.FAILED
    return SuiteStatus.RUNNING


@dataclass(frozen=True, slots=True)
class DaemonTime:
    """'Now', according to the machine the containers are on.

    Holds the raw `client.info()` mapping. There is deliberately no way to hand
    it a datetime: if a caller could, the Mac's clock would eventually get
    subtracted from the box's and the skew would surface as a plausible-looking
    duration.
    """

    info: Mapping[str, Any]

    @property
    def value(self) -> datetime:
        parsed = parse_docker_time(str(self.info.get("SystemTime", "")))
        if parsed is None:
            raise ValueError(f"daemon reported no usable SystemTime: {self.info.get('SystemTime')!r}")
        return parsed


# A typed absence, never a well-typed lie (cassini-lzgr/AR-05). A caller that
# has no real daemon clock to report (the poll never reached the daemon at
# all) used to construct `DaemonTime(info={"SystemTime": ""})` at the call
# site -- a payload wearing the DAEMON-PAYLOAD type whose own `.value`
# raises `ValueError` the moment anything reads it, which is a landmine
# handed to whichever renderer touches it next rather than an honest,
# immediate signal that no reading was taken. This ONE named instance is the
# sanctioned way to say "there is no reading" without fabricating one;
# `tests/test_guards_one_status_derivation.py` enforces that nothing outside
# state.py (the real parser) and this one line constructs a `DaemonTime`.
UNKNOWN_DAEMON_TIME = DaemonTime(info={})


@dataclass(frozen=True, slots=True)
class Observation:
    """Everything one poll saw of ONE container.

    Holds the raw `inspect` payload. Nothing derived is stored, so nothing
    derived can be passed in — which is what the two previous designs got
    wrong. `Observation(running=True, started_at=<a dead run's value>)` has no
    parameter to smuggle that value through, because `started_at` is not a
    parameter at all.
    """

    attrs: Mapping[str, Any]

    @property
    def _state(self) -> Mapping[str, Any]:
        return self.attrs.get("State") or {}

    @property
    def _labels(self) -> Mapping[str, str]:
        return (self.attrs.get("Config") or {}).get("Labels") or {}

    @property
    def running(self) -> bool:
        return bool(self._state.get("Running"))

    @property
    def started_at(self) -> datetime | None:
        return parse_docker_time(self._state.get("StartedAt"))

    @property
    def exit_code(self) -> int | None:
        """None while running.

        Docker reports ExitCode 0 for a container that is still running AND for
        one that never started, so reading it without checking Running first
        turns "in progress" into "succeeded".
        """
        if self.running:
            return None
        return self._state.get("ExitCode")

    @property
    def compose_service(self) -> str:
        return str(self._labels.get(COMPOSE_SERVICE, ""))

    @property
    def cpu(self) -> str:
        """This container's CPU percentage, or "-" when unavailable.

        From `docker stats --no-stream` on the same poll. The column showed "-"
        permanently from the monitor rewrite until now, and a column that never
        has a value trains the reader to ignore the table.
        """
        return str(self.attrs.get("cassini.stats", {}).get("cpu") or "-")

    @property
    def mem(self) -> str:
        return str(self.attrs.get("cassini.stats", {}).get("mem") or "-")

    @property
    def finished_at(self) -> datetime | None:
        """When this container exited. None while it is still running."""
        return parse_docker_time(self._state.get("FinishedAt"))

    @property
    def health(self) -> str:
        """Docker's own verdict: healthy / unhealthy / starting, or "" for a
        container that declares no healthcheck. Absence is not failure."""
        return str((self._state.get("Health") or {}).get("Status") or "")

    @property
    def log_tail(self) -> tuple[str, ...]:
        """The last few lines this container printed, timestamped by the daemon."""
        return tuple(self.attrs.get("cassini.log") or ())

    @property
    def banner_tail(self) -> tuple[str, ...]:
        """Suite announcements, captured in their OWN channel (cassini-d7z).

        Deliberately NOT folded into `log_tail`: `last_output_at` reads that
        tail's LAST line to answer "is anything still happening", so an old
        banner appended there would date the run's last output to whenever its
        suite began, and `quiet_for` — a different signal, measuring silence —
        would silently regress. Fixing one signal by corrupting another is the
        trade this epic exists to stop making.
        """
        return tuple(self.attrs.get("cassini.banner") or ())

    @property
    def output_read(self) -> bool:
        """Whether the poll that produced this observation READ this
        container's output at all (cassini-n1g1).

        `log_tail` and `banner_tail` are both `()` either way, so they cannot
        answer it: "printed nothing" and "nobody looked" are different facts
        that collapse into the same empty tuple. The poll's output loops
        (daemon._POLL_SCRIPT) visit RUNNING containers only, so an exited
        supervisor is in the inspect rows with no output read for it, and
        `state._parse` records that as None rather than as an empty log.
        """
        return self.attrs.get("cassini.log") is not None or self.attrs.get("cassini.banner") is not None

    @property
    def record(self) -> manifest.Manifest | None:
        """This container's run's own record, as the poll read it off the box,
        or None when the poll holds none that provably belongs to it
        (cassini-i8uj, cassini-1hgf).

        daemon._POLL_SCRIPT reads a record only for an EXITED supervisor, from the
        workdir its label names. Parsed through `manifest.from_dict`, the one
        parser for that file, and kept only when the record's run id EQUALS
        this container's own run-id label. Stricter than
        `manifest.read_verified`, which lets a record with an empty run id
        through: a poll answers for every run on the box at once, and a record
        that names no run proves nothing about this one. A later run's record
        in the same slot is someone else's statement, never this run's.
        """
        raw = self.attrs.get("cassini.record")
        if not isinstance(raw, Mapping):
            return None
        got = manifest.from_dict(dict(raw))
        own = self.cassini.run_id
        if got is None or not own or got.run_id != own:
            return None
        return got

    @property
    def unhealthy_since(self) -> tuple[datetime | None, bool]:
        """When the CURRENT failing streak began, and whether that is exact.

        Read from the daemon's own `Health.Log`, never measured here — this
        module keeps no history and must not start (state.py's contract exists
        because a run orphaned by a kernel panic once resurrected as "78
        minutes of elapsed on a 53-minute-old boot").

        Docker caps that log at five entries. While the streak fits inside it
        the start is exact: `Log[len(Log) - FailingStreak].Start`. Past that the
        true beginning has scrolled away, so the oldest entry still held is a
        LOWER BOUND and the caller must say "at least". Overstating a duration
        would be the same fabrication this epic forbids, wearing a number.
        """
        health = self._state.get("Health") or {}
        log = list(health.get("Log") or [])
        streak = int(health.get("FailingStreak") or 0)
        if not log or streak <= 0:
            return None, True
        if streak <= len(log):
            return parse_docker_time(str(log[len(log) - streak].get("Start") or "")), True
        return parse_docker_time(str(log[0].get("Start") or "")), False

    @property
    def last_output_at(self) -> datetime | None:
        """When this container last printed anything.

        `docker logs --timestamps` stamps each line from the DAEMON's clock, so
        subtracting it from `observed_at` carries no skew — the same reason the
        run clock comes from `docker info` and not from this machine.
        """
        for line in reversed(self.log_tail):
            stamp = parse_docker_time(line.split(" ", 1)[0])
            if stamp is not None:
                return stamp
        return None

    @property
    def compose_workdir(self) -> str:
        """Where compose created this container, if it did. The ownership signal
        for the app's stack — it carries no label of ours."""
        return str(self._labels.get(COMPOSE_WORKDIR, ""))

    @property
    def short_id(self) -> str:
        """This container's own 12-char id — the one identity it always has,
        label or no label. Grouping's last resort when nothing else names it."""
        return str(self.attrs.get("Id", ""))

    @property
    def cassini(self) -> labels.Parsed:
        return labels.parse(dict(self._labels))

    @property
    def is_work(self) -> bool:
        return self.compose_service == _WORK_SERVICE or self.cassini.role is labels.Role.SLICE

    def is_provisioning(self, declared: tuple[str, ...] = ()) -> bool:
        """Whether this container means the stack is COMING UP.

        Takes the roster rather than owning one, and that is the whole of
        cassini-os0: which names mean "coming up" is a fact about the REPO, and
        a container cannot know it — `docker compose` made this one inside the
        run and it carries ten of compose's labels and none of ours. The run
        knows, because the declaration rides its supervisor
        (RunState.provisioning_services), so the caller passes it in.

        Empty means the run never said, and then this answers exactly what it
        answered before the label existed. A METHOD rather than a property for
        that argument; mypy's truthy-function check is what keeps a caller from
        writing `if c.is_provisioning:` and getting a permanent yes.
        """
        return any(self.compose_service.startswith(p) for p in (declared or _PROVISIONING_PREFIXES))

    def is_running_work(self) -> bool:
        """Running AND either work or a supervisor — the liveness predicate for
        a single container, so callers that hold containers rather than a
        RunState can ask it without rebuilding one."""
        return self.running and (self.is_work or self.is_supervisor)

    @property
    def is_supervisor(self) -> bool:
        """labels.Role.SUPERVISOR: "the first resource whose life EQUALS a run".

        That annotation is the fact this model was missing. is_work covers
        slices and the compose work service — the OLD run shape — so a
        supervisor-path run had no principal at all and read as not running.
        """
        return self.cassini.role is labels.Role.SUPERVISOR


@dataclass(frozen=True, slots=True)
class RunState:
    """One poll of one workspace. Two observed fields; everything derivable
    from them IS derived.

    A stored `phase` and a stored `elapsed` can disagree. Properties recomputed
    from the same observations cannot -- which is why `phase`, `elapsed` and
    `started_at` are not constructor parameters at all, and why a third field
    is a decision rather than a convenience.

    `superseded_by` is that third field, and it is here because it is the one
    fact about this run that its own containers cannot answer: whether ANOTHER
    run of the same worktree took its place. Answering it needs sibling runs,
    which a single RunState by construction cannot see -- so it is STATED by
    `state._group()` (which holds the whole poll) rather than derived here.
    Everything derived from containers stays derived; nothing that could be
    derived was promoted.
    """

    observed_at: DaemonTime
    containers: tuple[Observation, ...]
    # cassini-98i4: the run id of a LATER run of this same worktree and kind
    # whose supervisor started after this run's supervisor finished -- i.e.
    # the run that displaced this one, taking over its box directory and
    # (once it finishes) its manifest slot.
    #
    # None means "nothing in this poll shows this run being displaced", which
    # covers a healthy run, a corpse nobody replaced, and -- the case worth
    # naming -- a displacement whose displacer has already been reaped out of
    # `docker ps -a`. This signal is window-limited by construction: run ids
    # ride only on supervisors, so once the displacer's own container is gone
    # no poll can see the relationship. The DURABLE answer to "was my run
    # displaced" is `cassini status`, which reads the preserved manifest
    # (manifest.MANIFEST_DISPLACED_PREFIX) and needs no live container at all.
    #
    # Additive with a default, so every existing construction site -- and
    # every caller reading a RunState -- keeps working unchanged.
    superseded_by: str | None = None

    @classmethod
    def observe(
        cls,
        *,
        containers: tuple[Observation, ...],
        observed_at: DaemonTime,
        superseded_by: str | None = None,
    ) -> RunState:
        return cls(observed_at=observed_at, containers=containers, superseded_by=superseded_by)

    @property
    def _principal(self) -> Observation | None:
        """The container whose clock the run's own elapsed follows.

        Work beats provisioning: once tests are running, that is when the run
        started doing what it was asked to do. A sidecar's clock must never win
        — it can be hours old while the actual work started a minute ago, which
        is the stale-elapsed bug wearing different clothes.

        The SUPERVISOR is deliberately NOT a fallback here, though its life
        equals the run's: its clock includes the queue wait and the image build,
        and adopting it is what made the old reaper sweep live runs mid-suite.
        A run that has no work clock yet has `age` instead — a different
        question with a different name, rather than one number meaning two
        things depending on what happened to exist.
        """
        # A container with no clock cannot be the one whose clock the run
        # follows. Docker reports 0001-01-01 for created-but-not-yet-started,
        # and a poll landing in that window made the work container the
        # principal and then found it had nothing to offer — ELAPSED read `-`
        # beside STATE=testing for a run minutes old (cassini-03k.29).
        if self.phase not in (Phase.TESTING, Phase.PROVISIONING):
            return None
        running = [c for c in self.containers if c.running and c.started_at is not None]
        declared = self.provisioning_services
        for pick in (lambda c: c.is_work, lambda c: c.is_provisioning(declared)):
            for c in running:
                if pick(c):
                    return c
        return None

    @property
    def supervisor(self) -> Observation | None:
        """This run's supervisor container, if it has one.

        Its life EQUALS the run's (labels.Role.SUPERVISOR), so its absence while
        work is running is not cosmetic — it means nobody owns that work: the
        slot is unheld, the expiry unenforced, and nothing will write the
        manifest or record the exit code. That is precisely the leak the reaper
        exists for, and it was invisible in the display.
        """
        for c in self.containers:
            if c.is_supervisor:
                return c
        return None

    @property
    def supervisors(self) -> tuple[Observation, ...]:
        """EVERY supervisor for this worktree. There must be exactly one.

        find_supervisor returns a list and callers take [0], so two supervisors
        for one wid would be silently tolerated — over-admission of the same
        kind this epic keeps finding, just at the owner level instead of the
        slot level.
        """
        return live_supervisors(self.containers)

    @property
    def orphaned(self) -> bool:
        """Nobody owns something of this run that still exists on the box.

        NO LONGER kind-aware. It was, briefly, because ad-hoc slices had no
        supervisor by design and flagging them cried wolf on normal operation.
        Since cassini-zp4 unified the entry point, EVERY run is launched through
        lifecycle.launch and therefore has one — so the exemption became a lie
        that hid the very state the check exists to report.

        That exemption papered over the inconsistency instead of removing it,
        which is what the user said at the time and I did not act on until the
        display made it visible again.

        Extended by cassini-kloa (E2): DERIVED from the same supervisor fact as
        `phase`, never tracked separately — two dead runs were seen live
        reading `orphaned: false` simultaneously with `phase: idle`, which is
        exactly what two independently-computed facts about one poll do when
        nothing forces them to agree. Work running with no live supervisor was
        always the leak this caught (below); a FAILED run (Phase.FAILED's own
        condition: a supervisor that exited with a KNOWN nonzero code) whose
        OTHER containers still sit on the box — the crash this bug was filed
        over, containers exited but never reaped, quietly inflating
        `container_census` — is the same leak wearing a stopped clock instead of a running one,
        and reads orphaned now too.

        Two shapes deliberately do NOT: a lone exited supervisor with nothing
        beside it (there is nothing left to have lost its owner), and an
        ORDINARILY finished run (exit 0) whose stack has already stopped —
        proven wrong the naive way first: a first draft flagged EVERY exited
        supervisor with company, and `test_a_finished_run_is_counted_not_shown`
        (real containers) turned a passed run's own post-suite residue into
        `SUP: ORPHAN`, which is the exact "successful run reads as a finding"
        disease cassini-qay.3 already closed once. Ordinary residue is not a
        leak; a FAILED run's is, because nothing was ever going to tear it
        down — whatever should have crashed too.

        `sup.exit_code == 0`, not the bare falsy check `not sup.exit_code`
        (cassini-muhx). Both a real clean exit AND an unparseable one are
        falsy, and treating them alike let an unparseable code silently
        borrow the exit-0 exemption above — exonerating a run nobody actually
        confirmed finished cleanly. Only a KNOWN-clean exit may excuse a run
        from the leak check; an unknown one falls through to it, same as a
        known failure.
        """
        sup = self.supervisor
        working = any(c.running and c.is_work for c in self.containers)
        if working:
            return sup is None or not sup.running
        if sup is None or sup.running or sup.exit_code == 0:
            return False
        others = [c for c in self.containers if c is not sup]
        return bool(others)

    @property
    def is_running(self) -> bool:
        """Whether ANYTHING is running for this workspace.

        Deliberately not derived from `elapsed`, which was wrong in BOTH
        directions at once:

        - a supervisor run has no work container yet, so no clock, so a
          genuinely executing suite reported as dead;
        - a warm sidecar is a provisioning container that runs for hours with
          nothing using it, so it became the principal and gave an IDLE
          workspace a clock — making it look live.

        Counting only work and supervisor containers answers the actual
        question. A sidecar or a network is workspace furniture, not a run.
        """
        return any(c.is_running_work() for c in self.containers)

    @property
    def phase(self) -> Phase:
        if any(c.running and c.is_work for c in self.containers):
            return Phase.TESTING
        supervisors = live_supervisors(self.containers)
        sup = self.supervisor
        # A run can leave its Compose services alive when its supervisor
        # exits. They are residue, not evidence that preparation continues.
        # Require the current lifetime's actual exit: a created/paused
        # container, or FinishedAt from before its latest start, is no such
        # proof. Actual running work above still keeps the machine occupied.
        if not supervisors and sup is not None and not sup.running:
            finished, started = sup.finished_at, sup.started_at
            if finished is not None and (started is None or finished >= started):
                return Phase.FAILED if sup.exit_code else Phase.IDLE
        declared = self.provisioning_services
        if any(c.running and c.is_provisioning(declared) for c in self.containers):
            return Phase.PROVISIONING
        if supervisors:
            # The window this enum documented as unobservable. The supervisor is
            # up but work has not started: it may be queued for a slot or
            # building an image, and from outside those are indistinguishable
            # without reading its logs. BUILDING is honest for both.
            return Phase.BUILDING
        # Nothing is running. Every branch above tests for something that IS —
        # cassini-kloa's own mechanism note: that made this the unconditional
        # "none of the above" default, asserting IDLE (a WORKSPACE fact) about
        # a RUN that had simply ended. A supervisor was observed HERE means a
        # run genuinely happened for this identity (labels.build stamps every
        # run through lifecycle.launch with one — main.latest_of already reads
        # `supervisor is not None` the same way, as the one existing signal
        # that separates a real run from furniture). Whether it happened badly
        # is the one thing this poll can still say without guessing:
        # `exit_code`, read off the same supervisor, straight from the daemon.
        # A KNOWN nonzero code is FAILED — not tied to 255, not tied to "ran
        # out of containers", so it does not need a new branch for the next
        # death shape somebody reports; a code of 0, or none this poll could
        # read, stays IDLE rather than a fabricated failure claim.
        if sup is not None and sup.exit_code:
            return Phase.FAILED
        return Phase.IDLE

    @property
    def reached_work(self) -> Reading:
        """Whether a WORK container (the `tests` service, or a slice) was ever
        observed for this run, running or not — tri-state, never a bare bool
        (cassini-rm9s).

        Built to answer one question `Phase.FAILED` alone cannot: cassini-kloa
        (D3) reported two mechanically different deaths that both render
        identically otherwise — a total provisioning failure that never got
        past bringing the stack up, and a run that provisioned cleanly, went
        healthy, and then died before or during the suite. A work container
        having existed at all is a positive fact that only the second shape
        can produce.

        YES is unambiguous either way this property can see it: a work
        container present in THIS poll (running or not), OR `self.suites`
        naming one — the SAME merged, chronologically-sorted log/banner read
        `suite`/`suites` already use, sourced from every container's own
        `docker logs` output. That is what makes it durable rather than a
        second copy of the container-census check: the banner half of that
        merge greps a container's ENTIRE log, not a tail, and for a
        supervisor-anchored run (`RunState.supervisor`'s own docstring: "its
        life EQUALS the run's") the supervisor container -- and its log --
        outlives the WORK container's own teardown by design. cassini-rm9s
        was reported live for exactly this shape: seven suites ran and wrote
        reports, the work containers were reaped as part of the run's own
        cleanup, and the poll that followed saw only container absence where
        the supervisor's still-live log plainly said otherwise.

        That durability held only for a supervisor whose output the poll
        actually READ, and the poll reads output from RUNNING containers only
        (daemon._POLL_SCRIPT's loops use `docker ps -q`). cassini-n1g1: a run that
        executed 6513 tests to completion, its supervisor exited and its work
        containers removed, read NO -- and another read YES at 93% and NO
        minutes later, same run id. Nothing in that reply said a suite had
        NOT run; nobody had looked. The rm9s fixture above handed the model
        an exited supervisor's log, a shape the real poll never produced.

        NO therefore requires TWO things: a supervisor observed for this
        identity at all — the one persisting anchor a poll can trust an
        absence from — AND every such supervisor's output actually read in
        this poll (`Observation.output_read`). Then it confidently covers a
        run still early (provisioning/building, genuinely hasn't reached
        work YET) and a run whose read log shows it died before producing
        evidence, such as an image build failure (cassini-1ufy).

        YES also comes from the finished run's own record (cassini-1hgf): an
        exited supervisor's output is never read, but its manifest is, and a
        record saying tests executed is the positive evidence the removed
        work containers can no longer give.

        UNKNOWN is everything else that has no positive evidence: a run with
        NO supervisor at all — the "old" run shape
        (`RunState.is_supervisor`'s own docstring) — and a run whose
        supervisor's output this poll did not read and whose record names no
        executed tests. "No suite named in output nobody read" genuinely
        could mean anything, and answering NO would be exactly the
        fabrication this property exists to refuse.
        """
        if any(c.is_work for c in self.containers) or self.suites:
            return Reading.YES
        # cassini-1hgf: the run's own record saying tests executed is the
        # positive evidence that outlives both the work containers and the
        # supervisor's unread log. No NO comes from the record: "executed 0"
        # says no test ran, not that no work container ever started (a slice
        # whose pytest collected nothing ran one).
        executed = self.executed
        if executed is not None and executed > 0:
            return Reading.YES
        sups = [c for c in self.containers if c.is_supervisor]
        if not sups or not all(c.output_read for c in sups):
            return Reading.UNKNOWN
        return Reading.NO

    @property
    def record(self) -> manifest.Manifest | None:
        """The finished run's own record, from its exited supervisor
        (Observation.record). None while the supervisor runs, or when the poll
        holds no record that names this run."""
        sup = self.supervisor
        if sup is None or sup.running:
            return None
        return sup.record

    @property
    def executed(self) -> int | None:
        """How many tests the finished run's record says executed, or None when
        no record says (never 0 for "not known")."""
        rec = self.record
        return rec.executed if rec is not None else None

    @property
    def ended(self) -> Ended | None:
        """How the finished run ended, from its exit and record (Ended's docstring).

        None when there is no finished run to describe: no supervisor, or one
        still running. An exited supervisor always gets an answer. Its exit
        can name a signal even when the poll holds no record of this run.
        """
        sup = self.supervisor
        if sup is None or sup.running:
            return None
        rec = sup.record
        if rec is not None and rec.provisioning_error:
            return Ended.BROKE
        code = self.exit_code
        if code is not None and signal_name(code) is not None:
            return Ended.KILLED
        if rec is None:
            return Ended.UNKNOWN
        if rec.executed is None:
            return Ended.UNKNOWN
        if rec.executed == 0:
            return Ended.BROKE
        return Ended.TESTS_RAN

    @property
    def started_at(self) -> datetime | None:
        p = self._principal
        return p.started_at if p else None

    @property
    def elapsed(self) -> timedelta | None:
        """None when there is no run to measure — an idle workspace has no clock.

        Both operands come from the daemon, not from this machine, so this
        carries no MAC-vs-box skew. It is not immune to the daemon's OWN
        two-read gap between `observed_at` and this container's own
        StartedAt (`_since`'s docstring) — routed through `_since` below,
        which floors that gap to zero and returns None rather than a
        fabricated duration once the disagreement is too large to be the
        read-ordering race.
        """
        started = self.started_at
        if started is None:
            return None
        return _since(self.observed_at.value, started)

    @property
    def workdir(self) -> str | None:
        """Where this run actually ran, if it says.

        Slices and full runs live under different roots, and a reader that
        rebuilt the path from the wid got a stale answer from the other root —
        `cassini status` after `cassini test` reported a full run from hours
        earlier, with nothing marking the difference (cassini-03k.37).

        None for runs that predate the label, which exist on the box right now.
        A guessed path is what produced the wrong answer in the first place.
        """
        for c in self.containers:
            if c.cassini.workdir:
                return c.cassini.workdir
        return None

    @property
    def by(self) -> str | None:
        """Who launched this run, if it says. None rather than a guess — this
        parses containers older versions created, and putting a wrong name next
        to someone else's run is worse than an empty column."""
        for c in self.containers:
            if c.cassini.by:
                return c.cassini.by
        return None

    @property
    def finished_at(self) -> datetime | None:
        """When the run ended, from the supervisor — whose life equals it."""
        sup = self.supervisor
        return sup.finished_at if sup else None

    @property
    def duration(self) -> timedelta | None:
        """How long the run took, end to end. None while it is still going."""
        sup = self.supervisor
        if sup is None or sup.running:
            return None
        started, ended = sup.started_at, sup.finished_at
        if started is None or ended is None:
            return None
        return ended - started

    @property
    def exit_code(self) -> int | None:
        """What the run exited with, from the supervisor. None while running."""
        sup = self.supervisor
        return sup.exit_code if sup else None

    @property
    def unhealthy(self) -> tuple[str, ...]:
        """Services in this run whose healthcheck is FAILING, by name.

        Ten containers up, a server that died at import, proxies unhealthy
        downstream of it, and the run reading `testing`: a non-run that looks
        like a result (cassini-03k.33). Docker knew the whole time — compose
        declares the checks and the status rides the same inspect.

        `starting` is excluded on purpose: it is the grace period, and a display
        that goes red for the first minute of every run is an alarm nobody
        reads.
        """
        named = set()
        for c in self.containers:
            if c.running and c.health == "unhealthy":
                role = c.cassini.role.value if c.cassini.role else ""
                named.add(c.compose_service or role or "?")
        return tuple(sorted(named))

    @property
    def required_services(self) -> tuple[str, ...]:
        """Which of this run's services the REPO said it depends on.

        Empty when nobody said — which is a different answer from "nothing
        matters", and readers must treat it as the former. Every run that
        predates cassini-qay.6 is in that state, and so is every repo whose
        profile declares none.

        Read off the run's own containers, like every other per-run fact here.
        In practice it is the supervisor that carries it: it is the only
        container in a run cassini creates, and the services it NAMES are made
        by `docker compose` inside the run and carry none of our labels.
        """
        for c in self.containers:
            if c.cassini.required_services:
                return c.cassini.required_services
        return ()

    @property
    def provisioning_services(self) -> tuple[str, ...]:
        """Which of this run's services the REPO said mean it is COMING UP.

        A SECOND roster, not a second reading of the one above, because the two
        questions have opposite failure modes. `required_services` is narrow on
        purpose: a name wrongly in it turns a busy sidecar's aggressive probe
        into an alarm on a passing run (cassini-qay.6). This one wants to be
        wide: a name missing from it makes a booting run DISAPPEAR — three
        running containers displayed as `idle (sidecar)`, which is what every
        repo but salesagent got from `_PROVISIONING_PREFIXES` (cassini-os0).
        salesagent's own two answers differ, which is the proof they are not one
        list: `creative-pg` and `postgres` are deliberately not required, and a
        database coming up is exactly what coming up looks like.

        Empty when nobody said, and readers must then fall back to
        `_PROVISIONING_PREFIXES` rather than conclude that nothing here is
        provisioning. Read off the run's own containers — in practice the
        supervisor, for the reason `required_services` gives.
        """
        for c in self.containers:
            if c.cassini.provisioning_services:
                return c.cassini.provisioning_services
        return ()

    @property
    def idle_timeout_minutes(self) -> int | None:
        """How long the machine may stay idle after this run, in minutes, as
        its project's profile set it (labels.IDLE_TIMEOUT, cassini-2i57.62).

        None when nobody said: the fleet then times the machine by its
        pool's own timeout. Read off the supervisor, the one container of
        the run cassini labels and the one whose corpse outlives it."""
        sup = self.supervisor
        return sup.cassini.idle_timeout_minutes if sup is not None else None

    @property
    def billing_project(self) -> str | None:
        return self.supervisor.cassini.project if self.supervisor is not None else None

    @property
    def billing_started_at(self) -> datetime | None:
        """The supervisor's whole run lifetime, including finished runs.

        `started_at` retains its existing work/provisioning elapsed meaning.
        """
        return self.supervisor.started_at if self.supervisor is not None else None

    @property
    def billing_initiator(self) -> str | None:
        return self.supervisor.cassini.initiator if self.supervisor is not None else None

    @property
    def billing_identity(self) -> str | None:
        return self.supervisor.cassini.canonical_identity if self.supervisor is not None else None

    @property
    def unhealthy_required(self) -> tuple[UnhealthyService, ...]:
        """The failing services that are the RUN's state, rather than noise.

        `unhealthy` answers "which containers is docker unhappy with"; this
        answers "is the run in trouble", and they are not the same question. A
        container healthcheck reports whether one process is responsive right
        now — a busy sidecar under load, or one with an aggressive probe, fails
        it while the run it sits beside is perfectly fine. Twice in one day a
        PASSING run was displayed as `⚠ UNHEALTHY …` for that reason
        (cassini-qay.6), and an alarm that fires on healthy work trains the
        reader to ignore alarms.

        A DECLARED service failing is the opposite: the app server dying at
        import takes the proxies with it and the suite grades thousands of
        tests against nothing, which cost ~50 minutes to diagnose because
        nothing named the container. That stays loud.

        When the run declared NOTHING, this is `unhealthy` unchanged. Absence
        of a declaration is not a statement that nothing matters — the same
        rule top._worth_a_row already applies to an unreadable age, and the
        alternative would silence every repo that has not yet been told about
        the field.

        PREFIX-matched, for the reason _PROVISIONING_PREFIXES is: the box runs
        `server-gw0` … `server-gw7` beside `server`, and an exact-match set
        would quietly call every fast-bdd-path instance ancillary.
        """
        declared = self.required_services
        names = self.unhealthy
        if declared:
            names = tuple(s for s in names if any(s.startswith(d) for d in declared))
        # The roster filtering above is unchanged, byte for byte — it is
        # correct and cassini-qay.6 argued it. What is new is the DURATION
        # beside each name, which is the half of cassini-34z4 that a bare
        # health bit cannot carry: 30s unhealthy during startup is noise, 58m
        # is a dead run, and the two rendered identically for 54 minutes while
        # every server-dependent scenario graded against a dead process.
        out: list[UnhealthyService] = []
        for name in names:
            since, exact = None, True
            for c in self.containers:
                if c.compose_service == name:
                    since, exact = c.unhealthy_since
                    break
            secs = None
            if since is not None:
                with contextlib.suppress(ValueError):
                    diff = _since(self.observed_at.value, since)
                    if diff is not None:
                        secs = int(diff.total_seconds())
            out.append(UnhealthyService(service=name, since_s=secs, exact=exact))
        return tuple(out)

    @property
    def _suite_lines(self) -> tuple[str, ...]:
        """The 40-line tail AND the banner channel, merged CHRONOLOGICALLY.

        Shared by `suite` (below) and `suites` (cassini-v1l) so there is
        exactly ONE merge, not a second copy that could scramble the order
        or disagree about content -- the same C2 shape this epic keeps
        finding elsewhere, just one property short of it here until now.

        The tail is a window, and a chatty suite scrolls the announcement out
        of it -- 13 straight dot-only lines behind one bdd file, observed live
        (cassini-d7z). The poll therefore greps the whole log for the
        announcement separately, and that capture is worthless unless a
        reader actually looks at it.

        Sorted on the daemon's own RFC3339 prefix, which both channels carry
        (`docker logs --timestamps`), because cassini-kka's disqualification
        rule is about RECENCY: a suite whose completion line has been seen
        more recently than its activity line is no longer the one running.
        Concatenating the channels instead of merging them would scramble that
        order and resurrect a finished suite.
        """
        return tuple(
            sorted(
                [ln for c in self.containers for ln in (*c.log_tail, *c.banner_tail)],
                key=lambda ln: ln.split(" ", 1)[0],
            )
        )

    @property
    def suite(self) -> str | None:
        """The suite running RIGHT NOW, read from the run's own output.

        STATE said `testing` for the whole of a multi-suite run — unit through
        integration through bdd_e2e, each of them minutes long — so the column
        stopped carrying information the moment it started mattering
        (cassini-03k.30). The old sa-top read it from the log and that was lost
        in the rewrite, not improved on.

        Read from the SUPERVISOR's output rather than by re-deriving it: the
        supervisor runs the command, so its stdout is the run's stdout, and
        tox announces every env it enters.

        Under `tox -p` (parallel suites), envs genuinely run concurrently and
        their output interleaves — a suite that finishes while another keeps
        going leaves its own last line as the most-recent match until the
        still-running suite next prints (cassini-kka). A suite whose own
        completion line (_SUITE_DONE_RE) has been seen more recently than a
        given activity match is disqualified — it is no longer the one
        running, even though it is the most recent NAME the log happens to
        mention. If every candidate the tail can name has already finished,
        the honest answer is None (unknown), not a guess.
        """
        # `_suite_lines` is the merge; the reverse scan and disqualification
        # below are THIS property's own -- a structural guard
        # (tests/test_guards_suite_completion_disqualification.py) pins that
        # shape to this function body specifically, so it stays here rather
        # than moving into the shared property too.
        done: set[str] = set()
        for line in reversed(self._suite_lines):
            done_m = _SUITE_DONE_RE.search(line)
            if done_m:
                done.add(done_m.group("suite"))
                continue
            m = _SUITE_RE.search(line)
            if m:
                suite = m.group("suite") or m.group("suite2") or m.group("suite3")
                if suite not in done:
                    return suite
        return None

    @property
    def suites(self) -> tuple[SuiteProgress, ...]:
        """EVERY suite this run's output has named, in the order each first
        announced itself, each carrying its OWN current state.

        `suite` (above) answers "which ONE is running right now" and
        deliberately discards everything else -- correct for that question,
        but under `tox -p` several suites genuinely run at once and a single
        field cannot represent that (cassini-v1l). This is `RunState`'s own
        existing convention (`supervisors` beside `supervisor`, `unhealthy`
        beside `unhealthy_required`) applied to the one property that never
        got it: the plural exists so the singular cannot silently hide the
        rest.

        Built over the SAME merged, chronologically-sorted lines `suite`
        reads (`_suite_lines`) -- one merge, not a second copy that could
        disagree with it about ordering or content. Unlike `suite`, this
        needs a stable FIRST-SEEN order (a forward pass), not a
        most-recent-first scan -- so it is a second pass over the same list,
        not a reinterpretation of `suite`'s own reverse scan.

        A suite's LAST-seen completion line wins its final status (a real run
        prints the same completion twice -- inline, then again in tox's
        indented summary block -- and both agree, but a forward overwrite is
        simplest and correct either way). Absent any completion line, a named
        suite reads RUNNING; that is the honest default, not a guess.

        Degrades to a single entry for a slice: a slice prints one `[cassini]
        suite=<name>` line and no tox banner at all, and `_SUITE_RE`'s first
        alternative already matches it -- there is nothing else here to add.
        """
        order: list[str] = []
        seen: set[str] = set()
        status: dict[str, SuiteStatus] = {}
        for line in self._suite_lines:
            done_m = _SUITE_DONE_RE.search(line)
            if done_m:
                name = done_m.group("suite")
                if name not in seen:
                    order.append(name)
                    seen.add(name)
                status[name] = _suite_outcome(done_m.group("outcome"), done_m.group("code"))
                continue
            m = _SUITE_RE.search(line)
            if m:
                name = m.group("suite") or m.group("suite2") or m.group("suite3")
                if name not in seen:
                    order.append(name)
                    seen.add(name)
                status.setdefault(name, SuiteStatus.RUNNING)
        return tuple(SuiteProgress(name=name, status=status.get(name, SuiteStatus.RUNNING)) for name in order)

    @property
    def suites_may_be_truncated(self) -> bool:
        """Whether `suites` above may be an INCOMPLETE list of what this run
        actually named.

        The banner channel is a fixed `| tail -N` on the box (state.
        BANNER_TAIL_LINES, sized from SUITES_OBSERVED_MAX). A run with more
        suites than that budget silently loses its oldest announcement lines,
        and a suite whose announcement fell off the tail is indistinguishable
        from one that never started -- absence of evidence read as evidence of
        absence, which is the disease this module keeps finding.

        The cap itself is now generous rather than sized to one repo's roster
        of the day, so this is a backstop, not a routine condition. It exists
        because a cap that can be exceeded and cannot be DETECTED is the same
        silent-drop shape whatever the number is: a reader given a suite table
        deserves to know when the table might not be the whole of it
        (cassini-5lzl).

        `>=`, not `>`: at exactly the cap the tail is full, so there is no way
        to tell from here whether anything fell off the front. "May be" is the
        honest word and the property is named for it.
        """
        return len(self.suites) >= SUITES_OBSERVED_MAX

    @property
    def quiet_for(self) -> timedelta | None:
        """How long since the run last printed anything. None if it never has.

        `elapsed` alone cannot tell a healthy run from a wedged one — it counts
        identically for both, which is what made a 35-minute row unreadable
        (cassini-1g7). Output is the difference: a run mid-suite prints
        constantly, and a run that has printed nothing for ten minutes is either
        stuck or waiting on something nobody is watching.

        Never a fabricated non-negative number. `observed_at` (docker info's
        SystemTime) is sampled after `docker inspect` but still BEFORE `docker
        logs --timestamps`, further down daemon._POLL_SCRIPT's one round trip; each
        container's own log line — also stamped by the daemon's clock, so this
        is not cross-machine skew by itself — is read moments LATER in that
        same script. A container that prints between those two reads gets a
        `last_output_at` newer than the "now" this run was even measured
        against, and the raw subtraction goes negative by a few hundred
        milliseconds at most — `_since` floors exactly that gap to zero,
        because a run cannot honestly be quiet for less than no time.

        A negative FAR past that gap is a different fact, not the same one at
        larger scale: the two clocks disagree outright (cassini-s7tw, a box
        whose daemon read ~2 hours ahead of true UTC — the CEST/UTC delta —
        reported `quiet: -1h59m`). Floor-to-zero used to answer BOTH shapes
        the same way, and `format_elapsed`'s divmod on the smaller of the two
        renders a real duration either way — so the one case genuinely worth
        an alarm read as the calmest, freshest-looking value the column has,
        since `quiet > TOO_QUIET` is False for zero same as for any other
        non-positive number. `_since` answers them differently: still zero
        for the read-ordering gap, None ("untrustworthy") once a disagreement
        this large is the only explanation left.
        """
        stamps = [c.last_output_at for c in self.containers if c.running]
        seen = [t for t in stamps if t is not None]
        if not seen:
            return None
        return _since(self.observed_at.value, max(seen))

    @property
    def age(self) -> timedelta | None:
        """How long this RUN has existed — queue wait and image build included.

        Distinct from `elapsed`, which is the WORK clock and is None until work
        starts. Both are real questions and they have different answers; the bug
        that cost this project a day was one number silently answering whichever
        one a caller happened to mean.

        Measured from the supervisor, whose life equals the run's by definition.
        Subject to the same two-read gap `_since` guards for `elapsed` and
        `quiet_for` — routed through the same `_since` call below, not a
        separate unguarded comparison.
        """
        sup = self.supervisor
        started = sup.started_at if sup else self.started_at
        if started is None:
            return None
        return _since(self.observed_at.value, started)

    @property
    def cpu(self) -> str:
        """What this whole run is costing the box, as one number.

        A run is several containers — supervisor, sidecars, the slice — and the
        table has one row per run, so the percentages add. The reader's question
        is "which run is eating the machine", not "which container".

        "-" when nothing sampled: `docker stats` races container exit, and a
        monitor that loses the row because it lost a number is worse than one
        that shows a dash.
        """
        vals = [_percent(c.cpu) for c in self.containers if c.running]
        got = [v for v in vals if v is not None]
        return f"{sum(got):.1f}%" if got else "-"

    @property
    def mem(self) -> str:
        """Resident memory across the run, summed the same way as `cpu`.

        `docker stats` reports "USED / LIMIT"; the limit is the box's and is the
        same on every line, so summing it would be meaningless. Only the used
        side adds.
        """
        vals = [_bytes(c.mem.split("/")[0]) for c in self.containers if c.running]
        got = [v for v in vals if v is not None]
        if not got:
            return "-"
        total = sum(got)
        gib = total / (1024**3)
        return f"{gib:.1f}GiB" if gib >= 1 else f"{total / (1024**2):.0f}MiB"

    @property
    def wid(self) -> str | None:
        for c in self.containers:
            if c.cassini.wid:
                return c.cassini.wid
        # An old-path run has no label of ours at all — its only identity is the
        # run directory compose was started in. Without this fallback such a run
        # has no wid, and `is_live(wid)` (a search over wids since the map became
        # run-keyed) answers "not live" for a run that is plainly running.
        for c in self.containers:
            wid = wid_from_workdir(c.compose_workdir)
            if wid is not None:
                return wid
        return None

    @property
    def worktree(self) -> str | None:
        for c in self.containers:
            if c.cassini.worktree:
                return c.cassini.worktree
        return None

    @property
    def branch(self) -> str | None:
        """Only a run-scoped container can answer this.

        A warm sidecar carries no branch by construction (labels.build refuses
        it), so this cannot accidentally report the branch a sidecar was first
        created under.
        """
        for c in self.containers:
            if c.cassini.branch:
                return c.cassini.branch
        return None

    @property
    def run_id(self) -> str | None:
        for c in self.containers:
            if c.cassini.run_id:
                return c.cassini.run_id
        return None

    @property
    def kind(self) -> labels.Kind | None:
        """A full run or an ad-hoc slice, read rather than inferred.

        sa-top guesses this today from the presence of a `sa-run.meta` start,
        and misreads a worktree carrying a stale meta from an old crash.
        """
        for c in self.containers:
            if c.cassini.kind:
                return c.cassini.kind
        # Falling back to the ROOT, because a container attributed by workdir
        # carries no cassini.kind at all — compose never wrote one. Without this
        # a kind-scoped question ("is a full RUN live for this worktree?")
        # answers False for an orphaned full-run stack that is plainly up, which
        # is the same hole `wid`'s own compose fallback exists to close
        # (cassini-fudf / cassini-0rz).
        for c in self.containers:
            k = kind_from_workdir(c.compose_workdir)
            if k is not None:
                return k
        return None


# How many characters of a run id a screen shows. A run id is uuid4().hex (32
# characters), and the live view cannot spare 32 columns beside the branch. The
# shown form stays a KEY because RunKey resolves it by prefix, not because this
# number is large enough to be unique: a prefix two runs share is refused.
RUN_KEY_SHOWN = 8


class AmbiguousRunKey(ValueError):
    """A run key whose run id prefix names more than one run.

    A ValueError so a caller that refuses bad input already refuses this. It
    carries every candidate, because "be more specific" is useless advice to a
    caller who cannot see what the prefix collided with.
    """

    def __init__(self, key: RunKey, candidates: list[str]) -> None:
        self.key = key
        self.candidates = sorted(candidates)
        super().__init__(
            f"{key} names {len(self.candidates)} runs of {key.wid}: {', '.join(self.candidates)}; "
            f"give more of the run id"
        )


@dataclass(frozen=True)
class RunKey:
    """Which run: a worktree id, and the run id (or a prefix of it) within it.

    cassini-c7vj. This identity used to be a string assembled and split by hand:
    `top` rendered `wid:` plus eight characters of the run id, and every command
    that accepted it compared the pasted half with `==` against the full id. The
    string a screen told the caller to paste therefore never resolved, and
    `cassini status` reported the newest run under "SUBJECT CHANGED" about the
    very run the caller had named. A display string must round-trip as an
    identity (docs/architecture/results-and-identity.md), so the screen renders
    this type and every command resolves this type, and neither spells it.

    `run_id` is None for a bare wid, which names a worktree, not a run.
    """

    wid: str
    run_id: str | None = None

    @classmethod
    def parse(cls, text: str) -> RunKey:
        """`wid`, or `wid:run_id` with a full run id or any prefix of one."""
        wid, sep, run_id = text.partition(":")
        return cls(wid, run_id or None) if sep else cls(text)

    def __str__(self) -> str:
        """The full form: the text the poll keys a run by, and what parse() reads back."""
        return f"{self.wid}:{self.run_id}" if self.run_id else self.wid

    @property
    def shown(self) -> str:
        """What a screen renders. parse() reads it back, and resolve() finds the run."""
        return f"{self.wid}:{self.run_id[:RUN_KEY_SHOWN]}" if self.run_id else self.wid

    def container_name(self, role: str) -> str:
        """The name cassini gives the `role` container it creates for this run:
        `<wid>-<role>-` and the run id's shown prefix, so `docker ps` reads the
        way the screen does (cassini-qgcg).

        A NAME, never read back as an identity: a container is found by its
        labels (cassini-fudf), and `follow --container` takes an exact name.
        """
        return f"{self.wid}-{role}-{(self.run_id or '')[:RUN_KEY_SHOWN]}"

    def names(self, wid: str | None, run_id: str | None) -> bool:
        """True when this key names the run `wid`/`run_id`: same worktree, and
        this key's run id is that run id or a prefix of it. A bare-wid key names
        no particular run, so it names none here."""
        return bool(self.run_id and run_id and wid == self.wid and run_id.startswith(self.run_id))

    def resolve(self, runs: Mapping[str, RunState]) -> RunState | None:
        """The one run in `runs` this key names, or None when it names none.

        Raises AmbiguousRunKey when the prefix names two runs, rather than
        picking one: a guess here is the confident wrong answer this type exists
        to remove.
        """
        named = {run.run_id: run for run in runs.values() if self.names(run.wid, run.run_id)}
        if len(named) > 1:
            raise AmbiguousRunKey(self, [rid for rid in named if rid])
        return next(iter(named.values()), None)

    def completed(self, runs: Mapping[str, RunState]) -> RunKey:
        """This key with the full run id of the run it names in `runs`, or this
        key unchanged when `runs` holds no such run (it may have been reaped, or
        never existed). Raises AmbiguousRunKey as resolve() does."""
        run = self.resolve(runs)
        return RunKey(self.wid, run.run_id) if run is not None else self


_UNITS = {"b": 1, "kib": 1024, "mib": 1024**2, "gib": 1024**3, "tib": 1024**4, "kb": 1000, "mb": 1000**2, "gb": 1000**3}


def _percent(raw: str) -> float | None:
    """`docker stats` CPU, e.g. "180.25%". None when it is the "-" placeholder."""
    try:
        return float(raw.strip().rstrip("%"))
    except ValueError:
        return None


def _bytes(raw: str) -> float | None:
    """`docker stats` memory, e.g. "2.5GiB". None when unparseable.

    Returns None rather than 0 for a value it does not understand: 0 would sum
    silently into a total that looks measured and is not.
    """
    text = raw.strip().lower()
    for suffix, scale in sorted(_UNITS.items(), key=lambda kv: -len(kv[0])):
        if text.endswith(suffix):
            try:
                return float(text[: -len(suffix)]) * scale
            except ValueError:
                return None
    return None
