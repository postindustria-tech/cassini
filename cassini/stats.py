"""cassini stats — box health AND per-run status, the textual-rendered
successor to `cassini top`.

Started narrower than this: the first cut answered only "is the box itself
okay" (load, memory, disk, whether the reaper's cache/image sweep is
actually keeping Docker's build cache in check) and left "what is my run
doing" to `cassini top` entirely, on the reasoning that a from-scratch
textual rendering should prove itself on a low-risk surface before
touching the tool the box's owner actually depends on. That produced a
command strictly NARROWER than the one it sat beside — real per-run
monitoring, minus everything top already showed — which is not
"improve on top of that", it is just a second, worse window.

So this file now imports `cassini.top` deliberately, for its run-polling
and row-decision logic ONLY (top.snapshot(), top.rows(), top.as_json()) —
reused, not re-derived, so this file cannot invent a second opinion about
which run wins a worktree's row or what counts as orphaned. `cassini/top.py`
ITSELF stays unmodified: nothing here changes its file, its command, or its
behaviour. `stats` is meant to become the full replacement once it has
proven out; until then both commands work, independently.

Plain functions over already-fetched data, no textual import here at all:
cassini.stats_app is the one place a widget touches a screen (and the one
place this dependency is paid for), so `--once` and a piped consumer can
import this module alone. box_stats()/as_json() are the SAME snapshot the
interactive view renders — one data path, two presentations.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from cassini import daemon, model, runtime, state, top
from cassini.model import RunState
from cassini.top import HostStats

# A single filesystem, not Docker's exact data-root: rootful and rootless
# data-roots differ (/var/lib/docker vs ~/.local/share/docker) and the box
# has moved between them once already this session. /srv is where cassini's
# OWN traffic lands regardless — the mirrored trees (/srv/sa-tests,
# /srv/sa-runs) are what a run actually fills, so it is the honest answer to
# "is this box about to run out of room for a run" even when it is not the
# same filesystem the daemon's images live on.

# cassini-mkz: the disk probe rides the fixed runtime host probe's own combined round
# trip instead of paying for a second ssh connection. _DISK_MARKER splits
# the reply back apart — top.parse_host()'s own partition("---") calls only
# consume the first three "---"s (cpu/load/mem/psi), so anything after that
# is free for this module to claim, as long as it can find the boundary.
_DISK_MARKER = "---DISK---"
# The fixed probe is owned by runtime; this module requests disk facts by
# value through Observer.poll, with no executable prefix to compose.

# Docker's own row names in `docker system df`'s default table — matched by
# PREFIX rather than fixed column positions, because two of the four names
# ("Local Volumes", "Build Cache") contain a space and a naive whitespace
# split shifts every column after it.
_CACHE_ROW_TYPES = ("Local Volumes", "Build Cache", "Images", "Containers")


@dataclass(frozen=True, slots=True)
class DiskStats:
    """One filesystem's headroom. None when the probe could not read it —
    a box with no /srv (this Mac, a fresh dev machine) is not an error."""

    avail: str
    use_percent: str


@dataclass(frozen=True, slots=True)
class CacheRow:
    """One row of `docker system df`'s table: what kind of thing this is,
    and how much of it Docker could reclaim right now."""

    kind: str
    total: str
    active: str
    size: str
    reclaimable: str


@dataclass(frozen=True, slots=True)
class BoxStats:
    """One poll of the box's own health AND its runs.

    `runs` was added so `cassini stats` would not ship as a strictly
    NARROWER view than `cassini top` — box health with none of the "what is
    my run doing" info top already tracked was the wrong trade for a
    from-scratch textual rendering to make. It is the exact `dict[str,
    RunState]` `top.snapshot()`/`top.rows()` already know how to turn into a
    table; stats.py does not re-derive any of that decision, only carries
    the same value top.py already produces.

    `error` is None on a normal poll. When set, `host`/`disk`/`cache`/`runs`
    are the documented zero/empty/None values below — never a partial mix
    of real and placeholder fields, so a reader cannot mistake an
    unreachable box for a suspiciously idle one.
    """

    host: HostStats
    disk: DiskStats | None
    cache: tuple[CacheRow, ...]
    runs: dict[str, RunState] = field(default_factory=dict)
    error: str | None = None
    # The poll's own verdict on itself, carried rather than re-derived. Without
    # it `cassini stats --once` answered `{"error": null, "runs": []}` for an
    # unreachable daemon -- byte-identical to a reachable-but-idle box, so no
    # consumer could tell them apart (cassini-ahb). `error` stays as it was: it
    # is the BOX/ssh fact, and ssh up with dockerd down is a real state.
    status: model.PollStatus | None = None


# The documented stand-in for "could not poll at all" — cores=0 (never a
# real reading; host_stats()'s own floor is 1) is what makes an unreachable
# box distinguishable from a reachable one reporting nothing.
_UNREACHABLE = HostStats(cores=0, load1=0.0, load5=0.0, mem_total_gb=0.0, mem_used_gb=0.0, psi_cpu=None)


def parse_disk(out: str) -> DiskStats | None:
    """`df -h`'s one data line, or None if the probe found nothing to parse.

    None on anything short of a full row rather than guessing at partial
    data — a filesystem this box does not have is a fact, not a zero. The
    Use% column is the sanity check: `df`'s own probe suppresses stderr
    (`2>/dev/null`), but a parser that only counted fields would still read
    an unrelated error line landing on stdout as data — Use% is the one
    column real `df -h` output always ends a data row with, and an error
    message will not happen to.
    """
    parts = out.split()
    if len(parts) < 5 or not parts[4].endswith("%"):
        return None
    return DiskStats(avail=parts[3], use_percent=parts[4])


def parse_system_df(out: str) -> tuple[CacheRow, ...]:
    """`docker system df`'s default table, row by row.

    Silently skips any line matching none of the four known row names —
    forward-compatible with a docker version that adds a fifth kind, rather
    than crashing the whole snapshot over one row this parser does not know.
    """
    rows: list[CacheRow] = []
    for line in out.splitlines():
        for kind in _CACHE_ROW_TYPES:
            if not line.startswith(kind):
                continue
            rest = line[len(kind) :].split()
            if len(rest) < 3:
                break
            total, active, size = rest[0], rest[1], rest[2]
            reclaimable = " ".join(rest[3:])
            rows.append(CacheRow(kind=kind, total=total, active=active, size=size, reclaimable=reclaimable))
            break
    return tuple(rows)


def box_stats(observer: daemon.Observer) -> BoxStats:
    """One poll of the box's health, and of its runs.

    Two ssh round trips, not three (cassini-mkz: measured live at 3.50s
    across three — "it takes full 6+ seconds to load cassini stats. WTF?").
    Host + runs + disk all ride ONE combined call through
    state.poll_with(), the same combining mechanism top.snapshot() itself
    is built on (top.py's own comment: "the monitor wants /proc AND the
    containers; two commands over one connection beats two connections").
    The disk probe is plain shell (`df`), the same safety category as the
    /proc probe already living in that combined call — reusing
    the fixed runtime host probe rather than a second copy of the same idea, so the two
    cannot drift into two slightly different host probes.

    `docker system df` stays a SEPARATE call through state.system_df(), with
    the observer the invocation built and handed here (cassini-ry7g.3)
    rather than folded into that same round
    trip — collapsing it in would mean shelling out to a bare `docker`
    binary trusting whatever context is ambient on the box for whoever runs
    this, the same class of bug cassini-dh6 fixed this session. Correctness
    over one more saved round trip, unchanged from before.

    Never raises FOR AN ENVIRONMENTAL FAILURE. `cassini stats` is a
    long-running monitor, not a one-shot command — the whole point is
    watching across the exact moments something goes wrong, so crashing on
    the FIRST daemon hiccup (a network blip, box reboot, dockerd restart) is
    worse than any clutter it could show instead. Same discipline as
    main.py's reconcile() ("a monitor that crashes when the daemon is
    unreachable is worse than one that admits it does not know") and
    reap_expired()'s courtesy contract (cassini-qay.9/.26), here for the
    first time on a READ path.

    It DOES raise for a bug in this function's own local parsing
    (top.parse_host, parse_disk, parse_system_df) — cassini-lzgr/AR-05: the
    try below used to wrap all five calls in one bare `except Exception`, so
    a `TypeError` in local parsing rendered as "could not reach the daemon",
    the exact confident-wrong-answer class this file otherwise exists to
    prevent. A cassini bug and a box-side failure are different failure
    modes and must surface differently: the former as a traceback, the
    latter as this function's own honest UNKNOWN result below.

    Caught live, not theorised: identity.docker_socket() (the resolver
    behind every one of runtime's daemon calls) raises uncaught on an
    unreachable box — cassini-qay.33, filed separately since it is a
    project-wide gap this function's callers should not have to route
    around individually forever. This is the local defence for the one
    caller that cannot afford to wait for that fix to land.
    """
    try:
        head, status = state.poll_with(observer, include_disk=True)
        if not head.strip():
            # state.poll_with's own _run_remote call is check=False — it
            # never raises, so a transport-level failure (unreachable host,
            # ssh can't even connect) comes back as a plain empty string,
            # not an exception. Left unchecked, top.parse_host("") floors
            # cores to 1 and reports a plausible-looking idle host instead
            # of admitting the poll never happened at all (cassini-qay.33:
            # this used to be masked by identity.docker_socket() crashing
            # first, on the SAME unreachable box, before poll_with ever
            # got a chance to return its own empty reply).
            raise RuntimeError("empty probe reply — box unreachable or daemon down")
    except Exception as exc:
        # Narrowed to the two calls that can fail for an ENVIRONMENTAL
        # (box-reachability) reason — state.poll_with above, state.system_df
        # below. top.parse_host/parse_disk/parse_system_df are pure LOCAL
        # parsing and live OUTSIDE this try on purpose (cassini-lzgr/AR-05):
        # a bug there must surface as a cassini traceback, never as a claim
        # about the box. UNKNOWN, not NO — a caught exception here is an
        # admission the poll could not be taken, not a confirmed negative
        # (model.Reading's own docstring), and observed_at is a named
        # sentinel rather than a fabricated payload whose .value would raise
        # later on whoever reads it.
        unknown = model.PollStatus(
            reachable=model.Reading.UNKNOWN,
            poll_complete=model.Reading.UNKNOWN,
            container_census=-1,
            observed_at=model.UNKNOWN_DAEMON_TIME,
            runs={},
        )
        return BoxStats(host=_UNREACHABLE, disk=None, cache=(), runs={}, error=str(exc), status=unknown)

    host_part, _, disk_part = head.partition(_DISK_MARKER)
    host = top.parse_host(host_part)
    disk = parse_disk(disk_part)
    try:
        df_raw = state.system_df(observer)
    except Exception as exc:
        unknown = model.PollStatus(
            reachable=model.Reading.UNKNOWN,
            poll_complete=model.Reading.UNKNOWN,
            container_census=-1,
            observed_at=model.UNKNOWN_DAEMON_TIME,
            runs={},
        )
        return BoxStats(host=_UNREACHABLE, disk=None, cache=(), runs={}, error=str(exc), status=unknown)
    cache = parse_system_df(df_raw)
    return BoxStats(host=host, disk=disk, cache=cache, runs=status.runs, status=status)


def as_json(stats: BoxStats) -> str:
    """Machine-readable form, matching `top.as_json`'s shape: a plain
    function over already-fetched data, so both the live view and a piped
    consumer render the exact same snapshot.

    `runs` is lifted straight out of top.as_json(stats.host, stats.runs)
    rather than re-mapping RunState's eleven-odd fields a second time here —
    the field list is top.py's own, and a second hand-written copy of it is
    exactly the kind of second source of truth top.py's own docstrings keep
    naming as the thing to avoid. A piped consumer of `cassini stats --once`
    sees the identical run shape a piped consumer of `cassini top --once`
    already gets.
    """
    status = stats.status or model.PollStatus(
        reachable=model.Reading.UNKNOWN,
        poll_complete=model.Reading.UNKNOWN,
        container_census=-1,
        observed_at=model.UNKNOWN_DAEMON_TIME,
        runs=stats.runs,
    )
    top_payload = json.loads(top.as_json(stats.host, status))
    top_runs = top_payload["runs"]
    return json.dumps(
        {
            "ts": int(time.time()),
            "error": stats.error,
            # The same three keys, with the same names and the same tri-state
            # vocabulary, as `top --once`. Two sibling payloads that disagree
            # about how to say "I could not reach the daemon" is the drift this
            # epic's invariant forbids -- the key name `error` was already
            # unified across them while its VALUE never was.
            "reachable": status.reachable.value,
            "poll_complete": status.poll_complete.value,
            # cassini-ao30: "container_census", matching top.as_json()'s own
            # rename -- see its own comment for why "claimed" was replaced.
            "container_census": status.container_census,
            # Lifted from the same top.as_json() payload the three keys above
            # already come from, not recomputed here — the capacity-vs-cores
            # check is top.py's own (see its capacity_error docstring), and a
            # second copy of it would be exactly the drift this module's other
            # lifted keys already avoid. Was missing entirely (cassini-vzdq):
            # `cassini top --once` surfaced a claimed>cores sanity warning
            # that `cassini stats --once` — the command the original report
            # actually used — silently dropped.
            "capacity_error": top_payload["capacity_error"],
            # Lifted for the same reason (cassini-tjzo): memory held by
            # containers no daemon manages is the answer to "is the box itself
            # okay" when it is not, and this is the command that asks it.
            "unmanaged_containers": top_payload["unmanaged_containers"],
            "host": {
                # cassini-ns3d, the same two keys `top --once` now carries, in
                # the same place and with the same names -- two sibling
                # payloads that disagree about how to say "which box" is the
                # drift this module's other shared keys already avoid.
                #
                # Called directly rather than lifted out of `top_payload` like
                # `runs`/`slots`/`capacity_error` above, and the difference is
                # the point: those are lifted because they carry top.py's own
                # LOGIC (the busy-count rule, the census heuristic) and a
                # second hand-written copy would drift from it. These two are
                # the shared primitive itself -- there is no logic to copy, so
                # calling runtime here IS the single source of truth, exactly
                # as this function already calls into `stats.host` for the
                # readings rather than lifting those.
                "name": runtime.host(),
                "source": runtime.host_source(),
                "cores": stats.host.cores,
                "load1": stats.host.load1,
                "load5": stats.host.load5,
                "mem_total_gb": stats.host.mem_total_gb,
                "mem_used_gb": stats.host.mem_used_gb,
                "psi_cpu": stats.host.psi_cpu,
            },
            "disk": (
                None if stats.disk is None else {"avail": stats.disk.avail, "use_percent": stats.disk.use_percent}
            ),
            "cache": [
                {"kind": c.kind, "total": c.total, "active": c.active, "size": c.size, "reclaimable": c.reclaimable}
                for c in stats.cache
            ],
            "runs": top_runs,
            # Lifted from the same top.as_json() payload `runs` already comes
            # from, not recomputed here — the busy-count logic (phase is not
            # IDLE) is top.py's own, and a second hand-written copy of it is
            # the same second-source-of-truth risk `runs` above already
            # avoids. Was missing entirely (cassini-w0va): a consumer of
            # `cassini stats --once` had to special-case "does this payload
            # have a `slots` key" that a consumer of `cassini top --once`
            # never did, even though both describe the exact same poll.
            "slots": top_payload["slots"],
        },
        indent=2,
    )
