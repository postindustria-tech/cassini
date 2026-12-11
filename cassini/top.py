"""Live monitor for cassini runs on the box.

## What changed, and why the old shape was the bug

This file used to embed a 190-line Python collector as a string (`PROBE_SRC`)
and pipe it into `ssh host python3 -`. That string could not be linted, tested,
imported or shared — and it is the direct reason "is this run live?" came to
have four hand-synchronised definitions: the copies physically could not import
each other. `top.py`'s own comment admitted it "mirrors" the box-side reaper's
rule.

Run state now comes from `state.list_runs()`, which asks Docker. The probe is
gone. What remains is the part Docker genuinely cannot answer.

## The line between what Docker knows and what the host knows

Docker knows about containers: which exist, which are running, when each
started, what labels each carries. That is all of run state, and it is now read
through one function that every consumer shares.

Docker does NOT know the host's load average, memory pressure or PSI. Those are
facts about the machine, not about any container, and `/proc` is their
legitimate source — the same way `results.py` legitimately reads a finished
run's artefacts. So one small remote read remains, and it is small on purpose:
three files, no logic, nothing to drift from anything.

Nor does Docker know a container whose daemon died and left it running: no
shim, no record that says it runs. Its cgroup is a fact about the machine too,
so the same read lists the identity's container cgroups and shims
(`_UNMANAGED_PROBE`, cassini-tjzo), as raw facts for Python to decide on.

## Rendering

`rich` owns the table. The previous version did its own column arithmetic and
had to compensate for embedded ANSI escapes by hand
(`suite_pad = 20 + len(D) + len(R)`), which is the width-arithmetic bug class
§3 of the design doc calls out. A renderer that has to be told how wide a
colour code is will eventually be told wrong.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from rich.console import Console
from rich.table import Table
from rich.text import Text

from cassini import daemon, labels, model, reaper, runtime, state
from cassini.model import Phase, RunState

# Sort floor for a run with no clock yet. Runs of one worktree are ordered
# oldest-first so a restart appears BELOW the run it replaced, in the order they
# happened.
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# Containers no Docker daemon manages (cassini-tjzo). Rootless dockerd's unit
# holds dockerd, containerd and one containerd shim per container; each
# container's processes sit beside it, in a transient unit of the identity's
# user manager, docker-<id>.scope. When the daemon dies, systemd kills its unit
# and the shims with it, and the scopes run on with no daemon, holding their
# memory, while Docker's record says not running or is gone (42.6 GB on
# worker-a-vm, 2026-11-22). Neither `docker ps` nor `ps -u <identity>` shows
# them: they run as the identity's subordinate uids.
#
# Raw facts only, and the decision is `parse_unmanaged`'s: every scope of this
# identity's user manager with its process count, over every cgroup in its
# subtree (a container running its own init or dockerd keeps its processes in
# cgroups of its own, levels down), and its memory, read from inside the slice
# so the paths stay short; and the container id of every shim this identity
# runs. The shims are listed before the cgroups and again after them: a shim
# exists before runc makes its scope and outlives its last process, so a
# container that starts or stops during the read is in one listing or the
# other. Each listing says `shims=ok <lines>` only when pgrep answered (exit 0,
# or 1 for no match); a pgrep that is missing or refuses its flags says
# nothing, and a listing whose lines do not each carry an id is unreadable too,
# so no shim set is ever read as empty when it was not read at all.
# `cgroups=yes` says the tree was there to read. The fixed runtime probe resolves the remote login uid,
# the same identity the socket probe uses. pgrep and /sys
# only: no docker call, so no second reader of the daemon.
_UNMANAGED_MARKER = "---UNMANAGED---"

_SHIMS_OK = re.compile(r"shims=ok (\d+)")
_SHIM_ID = re.compile(r"-id ([0-9a-f]+)")
_SCOPE_PROCS = re.compile(r"docker-([0-9a-f]+)\.scope/(?:.*/)?cgroup\.procs:(\d+)")
_SCOPE_MEMORY = re.compile(r"docker-([0-9a-f]+)\.scope/memory\.current:(\d+)")


@dataclass(frozen=True, slots=True)
class UnmanagedContainer:
    """A container cgroup holding processes while no containerd shim runs for
    it, so no Docker daemon can stop it (cassini-tjzo).

    cassini names it and never stops it: the reaper removes only what it can
    prove cassini owns (docs/architecture/topology.md)."""

    id: str
    processes: int
    mem_bytes: int | None

    @property
    def scope(self) -> str:
        """The systemd unit that holds it, which is what frees it."""
        return f"docker-{self.id}.scope"

    def as_dict(self) -> dict[str, object]:
        mem_gb = None if self.mem_bytes is None else round(self.mem_bytes / 2**30, 1)
        return {"id": self.id[:12], "scope": self.scope, "processes": self.processes, "mem_gb": mem_gb}


@dataclass(frozen=True, slots=True)
class HostStats:
    cores: int
    load1: float
    load5: float
    mem_total_gb: float
    mem_used_gb: float
    psi_cpu: float | None
    # None when the probe could not read the identity's cgroup tree (or never
    # ran), () when it read it and every container there has its shim.
    unmanaged: tuple[UnmanagedContainer, ...] | None = None


# The documented stand-in for "could not poll at all" — cores=0 (never a real
# reading; parse_host's own floor is 1) is what makes an unreachable box
# distinguishable from one genuinely reporting nothing (cassini-7at). Mirrors
# stats.py's own _UNREACHABLE sentinel, which this predates and which reuses
# the same convention rather than inventing a second one.
_UNREACHABLE_HOST = HostStats(cores=0, load1=0.0, load5=0.0, mem_total_gb=0.0, mem_used_gb=0.0, psi_cpu=None)


# How many containers a box may hold PER CORE before the census is worth a
# second look. The whole derivation, so the number can be argued with rather
# than guessed at (cassini-akxs):
#
#   containers in one full-run compose stack   ~16
#       8 server-gw replicas + proxy + tls-proxy + creative-agent + adcp-server
#       + creative-pg + postgres + supervisor + tests-run
#   concurrent full runs the box is provisioned for   5
#       lifecycle.DEFAULT_MAX_PARALLEL, matching /srv/sa-runs/.slots/.cap
#   => ~80 LIVE containers at fully provisioned load
#   => on worker-a-vm's 40 cores, that is 2 per core, on a completely normal day
#
# Plus exited residue, which `docker ps -aq` also counts and which is unbounded
# between reaper sweeps -- observed at 78 and then 55 on the same box an hour
# apart. So the ceiling is set at FOUR TIMES the fully-loaded live density: busy
# days stay silent, and a genuine runaway still trips it (128 on a 16-core box,
# 320 on a 40-core one).
#
# Cores are the SCALING variable, not a bound -- see `capacity_error`. A fixed
# absolute ceiling would be wrong on a 4-core box and on a 40-core box in
# opposite directions.
MAX_CONTAINERS_PER_CORE = 8


def capacity_error(host: HostStats, status: model.PollStatus) -> str | None:
    """A container census far above what a box this size is provisioned to run.

    NOT a physical impossibility, which is what this said and checked for until
    cassini-akxs. Two separate things were wrong with that:

    First, and fatally for the wording at ANY threshold: `container_census` is
    the count from `docker ps -aq` (daemon._POLL_SCRIPT), and the `-a` is
    load-bearing there -- "a container that has exited is still visible; it is
    what distinguishes finished from never existed". A stopped container
    occupies no core. So the census and the core count are not commensurable,
    and no rescaling could have made "physically impossible" a supportable claim
    about their comparison.

    Second, the calibration itself assumed ~1 container per core, a
    single-tenant assumption this deployment left behind: one salesagent
    full-run stack alone is ~16 containers and the box admits 5 concurrent runs
    (see MAX_CONTAINERS_PER_CORE above for the arithmetic). The old rule fired
    live at 78 containers on a busy 40-core box and again at 55 an hour later
    under unremarkable load -- i.e. on any busy day, which is how an alarm
    teaches its reader to ignore it.

    cassini-kloa's own founding observation is re-diagnosed accordingly: the
    census climbing 15 -> 27 -> 28 on a 16-core box is under two full-run
    stacks, and was ordinary. What kloa got RIGHT is the mechanism, and it is
    kept -- dead runs' containers never read as reclaimable pile up as load
    rather than as the residue they are, which is exactly what
    Phase.FAILED/RunState.orphaned exist to fix. That is now what the message
    points the reader at, instead of a claim about physics.

    Still a sanity floor on the READING rather than a diagnosis of one cause: it
    stays even if something else someday produces a number this large.

    Deliberately does NOT ask whether the box is reachable itself: that is
    the SAME `host.cores == 0` sentinel `as_json` already holds as a local
    (cassini-n782's own guard caps top.py at exactly the one sanctioned
    occurrence of that comparison, precisely so a second one cannot quietly
    re-derive the same verdict a different way -- was two, budgeting
    build_table's own copy too, until cassini-d7tx deleted it as dead-by-
    routing code). `as_json`, this function's one caller, only reaches this
    once it has already established the box IS reachable, so
    `container_census` and `host.cores` here are both genuine readings,
    never the unreachable sentinels.
    """
    ceiling = host.cores * MAX_CONTAINERS_PER_CORE
    if status.container_census > ceiling:
        return (
            f"container census {status.container_census} containers is far above the ~{ceiling} "
            f"a {host.cores}-core box is provisioned to hold — most likely dead runs' containers "
            "piling up unreclaimed rather than live load"
        )
    return None


def host_stats() -> HostStats:
    """Kept for callers that want only the host figures; the monitor uses
    parse_host on a reply it already has."""
    out = runtime.host_facts().stdout or ""
    if not out.strip():
        # check=False never raises, so a transport-level failure (unreachable
        # host, ssh can't even connect) comes back as a plain empty string —
        # parse_host("") would floor cores to 1 and report a plausible-
        # looking idle host instead of admitting the probe never returned
        # real data (cassini-7at).
        return _UNREACHABLE_HOST
    return parse_host(out)


def _cpu_count(out: str) -> int:
    for line in out.splitlines():
        if line.startswith("cpus="):
            with contextlib.suppress(ValueError):
                return int(line.split("=", 1)[1])
    return 0


def parse_unmanaged(part: str) -> tuple[UnmanagedContainer, ...] | None:
    """`_UNMANAGED_PROBE`'s reply: every container cgroup holding processes
    with no shim in either listing. None when the tree was not read, or when
    either shim listing was not: an unread listing is not an empty one, and
    read as one it would name every live container."""
    lines = [line.strip() for line in part.splitlines()]
    if "cgroups=yes" not in lines:
        return None
    listings: list[tuple[int, list[str]]] = []
    processes: dict[str, int] = {}
    mem: dict[str, int] = {}
    for line in lines:
        if hit := _SHIMS_OK.fullmatch(line):
            listings.append((int(hit.group(1)), []))
        elif hit := _SHIM_ID.fullmatch(line):
            if not listings:
                return None
            listings[-1][1].append(hit.group(1))
        elif hit := _SCOPE_PROCS.fullmatch(line):
            processes[hit.group(1)] = processes.get(hit.group(1), 0) + int(hit.group(2))
        elif hit := _SCOPE_MEMORY.fullmatch(line):
            mem[hit.group(1)] = int(hit.group(2))
    if len(listings) != 2 or any(len(ids) != matched for matched, ids in listings):
        return None
    shims = {cid for _, ids in listings for cid in ids}
    return tuple(
        UnmanagedContainer(id=cid, processes=count, mem_bytes=mem.get(cid))
        for cid, count in sorted(processes.items())
        if count > 0 and cid not in shims
    )


def unmanaged_text(host: HostStats) -> str | None:
    """One sentence naming the containers no daemon manages, or None when
    there are none or nobody could look."""
    if not host.unmanaged:
        return None
    n = len(host.unmanaged)
    them = "them" if n != 1 else "it"
    processes = sum(c.processes for c in host.unmanaged)
    held = sum(c.mem_bytes or 0 for c in host.unmanaged) / 2**30
    ids = ", ".join(c.id[:12] for c in host.unmanaged)
    return (
        f"{n} container{'s' if n != 1 else ''} on this box hold{'' if n != 1 else 's'} {held:.1f} GB in "
        f"{processes} process{'es' if processes != 1 else ''} with no containerd shim, so no Docker daemon "
        f"manages {them}: {ids}. A dockerd that died left {them} running (docs/architecture/topology.md); "
        f"cassini does not stop {them}, and `cassini top --once` names each unit."
    )


def parse_host(out: str) -> HostStats:
    """The /proc reply, parsed. Split from the fetch so a snapshot can share one
    round trip with the docker poll."""
    out, marker, unmanaged_part = out.partition(_UNMANAGED_MARKER)
    cpu_part, _, out = out.partition("---")
    load_part, _, rest = out.partition("---")
    mem_part, _, psi_part = rest.partition("---")

    load = load_part.split()
    load1 = float(load[0]) if load else 0.0
    load5 = float(load[1]) if len(load) > 1 else 0.0

    total_kb = avail_kb = 0
    for line in mem_part.splitlines():
        if line.startswith("MemTotal:"):
            total_kb = int(line.split()[1])
        elif line.startswith("MemAvailable:"):
            avail_kb = int(line.split()[1])

    psi = None
    for line in psi_part.splitlines():
        if line.startswith("some"):
            for token in line.split():
                if token.startswith("avg10="):
                    psi = float(token.split("=", 1)[1])

    # Core count from /proc on the workload host — the machine the containers
    # actually run on. It used to come from a docker-py client.info() call,
    # which meant a second connection for one integer.
    cores = _cpu_count(cpu_part) or 1

    return HostStats(
        cores=cores,
        load1=load1,
        load5=load5,
        mem_total_gb=round(total_kb / 1048576, 1),
        mem_used_gb=round((total_kb - avail_kb) / 1048576, 1),
        psi_cpu=psi,
        unmanaged=parse_unmanaged(unmanaged_part) if marker else None,
    )


def format_elapsed(delta) -> str:
    if delta is None:
        return "-"
    total = int(delta.total_seconds())
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s:02d}s"


def kind_label(kind: labels.Kind | None, unknown: str = "?") -> str:
    """FULL or SLICE -- the ONE place either word is spelled (cassini-7950).

    FULL/SLICE rather than the literal enum words `run` and `test`, which read as
    internal jargon for what is actually the difference between "the whole suite"
    and "one slice of it".

    This mapping was written out by hand TWICE in this module -- once in
    `_phase_cell`'s STATE text and once in `history_table`'s KIND cell -- with
    different unknown sentinels ("?" and "-"). Two copies of one mapping is how a
    live table and a history table come to disagree about what a row means, and
    the reported incident is what that costs: a cleanup summary counted a
    `cassini test` slice and a full `cassini run` as two indistinguishable
    "runs", so one worktree read as two 16-container compose stacks racing when
    only one ever existed.

    `unknown` is a parameter rather than a fixed string because the two callers
    genuinely differ: history_table's columns all use "-" for a value it does not
    have, and the live STATE cell uses "?". That is a rendering choice per table,
    not a second mapping -- and either way an unreadable kind is SAID, never
    defaulted to FULL. A fabricated kind is the same class of claim this function
    exists to stop.
    """
    if kind is labels.Kind.RUN:
        return "FULL"
    if kind is labels.Kind.TEST:
        return "SLICE"
    return unknown


def kind_from_workdir_label(workdir: str) -> str:
    """FULL/SLICE/? for a container reached only by its workdir (cassini-7950).

    The two facts joined in one place: `model.kind_from_workdir` reads the kind
    off the mirror root, `kind_label` renders it. Callers that hold a
    `model.Member` (a kill's spared conflicts, `cassini containers`' rows) have a
    workdir and nothing else to derive a kind from, and hand-joining those two
    functions at each such site is how a third spelling of FULL/SLICE gets
    written.

    Here rather than in main.py, where cassini-7950 wrote it, since cassini-zz1l:
    the kill's verdict is built in lifecycle.py and rendered by stats_app.py, and
    neither may import main.py (tests/test_import_boundaries.py).
    """
    return kind_label(model.kind_from_workdir(workdir))


def entry_label(kind: labels.Kind | None, was_running: bool) -> str:
    """What one entry of a cleanup summary WAS: its kind, and whether it was
    alive when the kill reached it (cassini-7950).

        'FULL, was running'     a run this kill actually stopped
        'SLICE, was exited'     a corpse this kill merely removed
        '?, was exited'         kind unreadable -- said, never guessed

    The reported misread is what an unlabelled entry costs: a worktree -> N-runs-
    killed table counted a `cassini test` slice and a full `cassini run` as two
    indistinguishable "runs", so one worktree read as two 16-container compose
    stacks racing when only one ever existed.

    PAST tense on purpose. By the time this line prints, everything it names has
    been removed, so "is running" would be false of every entry. The fact worth
    reporting is the one the kill found: stopping a live run and reaping a dead
    one are different outcomes, and reporting both as "killed" is the same
    conflation the kind half is about.
    """
    return f"{kind_label(kind)}, was {'running' if was_running else 'exited'}"


def _supervisor_cell(run: RunState) -> Text:
    """Whether this run has a live owner.

    The supervisor's life EQUALS the run's, so this is the one column that says
    whether anything is actually holding the slot, enforcing the expiry, and on
    the hook to record the exit code. It was requested after a display that
    showed a run's STATE but never whether anyone owned it.

    Four answers, and the distinction between the last two matters: a workspace
    with only a warm sidecar has nothing to own (—), while work running with no
    supervisor is unowned (NONE) — that is a leak, not a resting state.
    """
    # An INVARIANT, not a status: exactly one supervisor, and it is running.
    # Reporting "n/a" for a whole class of run was hiding the state this exists
    # to show — every run has a supervisor since the entry point was unified.
    if len(run.supervisors) > 1:
        return Text(f"{len(run.supervisors)}!", style="bold red")
    sup = run.supervisor
    if sup is not None and sup.running:
        return Text("up", style="green")
    if run.orphaned:
        # Work running with nobody owning it. "ORPHAN" rather than "NONE":
        # "none" reads as an absence of information, and this is a finding.
        return Text("ORPHAN", style="bold red")
    if sup is not None:
        return Text("exited", style="yellow")
    # No supervisor and no work — an idle workspace has nothing to own. "-",
    # matching the CPU and ELAPSED columns, because an em-dash here read as
    # "not implemented" rather than "not applicable".
    return Text("-", style="dim")


def unhealthy_required_text(run: RunState) -> str | None:
    """Plain-text rendering of `run.unhealthy_required` -- shared so
    `cassini status`/`fetch` (main.py's reconcile(), which never reaches
    `_phase_cell` at all) and the live dashboard cannot disagree about which
    declared service is in trouble. None when nothing is unhealthy.

    One name and a count, not the roster: listing every service made the
    dashboard's cell 41 characters wide. `--once` still reports every service
    under `unhealthy` (ancillary ones included) for anything that needs the
    full list.
    """
    if not run.unhealthy_required:
        return None
    svcs = run.unhealthy_required
    first, rest = svcs[0], len(svcs) - 1
    # The DURATION is what a bare health bit cannot carry, and it is the whole
    # difference between noise and an alarm: a service unhealthy for 30s is
    # starting up, one unhealthy for 58m is a dead run that has been grading
    # thousands of tests against nothing (cassini-34z4 -- observed at ~54
    # minutes while `cassini status` read plain RUNNING).
    #
    # "at least" when the streak has outrun docker's five-entry Health.Log cap:
    # the true start has scrolled away and the oldest stamp still held is a
    # lower bound. Naming a number cassini cannot justify would be the same
    # fabrication this epic forbids, only friendlier.
    when = ""
    if first.since_s is not None:
        when = f" for {'at least ' if not first.exact else ''}{format_elapsed(timedelta(seconds=first.since_s))}"
    return f"⚠ UNHEALTHY {first.service}{when}" + (f" +{rest}" if rest else "")


def provisioning_containers_text(run: RunState) -> str | None:
    """Plain-text listing of which OBSERVED containers are up or exited while
    a run is PROVISIONING (cassini-2g5) -- e.g. 'provisioning: server-gw0 up;
    server-gw1 exited(1)'. Never invents an expected count: cassini cannot
    observe how many containers were supposed to exist, only how many
    the poll's `docker ps -aq` actually saw. None when nothing in the
    declared roster (RunState.provisioning_services) has been observed yet.

    Deliberately NOT wired into `_phase_cell`: a run that declared no roster
    falls back to `_PROVISIONING_PREFIXES`, which several existing repos'
    fixtures/dashboards already match against unrelated containers (adcp-
    server, creative-agent, postgres, ...) whose exact `provisioning…` cell
    text is a pinned contract elsewhere. `cassini status`/`fetch` had NO
    provisioning text before this, so there is no such contract to preserve
    there -- reconcile() is this function's only caller.

    GROUPED by compose_service (cassini-ca8): a scaled service (several
    containers sharing one compose_service, e.g. `deploy: replicas`) used to
    print its own name once per container -- 'adcp-server up' eight times
    over on a live run, technically accurate per-container but useless in
    aggregate. A group of one renders exactly as a single container always
    did ('name up'/'name exited(code)'); a group of more than one renders
    'name: N up' plus one ', M exited(code)' segment per DISTINCT non-up
    exit code seen, so a partial failure among healthy replicas stays
    visible instead of vanishing into a bare count. Groups are ordered by
    service name (not container-iteration order) so two polls of an
    unchanged box render identically.
    """
    declared = run.provisioning_services
    groups: dict[str, list] = {}
    for c in run.containers:
        if not c.is_supervisor and c.is_provisioning(declared):
            groups.setdefault(c.compose_service, []).append(c)
    if not groups:
        return None
    parts = []
    for service in sorted(groups):
        members = groups[service]
        if len(members) == 1:
            m = members[0]
            parts.append(f"{service} up" if m.running else f"{service} exited({m.exit_code})")
            continue
        up = sum(1 for m in members if m.running)
        entry = f"{service}: {up} up"
        down_codes: dict[int | None, int] = {}
        for m in members:
            if not m.running:
                down_codes[m.exit_code] = down_codes.get(m.exit_code, 0) + 1
        for code in sorted(down_codes, key=lambda c: (c is None, c)):
            entry += f", {down_codes[code]} exited({code})"
        parts.append(entry)
    return "provisioning: " + "; ".join(parts)


def suites_text(run: RunState) -> str | None:
    """Plain-text rendering of `run.suites` -- the per-suite table cassini-v1l
    asks for, shared so every consumer of `top.as_json()` sees the same
    string (and, via `stats.as_json()`'s lift of that same payload,
    `cassini stats` sees it too, with no separate stats.py implementation).

    Follows `unhealthy_required_text`/`provisioning_containers_text`'s own
    shape exactly: a plain `RunState -> str | None` function. `_phase_cell`'s
    STATE cell (cassini-tw1t, then cassini-xms9) renders exactly this string
    whenever it is non-None -- it used to prefer the single, narrower
    `run.suite` name and only fall back to this table once `run.suite` went
    None, which hid the richer picture for the whole time a suite is
    genuinely still running (`run.suite` names only the one suite active
    right now; this table also carries every OTHER suite the tail has
    already named, done or not). That reuses the existing cell rather than
    adding a new stats_app.py DataTable or detail pane (the architect
    review's own objection to inventing a UI surface here). None when the
    tail has named no suite at all, matching the sibling functions'
    convention.

    One "name status" segment per suite, in `run.suites`' own first-seen
    order, joined by "; " -- the same separator
    `provisioning_containers_text` uses for its own multi-entry case.
    """
    if not run.suites:
        return None
    return "; ".join(f"{s.name} {s.status.value}" for s in run.suites)


_ENDING_WORDS = {
    model.Ended.TESTS_RAN: "tests ran",
    model.Ended.KILLED: "killed",
    model.Ended.BROKE: "broke",
    model.Ended.UNKNOWN: "unknown",
}


def ending_word(ended: model.Ended) -> str:
    """How a finished run ended, in one word -- the one place each ending is
    spelled (cassini-vixt), as `kind_label` is for the kind.

    The STATE cell and `history_table`'s EXIT cell both name `run.ended`, the
    model's one decision from the run's own record (cassini-i8uj). Two
    spellings of it are how the two tables would come to describe one run two
    ways. The STATE cell adds what it has room for: the count that ran, or why
    the run broke.
    """
    return _ENDING_WORDS[ended]


def broke_text(run: RunState) -> str:
    """Why a run whose record says it broke (model.Ended.BROKE) broke, short
    enough for one table cell, read from the record and never from the exit
    code.

    The recorded error itself is not quoted here: supervisor's
    `_provisioning_error_detail()` opens it with the failing command (up to 300
    characters) before the daemon's own words, so any cut that fits a cell
    shows the command and loses the reason. The whole text is in `--once`'s
    `provisioning_error` and in `cassini status`.
    """
    rec = run.record
    broke = ending_word(model.Ended.BROKE)
    if rec is not None and rec.provisioning_error:
        return f"{broke}: provisioning error recorded"
    return f"{broke}: 0 tests ran"


def _phase_cell(run: RunState) -> Text:
    """What the run is doing, in the words the display has always used."""
    if run.unhealthy_required:
        # unhealthy_REQUIRED, not unhealthy. This branch used to fire for any
        # container docker was unhappy with, and twice in one day it turned a
        # PASSING run into `⚠ UNHEALTHY …` because a busy sidecar failed an
        # aggressive probe (cassini-qay.6). The owner's objection is exact: a
        # healthcheck "says nothing about what state the run is in", and an
        # alarm that fires on healthy work trains the reader to ignore alarms.
        #
        # It still leads for a service the REPO declared its runs depend on,
        # and for a run that declared nothing at all. The reported case read
        # `provisioning…` — true and useless — while the server the whole run
        # tests against was already dead; that remains the most important fact
        # on the screen and is exactly what the declaration selects for.
        return Text(unhealthy_required_text(run) or "", style="bold red")
    if run.phase is Phase.PROVISIONING:
        return Text("provisioning…", style="dim")
    if run.phase is Phase.FAILED:
        # cassini-kloa C1/C2. A supervisor was genuinely observed for this
        # identity and its exit code is a KNOWN nonzero value (RunState.phase's
        # own docstring) -- the run happened and ended badly, which is the one
        # fact the old fall-through-to-IDLE default could never say. The
        # PROVISIONING branch above never gets a detail string on purpose
        # (its "provisioning…" text is a pinned contract elsewhere); this one
        # has no such contract to keep, and detail is exactly what the
        # original report said the display was missing while every other
        # column read null/"-".
        detail = provisioning_containers_text(run)
        exit_code = run.exit_code
        suffix = f" (exit {exit_code})" if exit_code is not None else ""
        # A named signal takes precedence over a positive count: progress
        # cannot establish completion. Otherwise the record distinguishes a
        # run that finished with failures from one that broke (cassini-i8uj).
        # It holds no count of failed tests; status grades the suite reports.
        # Ahead of the stack detail: a finished run's leftover containers say
        # nothing about how it ended, while its record does.
        ended = run.ended
        if ended is model.Ended.KILLED:
            name = model.signal_name(exit_code) if exit_code is not None else None
            count = f"; {run.executed} tests ran" if run.executed is not None else ""
            return Text(f"✗ {ending_word(ended)}{suffix} — {name}{count}", style="bold red")
        if ended is model.Ended.TESTS_RAN:
            return Text(f"✗ finished{suffix} — {run.executed} {ending_word(ended)}", style="red")
        if ended is model.Ended.BROKE:
            why = broke_text(run)
            return Text(f"✗ FAILED{suffix} — {why}{f'; {detail}' if detail else ''}", style="bold red")
        if detail:
            return Text(f"✗ FAILED{suffix} — {detail}", style="bold red")
        # D3: two mechanically different deaths, distinguished as far as one
        # poll can honestly tell -- see RunState.reached_work's own docstring.
        # Phase.FAILED requires a supervisor with a KNOWN nonzero exit
        # (Phase's own docstring), but that does NOT confine reached_work to
        # YES/NO here, as this comment used to claim: an EXITED supervisor's
        # output is outside the poll's output loops, so for a run whose work
        # containers are already gone reached_work is UNKNOWN (cassini-n1g1)
        # -- and rendering that as "never provisioned" was the false finding
        # that ticket reports, for a run that had finished 6513 tests. Each
        # Reading gets its own words; `is` checks, not truthiness, because
        # Reading is a str Enum and "no"/"unknown" are both non-empty strings.
        #
        # Every branch here has no record that says how the run ended (the
        # two above return when one does). So YES says only what was seen:
        # the run reached work. "died mid-suite" said more than that, and it
        # was printed for runs that had completed with failures (cassini-i8uj).
        reached = run.reached_work
        if reached is model.Reading.YES:
            shape = "reached work, ending unknown"
        elif reached is model.Reading.NO:
            shape = "never provisioned"
        else:
            shape = "reached work unknown"
        return Text(f"✗ FAILED{suffix} ({shape})", style="bold red")
    if run.phase is Phase.IDLE:
        # Say which idle this IS, rather than asserting a sidecar. This was the
        # literal "idle (sidecar)" for every IDLE phase, and five rows printed
        # it while `docker ps --filter label=cassini.role=sidecar` returned
        # nothing at all — a confident claim about a warm database that did not
        # exist, which is this epic's founding disease arriving in the display.
        #
        # Phase.IDLE genuinely covers both: a warm sidecar with nothing using
        # it, and a worktree whose containers have all exited. They are
        # different things and the reader acts differently on each.
        warm = any(c.running for c in run.containers)
        return Text("idle (sidecar)" if warm else "finished (residue)", style="dim")
    # Through `kind_label` (cassini-7950), which is also what the KIND column and
    # history_table's own KIND cell read. The word appearing twice in one live row
    # -- here and in that column -- is deliberate and safe precisely BECAUSE one
    # renderer answers both: the STATE cell reads "SLICE unit passing" as a
    # sentence, and the KIND column answers the same question for the four phases
    # this branch is never reached for (PROVISIONING / FAILED / IDLE / unhealthy
    # all return above). Two cells, one source, so they cannot drift.
    kind = kind_label(run.kind)
    # `run.suite` alone used to be preferred here whenever it resolved, and
    # `suites_text` (cassini-v1l) was only a fallback for once every suite
    # the tail can still NAME had already completed (`run.suite`'s own
    # disqualification rule). That hid the richer picture the whole time a
    # suite is genuinely still running: `unit` failed and `integration`
    # passed were both already known while `bdd_inprocess` ran, and the
    # branching still only ever printed "FULL bdd_inprocess" (cassini-xms9,
    # live-observed). `run.suites` is built over the SAME merged
    # `_suite_lines` `run.suite` reads and is a strict superset of it by
    # construction (`RunState.suites`'s own docstring) — a suite with no
    # completion line yet reads RUNNING there, so whatever `run.suite` would
    # have named is already present in `suites_text` as that suite's own
    # "... running" entry. There is no branch left that drops information:
    # `suites_text` is None under the exact same condition `run.suite` is
    # None with `run.suites` also empty, so "(suite unknown)" still fires
    # only for the genuinely no-suite-info case — matching what
    # `test_an_unidentifiable_suite_...` still pins.
    text = suites_text(run)
    what = f"{kind} {text}" if text else f"{kind} (suite unknown)"
    if run.orphaned:
        # Work with no live supervisor: nobody holds the slot, nothing enforces
        # the expiry, and no one will record the exit code. Shown loudly because
        # it looks identical to a healthy run otherwise.
        return Text(f"{what} ⚠ NO SUPERVISOR", style="bold red")
    return Text(what, style="green")


# Past this, a run has stopped saying anything and is worth a second look. Test
# output is near-continuous, so minutes of silence is already unusual; the
# threshold is for COLOUR only — the number is always shown, so the reader can
# disagree with the threshold.
#
# Public (not _-prefixed): main.py's `status`/`fetch` reuse it for the same
# judgement outside the dashboard, imported so the two cannot drift into
# telling different stories — the same reasoning ORPHAN_GRACE above is
# imported from reaper for (cassini-qay.16).
TOO_QUIET = timedelta(minutes=5)


def _quiet_cell(run: RunState) -> Text:
    quiet = run.quiet_for
    if quiet is None:
        return Text("-", style="dim")
    return Text(format_elapsed(quiet), style="red" if quiet > TOO_QUIET else "green")


def _rank(run: RunState) -> tuple:
    """How much this run deserves the worktree's one row. Higher sorts first.

    Fully ordered on purpose. The old sort key was the worktree NAME alone, so
    among several entries sharing a worktree the tiebreak fell to insertion
    order — which comes from Docker's own `docker ps -aq` ordering and is not
    stable between polls. That is the whole mechanism of the reported flicker:
    consecutive polls put a DIFFERENT historical entry in the visible position
    and it read as a state transition that never happened. Every component here
    is a fact about the run, so two polls of an unchanged box rank identically.
    """
    # The run's OWN roster, not the tool's. Ranking a second repo's booting
    # stack below a finished one is the same defect as calling it idle, because
    # the row a worktree gets is decided here (cassini-os0).
    declared = run.provisioning_services
    working = any(c.running and (c.is_work or c.is_provisioning(declared)) for c in run.containers)
    return (
        working,
        run.is_running,
        run.started_at or _EPOCH,
        run.run_id or "",  # last tiebreak: a value, never arrival order
    )


# The same threshold the reaper uses to condemn an abandoned stack, imported so
# the two cannot drift into telling different stories: what the display calls an
# orphan is exactly what the reaper is about to remove.
ORPHAN_GRACE = reaper.ORPHAN_GRACE_MINUTES


def _worth_a_row(run: RunState) -> bool:
    """Whether this run is HAPPENING, as opposed to existing or ending.

    A run that passed was being displayed as `⚠ UNHEALTHY adcp-server +2` — its
    supervisor had exited 0 after "7 passed in 5.15s", and what remained was the
    compose stack winding down, whose containers report unhealthy while they
    stop. The first version of this filter kept anything unhealthy, reasoning
    that work burning the box with nothing owning it is worth interrupting
    someone for.

    That reasoning is right; the rule was too broad. It could not tell a STUCK
    stack from one that is simply over, so every successful run became a
    standing alarm the moment its supervisor exited — worse than the clutter it
    replaced, because clutter is ignorable and a false alarm is not.

    So: a live supervisor means happening. Without one, work still running is
    residue until the reaper's own grace period has passed, and an orphan after
    it.
    """
    sup = run.supervisor
    if sup is not None and sup.running:
        return True
    working = any(c.running for c in run.containers)
    if not working:
        return False
    # Unknown age SHOWS. The first version returned False here, and hid running
    # containers it could not classify — which is the failure this display keeps
    # being fixed for. Hiding is only ever justified by positively establishing
    # that something is recent residue; absence of evidence is not that.
    age = run.age or run.elapsed
    if age is None:
        return True
    return age.total_seconds() >= ORPHAN_GRACE * 60


def _visible(runs: dict[str, RunState]) -> tuple[dict[str, RunState], int]:
    """One row per WORKTREE — the current run — and how many were left out.

    Two true things were in tension. A run is the unit of identity: restarting
    in a worktree makes a NEW run and the display must not reuse the old one's
    row (cassini-a5z). And a monitor answers "what is happening now": every
    `cassini test` a worktree ever ran leaves an exited supervisor, and nine of
    them for one worktree buried the one actually running (cassini-03k.31).

    So identity stays per-run and the DEFAULT VIEW is per-worktree: the most
    relevant run wins the row, the rest are counted in the caption, and
    `--all` shows them. Filtered, not merged — merging is what made a stale
    entry's numbers readable as the live run's.
    """
    # HAPPENING, not merely existing. A finished run's row is six columns of "-"
    # beside a SUP cell reading `exited` — the ordinary end of every run rather
    # than a finding — and five of them crowded the one live row off a real
    # terminal, shredding BRANCH to eleven characters across six wrapped lines.
    #
    # Counted, never deleted: the caption says how many, and --all and --history
    # show them. What is taken away is their claim on the reader's attention.
    #
    # ORPHANED survives the filter deliberately: work burning the box with
    # nothing owning it is the row worth interrupting someone for, and in the
    # reported table it was the only true one.
    #
    # UNHEALTHY does NOT, and this comment said it did long after _worth_a_row
    # had stopped keeping it — a claim in prose about behaviour the code does
    # not have, which is this epic's own disease with the sources swapped. A
    # healthcheck alone must not conjure a row: it could not tell a STUCK stack
    # from one that is simply over, so every successful run became a standing
    # alarm the moment its supervisor exited. See _worth_a_row.
    total = len(runs)
    runs = {k: r for k, r in runs.items() if _worth_a_row(r)}

    best: dict[str, tuple] = {}
    for key, run in runs.items():
        wt = run.worktree or run.wid or key
        rank = _rank(run)
        if wt not in best or rank > best[wt][1]:
            best[wt] = (key, rank, run)
    keep = {k: r for k, _, r in best.values()}
    return keep, total - len(keep)


# What "occupying a slot" means for the caption's `slots N` count and
# `--once`'s `slots.busy`. Used to read `phase is not Phase.IDLE` — true
# before cassini-kloa added Phase.FAILED, false the moment it did: a dead run
# is "not IDLE" but is not busy either, and counting it would repeat the exact
# defect this ticket exists to close, one column over. Named as an ALLOWLIST
# of the genuinely-active phases rather than a denylist of the inactive ones,
# so a future phase this module has not been told about defaults to NOT busy
# rather than silently being counted as load.
_BUSY_PHASES = (Phase.BUILDING, Phase.PROVISIONING, Phase.TESTING)


# The live view's columns, in order. Named once so the decision (rows) and the
# rendering (stats_app.py's textual table, which imports this as RUN_COLUMNS)
# cannot disagree about what a row contains. build_table, the earlier Rich
# Table renderer that also indexed this, is deleted (cassini-d7tx: dead by
# routing, main.py never reached it except via --once/--history).
#
# KIND sits after BRANCH and before STATE (cassini-7950), which is exactly where
# `_HISTORY_COLUMNS` below already puts it -- one module rendering the same
# column in two different positions is a small, avoidable way for a reader to
# mis-map a cell. It is a COLUMN rather than a phrase inside STATE because
# `_phase_cell` names the kind only on its LAST branch: a run that is
# PROVISIONING, FAILED, IDLE or unhealthy returns earlier, so for exactly the
# population a cleanup table is built from, the whole row used to be silent about
# slice-vs-full-run. That silence is the reported incident.
LIVE_COLUMNS = ("RUN", "WORKTREE", "BRANCH", "KIND", "STATE", "SUP", "CPU", "MEM", "ELAPSED", "QUIET")


def _run_cell(wid: str | None, run_id: str | None) -> str:
    """A run's RUN cell: its key's shown form, which `cassini status`, `fetch`,
    `follow`, `logs`, `containers` and `kill` all resolve back to this run.

    "-" when the row is not a run (an idle worktree's warm sidecar, or work no
    run id claims): visibly not an id, rather than a string that looks like one
    and names nothing.
    """
    return model.RunKey(wid, run_id).shown if wid and run_id else "-"


def rows(runs: dict[str, RunState], *, show_all: bool = False) -> tuple[list[dict], int]:
    """What the live view SHOWS, as data, plus how many runs it left out.

    Separated from rendering because cassini-03k.41 replaced the harness with
    textual, and every existing test of this display used to assert rendered
    TEXT — swapping the framework broke all of them at once, which is exactly
    where the six things this display was rebuilt for would have quietly
    regressed had the decisions not already lived here as data.

    stats_app.py's textual DataTable is this module's one live renderer now
    (build_table, the earlier Rich Table one, is deleted — cassini-d7tx, dead
    by routing). The decisions — which run wins a worktree's row, what its
    state says, whether the supervisor invariant holds — live here, once, so
    a renderer that re-derived any of them would be the second source of
    truth this whole epic is named after, whether or not a second renderer
    exists today.

    Cells carry their own STYLE where they have one, so a renderer never has to
    know that ORPHAN is alarming.
    """
    shown, hidden = (runs, 0) if show_all else _visible(runs)
    ordered = []
    for key, run in sorted(shown.items(), key=lambda kv: (kv[1].worktree or "", kv[1].started_at or _EPOCH)):
        ordered.append(
            {
                # Non-display identity (cassini-u39): the EXACT dict key this
                # row came from (state._group()'s own key, "wid:run_id" or a
                # bare wid when a run has no run_id) — leading underscore, kept
                # out of LIVE_COLUMNS deliberately, so every renderer that
                # indexes only LIVE_COLUMNS (stats_app.py's textual table
                # today) and every existing cell-content test are untouched. A
                # per-row action
                # needs to look this run back up unambiguously; re-deriving a
                # key from displayed cell text (e.g. the truncated RUN column)
                # would not round-trip to the same string this dict was keyed
                # by.
                "_key": key,
                # The RUN id, because a run is what this row IS. Restarting in
                # the same worktree used to reuse the row and the identity; now
                # it gets its own. `wid:run_id` (cassini-qf6), not a bare
                # run_id prefix -- the wid is what status/kill/fetch actually
                # key on, and a caller reading only this cell used to have no
                # way to act on what they saw (main.status()/kill()/fetch()
                # accept only a wid; the WORKTREE column below often shows a
                # readable NAME instead of the wid, so it is not a fallback).
                # The SHOWN form of the run's key (cassini-c7vj): eight hex
                # characters, because 32 would push the branch off the screen,
                # and still a key, because every command resolves it through
                # model.RunKey by prefix. It used to be spelled here by hand
                # while the commands compared the pasted half with `==`, so
                # the string this cell told a caller to paste never resolved.
                "RUN": _run_cell(run.wid, run.run_id),
                # The worktree NAME when known, for a human scanning the
                # table -- NOT the actionable id (see RUN's own comment;
                # this column often does not carry the wid at all).
                "WORKTREE": run.worktree or run.wid or key,
                # Untruncated. A branch name is the most useful thing for telling
                # two runs apart, and the 28-char cut removed exactly the
                # character distinguishing fix/ from feat/.
                "BRANCH": run.branch or "-",
                # UNCONDITIONAL (cassini-7950). Read off the run's own
                # cassini.kind label, or its mirror root when compose wrote no
                # label at all (model.RunState.kind), so a row cannot be silent
                # about slice-vs-full-run just because its phase took an early
                # branch out of `_phase_cell`.
                "KIND": kind_label(run.kind),
                "STATE": _phase_cell(run),
                "SUP": _supervisor_cell(run),
                "CPU": run.cpu,
                "MEM": run.mem,
                "ELAPSED": format_elapsed(run.elapsed),
                "QUIET": _quiet_cell(run),
            }
        )
    return ordered, hidden


# History columns in the order they are shown, each with the width its content
# needs and how willingly it is given up. Lower `keep` goes first.
#
# RUN and EXIT are keep=0 — never dropped. They are the identity and the
# verdict: which run, and what it did. A row you cannot act on is worse than a
# narrow one, so a name is what gets sacrificed before an answer.
#
# RUN is the shown run key, `wid:` plus eight characters of the run id
# (model.RunKey.shown): a wid is a prefix and eight hex characters, so 20.
#
# EXIT is the code and how the run ended (`_exit_cell`): "100 · tests ran" is
# 15. Declared at its real width so that `_fit` gives up a column for it rather
# than rich squeezing it; at 80 columns RUN, BRANCH, TOOK and EXIT still fit.
_HISTORY_COLUMNS = [
    ("RUN", 20, 0),
    ("WORKTREE", 20, 3),
    ("BRANCH", 24, 2),
    ("KIND", 5, 4),
    ("BY", 6, 5),
    ("FINISHED", 11, 6),
    ("TOOK", 6, 1),
    ("EXIT", 15, 0),
]

# What one column costs in borders and padding, in rich's default box style.
_COLUMN_CHROME = 3

# Justification and wrapping, kept beside the widths above rather than repeated:
# the two lists are read together and drifting apart would put a column in one
# and not the other.
_HISTORY_LAYOUT = [
    ("RUN", "left", False),
    ("WORKTREE", "left", False),
    ("BRANCH", "left", True),
    ("KIND", "left", False),
    ("BY", "left", False),
    ("FINISHED", "left", False),
    ("TOOK", "right", False),
    ("EXIT", "right", False),
]


def _fit(columns: list[tuple[str, int, int]], width: int | None) -> tuple[list[str], int]:
    """Which columns fit, and how many were given up.

    DECIDED here rather than left to the allocator. rich shrinks whatever column
    can shrink, which took BRANCH to zero width and vanished it entirely below
    about 100 columns — and Column(min_width=) does not bound that path, tried
    at 24 and at 12. A guarantee the library does not provide is not a guarantee.

    Dropping in a stated order is also honest in a way that squeezing is not:
    the caller says how many went, and the reader can widen the terminal.
    """
    if width is None:
        return [c[0] for c in columns], 0
    keep = list(columns)
    while keep and sum(w + _COLUMN_CHROME for _, w, _ in keep) + 1 > width:
        giveable = [c for c in keep if c[2] > 0]
        if not giveable:
            break  # only the identity and the verdict left; let it overflow
        keep.remove(max(giveable, key=lambda c: c[2]))
    shown = [c[0] for c in columns if c in keep]
    return shown, len(columns) - len(shown)


def _exit_cell(run: RunState) -> Text | str:
    """The exit code and how the run ended, from `run.ended` (cassini-vixt).

    The code alone coloured every nonzero exit red, so a run that ran 6513
    tests and had failures read like one that broke before testing anything:
    the shape cassini-i8uj removed from the STATE cell. The ending is the
    model's decision from the run's own record, the one the STATE cell reads,
    and never re-derived here from the record's fields.

    The colour follows the ending first. A run that broke is bold red whatever
    its code, because a run that graded nothing is never green (no verdict
    without a witness). A run whose tests ran, or whose ending is unknown,
    takes the code's colour, as the column always did.
    """
    code = run.exit_code
    if code is None:
        return "-"
    ended = run.ended
    text = f"{code} · {ending_word(ended)}" if ended is not None else str(code)
    if ended in (model.Ended.BROKE, model.Ended.KILLED):
        return Text(text, style="bold red")
    return Text(text, style="green" if code == 0 else "red")


def history_table(runs: dict[str, RunState], width: int | None = None) -> Table:
    """What ran here, from the box's own record.

    Who, what, when, how long — asked for after a table of live runs answered
    none of them (cassini-fy6). There is no ledger behind this: a supervisor's
    life EQUALS a run and Docker keeps its labels, StartedAt, FinishedAt and
    ExitCode after it exits, so history is the SAME poll read for finished runs.
    A separate store would be a second source of truth about runs, which is the
    disease this whole epic is named after.

    The bound on how far back it goes is therefore the reaper's, not a
    retention policy invented here: history lasts exactly as long as the
    containers do.
    """
    shown, dropped = _fit(_HISTORY_COLUMNS, width)
    caption = None
    if dropped:
        # Said out loud. A monitor that quietly omits a column teaches the reader
        # that the column does not exist.
        caption = Text(f"{dropped} fewer columns than this terminal can show — widen it for the rest", style="dim")

    table = Table(caption=caption, caption_justify="left", expand=False)
    # BRANCH is the ONLY column that wraps, and the order here is the order the
    # rows are built in. With every column no_wrap, rich has to take width from
    # somewhere and it takes it from the short ones — a real 120-column terminal
    # rendered RUN, KIND, BY, TOOK and EXIT as empty columns, i.e. every value
    # that answers the question. The branch stays untruncated (cassini-6r9),
    # because a wrapped branch is still the whole branch; it is simply the only
    # column long enough to have somewhere to wrap to.
    for col, just, wrap in [c for c in _HISTORY_LAYOUT if c[0] in shown]:
        # overflow="fold", not the default: rich ELLIPSISES an overlong cell
        # rather than wrapping it, which would put the 28-char truncation back
        # under a different name — and the whole point of cassini-6r9 is that
        # the cut removed exactly the character telling fix/ from feat/.
        table.add_column(
            col,
            justify=("right" if just == "right" else "left"),
            no_wrap=not wrap,
            overflow="fold" if wrap else "ellipsis",
        )

    done = [r for r in runs.values() if r.duration is not None]
    if not done:
        table.add_row(Text("(no finished runs on the box)", style="dim"), *[""] * (len(shown) - 1))
        return table

    # Newest first: the run you are asking about is almost always the last one.
    for run in sorted(done, key=lambda r: r.finished_at or _EPOCH, reverse=True):
        cells = {
            # The same shown key as the live view (cassini-c7vj). This cell
            # used to drop the wid, so no command could resolve what it showed.
            "RUN": _run_cell(run.wid, run.run_id),
            "WORKTREE": run.worktree or run.wid or "-",
            "BRANCH": run.branch or "-",
            # "-" for unknown, matching every other cell in this table; the
            # live view asks the same function for "?" (kind_label's own
            # docstring). One mapping, two renderings of its one absence.
            "KIND": kind_label(run.kind, unknown="-"),
            "BY": run.by or "-",
            "FINISHED": run.finished_at.strftime("%m-%d %H:%M") if run.finished_at else "-",
            "TOOK": format_elapsed(run.duration),
            "EXIT": _exit_cell(run),
        }
        # Keyed by column NAME, so a dropped column drops its cell too. Building
        # the row positionally and the header conditionally is how a table ends
        # up showing one column's values under another's heading.
        table.add_row(*[cells[c] for c in shown])
    return table


def snapshot(observer: daemon.Observer) -> tuple[HostStats, model.PollStatus]:
    """One poll of the box: /proc and every container, in ONE ssh command.

    It used to build a docker-py client per refresh, each holding an ssh
    connection over which docker-py then INSPECTED every container
    individually. Nothing closed them, and it died with

        monitor error: ('Connection aborted.', OSError(24, 'Too many open files'))

    Reusing one client fixed the count and not the shape. There is no client
    now: the command runs, the process exits, nothing is pooled. Python's job
    here is the MODEL — labels, phase, liveness — not the transport.

    Never raises FOR AN ENVIRONMENTAL FAILURE (cassini-4ly5, identity roadmap
    step 3a). `state.poll_with()`'s own `_run_remote()` call now goes through
    runtime.py's blanket verified-daemon precondition (step 3a), the same one
    guarding every other daemon call — a failed handshake raises
    `DaemonRefused` here exactly as an unreachable box or a dead ssh
    connection always could. `cassini top --once`/`--history` (the
    two callers that invoke this directly, with no try/except of their own —
    see main.py's `top()` command) would otherwise render that as an uncaught
    traceback instead of the honest UNKNOWN every other read-side reporting
    path already degrades to (stats.py's `box_stats()` wraps its OWN, separate
    `state.poll_with()` call in the identical pattern below, for the identical
    reason — cassini-lzgr/AR-05). An environmental failure degrades to
    Reading.UNKNOWN, never a crash; a bug in this function's own local parsing
    is OUTSIDE the try below and still surfaces as a real traceback.
    """
    # ONE ssh round trip for the whole snapshot: the /proc probe and the docker
    # poll are two commands over one connection. They used to be two
    # connections, on top of docker-py inspecting every container individually —
    # 4.57s against 0.46s for a raw `ssh docker ps` doing the same work, and a
    # connection per request that eventually killed the monitor with
    # OSError(24, 'Too many open files').
    #
    # The old sa-top piped a probe to the box and let it aggregate there. That
    # shape was right; moving to docker-py lost it rather than improving on it.
    try:
        host_part, status = state.poll_with(observer)
    except Exception:
        # Narrowed to the one call that can fail for an ENVIRONMENTAL reason —
        # mirrors stats.box_stats()'s own try/except around this identical
        # combined poll (cassini-lzgr/AR-05's discipline, applied here for the
        # same call). UNKNOWN, not a fabricated idle-host reading: _UNREACHABLE_
        # HOST already carries cores=0 as its own "could not poll" sentinel.
        # snapshot() returns `(HostStats, PollStatus)`, not BoxStats — there is
        # no `.error` text field on this pair for the exception's own message
        # to go, so (unlike box_stats()) it is not bound to a name at all.
        unknown = model.PollStatus(
            reachable=model.Reading.UNKNOWN,
            poll_complete=model.Reading.UNKNOWN,
            container_census=-1,
            observed_at=model.UNKNOWN_DAEMON_TIME,
            runs={},
        )
        return _UNREACHABLE_HOST, unknown
    if not host_part.strip():
        # Same transport-level failure host_stats() guards against — an
        # empty reply must not parse into a plausible-looking idle host
        # (cassini-7at). This is the BOX/ssh half; the daemon half is carried
        # separately on the status, because ssh up with dockerd down is a real
        # state and one flag cannot say both.
        return _UNREACHABLE_HOST, status
    return parse_host(host_part), status


def as_json(host: HostStats, status: model.PollStatus) -> str:
    """Machine-readable form, kept because scripts and agents consume it."""
    runs = status.runs
    # The BOX/ssh sentinel, held once so `capacity_error` below can be gated
    # on it without adding a second `host.cores` comparison next to this one
    # (cassini-n782's own guard caps top.py at exactly the two it already
    # has -- see capacity_error's own docstring).
    unreachable = host.cores == 0
    return json.dumps(
        {
            "ts": int(time.time()),
            # None on a genuine poll. Set when host is the _UNREACHABLE_HOST
            # sentinel (cores=0, never a real reading) — an empty probe reply,
            # not a plausible-looking idle box (cassini-7at). Named to match
            # stats.py's BoxStats.error rather than inventing a second
            # convention for the same fact.
            # BOX/ssh reachability. Kept, with its name and meaning unchanged,
            # because it answers a DIFFERENT question from the daemon one below:
            # ssh can be up while dockerd is down, and collapsing the two would
            # lose exactly the state cassini-ahb is about.
            "error": ("could not reach the box" if unreachable else None),
            # DAEMON reachability and census completeness, as facts rather than
            # as the absence of rows. `{"error": null, "runs": []}` used to be
            # byte-identical between an unreachable daemon and an idle box, so a
            # consumer -- human or `--once | jq` -- could not tell "I could not
            # reach the daemon" from "the daemon is fine and has nothing on it"
            # (cassini-ahb). Tri-state, never a bool: "unknown" is a real
            # reading and is not "fine" (cassini-9kw).
            "reachable": status.reachable.value,
            "poll_complete": status.poll_complete.value,
            # cassini-ao30: named "container_census" rather than "claimed" --
            # this is Docker's own container census count (state.py's poll),
            # NOT slots.py's semaphore capacity. The old name was observed live
            # being misread as slot/core capacity remaining, juxtaposed against
            # the adjacent `host.cores` field, leading to a wrong "the box is
            # starved" conclusion (cassini-ao30). A deliberate one-time break
            # of the additive-only convention below -- see the docstring above
            # `capacity_error` for the full census/capacity distinction.
            "container_census": status.container_census,
            # cassini-kloa E2: a third, separate axis from `error`/`reachable`
            # above -- a poll can be complete and the daemon reachable and the
            # NUMBER still be one this box could not physically have produced.
            # None on any ordinary reading, and None (never a guess) on an
            # unreachable box too -- that is `error`'s own finding, not a
            # second one stacked on top of it; see capacity_error's own docstring
            # for why it does not fire merely on a large one.
            "capacity_error": (None if unreachable else capacity_error(host, status)),
            # cassini-tjzo: every container cgroup on the box that holds
            # processes while no containerd shim runs for it, so no daemon can
            # stop it and Docker's record, if any, says not running. Named by
            # its systemd unit, which is what frees it. A list, [] when the
            # tree was read and every container has its shim; null when it
            # could not be read, never [] for "did not look". Additive.
            "unmanaged_containers": (
                None if unreachable or host.unmanaged is None else [c.as_dict() for c in host.unmanaged]
            ),
            "host": {
                # WHICH box these readings describe, and who chose it
                # (cassini-ns3d). Additive, and nested here rather than at the
                # top level because it belongs beside the readings it
                # qualifies. Until this, `--once` reported cores/load/mem for
                # an unnamed machine: an honoured REMOTE_TEST_HOST and one that
                # never reached the process produced byte-identical payloads,
                # so a consumer could not tell a chosen box from a defaulted
                # one -- cassini-dche's false-evidence shape, on the surface
                # dche's own guard could not reach (an absent line has no AST
                # node to scan for).
                #
                # The FACTS, not the rendered phrase: this payload is piped
                # into jq by scripts and agents, and making them parse English
                # to learn which box they are reading about would be a worse
                # answer than the silence it replaces.
                #
                # `runtime.host()`, qualified: this function's own parameter is
                # named `host` and shadows the module-level name.
                "name": runtime.host(),
                "source": runtime.host_source(),
                "cores": host.cores,
                "load1": host.load1,
                "load5": host.load5,
                "mem_total_gb": host.mem_total_gb,
                "mem_used_gb": host.mem_used_gb,
                "psi_cpu": host.psi_cpu,
            },
            "runs": [
                {
                    "id": wid,
                    "worktree": r.worktree,
                    "branch": r.branch,
                    "phase": r.phase.value,
                    "kind": r.kind.value if r.kind else None,
                    "supervisor": (None if r.supervisor is None else ("running" if r.supervisor.running else "exited")),
                    "orphaned": r.orphaned,
                    "run_id": r.run_id,
                    "elapsed_s": int(r.elapsed.total_seconds()) if r.elapsed else None,
                    # Everything below was added to the MODEL today and reached
                    # only the rich table. as_json's own docstring says scripts
                    # and agents consume this, and they were getting the
                    # pre-today picture — an agent asked "is anything wedged"
                    # could see elapsed and not quiet, which is the question
                    # quiet exists to answer.
                    #
                    # Additive: every key above keeps its name and type, so a
                    # consumer written against yesterday's output still works.
                    "suite": r.suite,
                    # cassini-v1l: `suite` above answers "which ONE suite is
                    # running now" and discards the rest by design -- this is
                    # the table it throws away, additive alongside it exactly
                    # like `provisioning` below is additive alongside `STATE`.
                    # One "name status" segment per suite named in this poll's
                    # tail, in first-seen order; None when nothing has been
                    # observed yet, same convention as `provisioning`.
                    "suites_text": suites_text(r),
                    "cpu": r.cpu,
                    "mem": r.mem,
                    "quiet_s": int(r.quiet_for.total_seconds()) if r.quiet_for is not None else None,
                    # age_s counts from the SUPERVISOR — queue wait and build
                    # included — where elapsed_s is the work clock and stays
                    # null until work starts. Two questions, two fields, because
                    # one number meaning whichever the reader assumed is the bug
                    # this model exists to prevent.
                    #
                    # Here because it reached nothing else: the property was
                    # added this morning and orphaned the same day when _visible
                    # was rewritten to RANK runs rather than age them out. A run
                    # queued twenty minutes reports elapsed_s null, and without
                    # this a consumer cannot tell that from one that does not
                    # exist.
                    "age_s": int(r.age.total_seconds()) if r.age is not None else None,
                    "by": r.by,
                    "workdir": r.workdir,
                    # cassini-98i4: the run id of a later run of this worktree
                    # that took this one's place, when this poll can still
                    # prove it (state._superseded_by) -- null otherwise, which
                    # includes a displacement whose displacer has already been
                    # reaped. Additive: every key around it keeps its name and
                    # meaning.
                    #
                    # This is a POLL-scoped answer, and deliberately not the
                    # only one: `cassini status <id>` reads the preserved
                    # manifest and can say "displaced, by whom, when, and what
                    # this run itself concluded" long after every container is
                    # gone. What this key adds is that a reader watching the
                    # box sees the relationship at all, instead of a corpse
                    # with an unexplained failure.
                    "superseded_by": r.superseded_by,
                    # The three container-derived signals below are WITHHELD
                    # from a superseded corpse, because they are the exact
                    # fields that were reporting another run's containers as
                    # this one's: a nine-service `provisioning: ... exited(255)`
                    # string on a run whose own stack had already been torn
                    # down. `state._group`'s lifetime check now keeps those
                    # containers off this row in the first place; this is the
                    # second half of the same answer -- a row that names its
                    # displacer makes no claim about a stack that is not its
                    # own.
                    #
                    # Withheld IN EACH FIELD'S OWN EXISTING VOCABULARY, never by
                    # changing its type: the two lists go empty (a consumer
                    # iterating them keeps working, and beside a non-null
                    # `superseded_by` an empty list reads as "nothing here is
                    # this run's to claim"), while `provisioning` is already
                    # `str | None` and uses its own documented null.
                    #
                    # `phase` and the corpse's own exit code are NOT withheld:
                    # those come from its own supervisor container and are
                    # genuinely its (cassini-98i4's own note that the phase is
                    # truthful and the attached string is the lie).
                    "unhealthy": [] if r.superseded_by else list(r.unhealthy),
                    # The ROSTER-FILTERED signal, which until now reached only
                    # the text renderers while both JSON payloads carried the
                    # unfiltered list above. A fact one surface has and another
                    # lacks is the C2 violation this epic exists to end -- and
                    # `unhealthy` alone is the noisy one: it fires on an
                    # ancillary sidecar under load, which is why cassini-qay.6
                    # built the filtered view in the first place. Carries the
                    # duration, because 30s unhealthy at startup is noise and
                    # 58m is a dead run (cassini-34z4).
                    "unhealthy_required": ([] if r.superseded_by else [u.as_dict() for u in r.unhealthy_required]),
                    # `cassini status` has shown this since cassini-2g5 -- via
                    # this SAME function, imported from here -- while neither
                    # `--once` payload carried it at all (cassini-coju). NOT
                    # routed through `_phase_cell`/the STATE column: that
                    # cell's exact "provisioning…" text is a pinned contract
                    # other repos' fixtures match on (see
                    # provisioning_containers_text's own docstring), so this
                    # key is additive alongside STATE rather than a
                    # replacement for it. None when nothing has been
                    # observed yet, same as the text form.
                    "provisioning": None if r.superseded_by else provisioning_containers_text(r),
                    # cassini-kloa D3: a work container observed at all for this
                    # identity, running or not -- the one positive signal that
                    # tells "provisioned fine and then died" apart from "never
                    # provisioned" once both read `phase: failed` identically.
                    # Tri-state (cassini-rm9s), like `reachable`/`poll_complete`
                    # above: "unknown" is a real reading distinct from "checked
                    # and false" -- see RunState.reached_work's own docstring
                    # for what each of the three values requires.
                    "reached_work": r.reached_work.value,
                    # cassini-i8uj: how a FINISHED run ended, from its own
                    # identity-checked record (model.Ended), beside `phase`
                    # rather than in it: `phase` stays "failed" for any known
                    # nonzero exit, because the fleet's probe reads that value.
                    # "tests_ran" / "killed" / "broke" / "unknown", and null while nothing
                    # has finished (no supervisor, or a running one). Additive,
                    # like every key above.
                    "ended": r.ended.value if r.ended is not None else None,
                    # The record's own count of tests that ran, null when no
                    # record says (never 0 for "not known"), and its recorded
                    # provisioning error in full: the STATE cell only names it.
                    "executed": r.executed,
                    "provisioning_error": r.record.provisioning_error if r.record is not None else None,
                    # cassini-2i57.62: what the fleet's controller times an
                    # idle machine by, read in its own look of the box: when
                    # the run's supervisor exited (RFC 3339, by the box's
                    # daemon; null while it runs or when Docker gave no
                    # time), and the idle timeout its project's profile set,
                    # in minutes (null when it set none). The run that ended
                    # last sets its machine's. Additive.
                    "finished_at": r.finished_at.isoformat() if r.finished_at is not None else None,
                    "idle_timeout_minutes": r.idle_timeout_minutes,
                    "billing_started_at": r.billing_started_at.isoformat()
                    if r.billing_started_at is not None
                    else None,
                    "project": r.billing_project,
                    "initiator": r.billing_initiator,
                    "billing_identity": r.billing_identity,
                }
                for wid, r in runs.items()
            ],
            "slots": {"busy": sum(1 for r in runs.values() if r.phase in _BUSY_PHASES)},
        },
        indent=2,
    )


def main(observer: daemon.Observer) -> None:
    # --once/--history ONLY. The interactive Rich Live loop this module used to
    # fall through to when neither flag was given (with --all/--interval as its
    # own arguments) is retired in favour of `cassini stats` (591874b,
    # cassini-zky/cassini-03k.41) — and `main.py`'s own `top` command now routes
    # every invocation that is not `--once`/`--history` to `stats_app.main()`
    # in-process, never reaching this module at all (cassini-d7tx). Kept as two
    # required-ish flags rather than removed entirely: `--once`'s machine-
    # readable JSON contract is unchanged and still worth a dedicated,
    # dependency-light module external scripts can pipe.
    ap = argparse.ArgumentParser(prog="cassini top", description="Live monitor for cassini runs on the box.")
    ap.add_argument("--once", action="store_true", help="print one snapshot as JSON and exit")
    ap.add_argument("--history", action="store_true", help="print what has run on the box and exit")
    args = ap.parse_args()

    if args.history:
        _, status = snapshot(observer)
        runs = status.runs
        console = Console()
        # The console's ACTUAL width, so the table decides what fits rather than
        # rich squeezing a column to nothing (cassini-03k.35).
        console.print(history_table(runs, width=console.width))
        return

    if args.once:
        host, status = snapshot(observer)
        print(as_json(host, status))
        return

    ap.error("choose --once or --history — the interactive view now runs as `cassini stats`")


if __name__ == "__main__":  # pragma: no cover - direct execution retained for debugging
    main(daemon.observer())  # noqa: TID251
