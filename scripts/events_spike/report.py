"""cassini-7d5r.1's report: the spike's log, turned into the verdict's numbers.

Reads the logs `subscriber.py` wrote (each base path with its rotated
siblings, oldest first) and prints one numbered answer per question the bead
asks, per box and summed:

  Q1  start/die/destroy transitions events saw: how many the next poll
      reported, how many only a later poll did, how many no poll did, and how
      many have no poll after them yet;
  Q2  polls that did not come back complete, how many of them while the event
      stream was unbroken, and how many containers the event view held that
      those polls lacked;
  Q3  supervisor exits (a die on a `cassini.role=supervisor` container): which
      poll first witnessed each, and how long each went unwitnessed. The
      spike's poll stands in for "the next status call"; its spacing is
      printed beside the answer;
  Q4  the lag from a die event to the first poll that showed the container
      exited.

and then the other direction, which runtime-state.md asks to separate: changes
two complete polls show with no event for them, split by whether the stream
was unbroken or by the cause of the gap it was in. A gap is a daemon restart
(dockerd's pid or start time changed, or a reconnect could not reach the
daemon: cassini-tjzo's case, which neither side can see), a subscriber down
(the subscriber restarted), or a stream drop (neither).

The report opens with what it could not read: torn lines, lines docker printed
that are not JSON, event records missing Type, Action, Actor.ID or timeNano,
duplicates a replay re-sent. A first real log with any of those above zero
means the event shape is not the one this file reads (moby's events.Message,
pinned in tests/test_events_spike_report.py).

## The rules it applies

- A container is in cassini's view when `state._group()` would attribute it: a
  `cassini.wid` label, or a compose working_dir under a cassini root
  (`model.wid_from_workdir`, which honours REMOTE_TEST_BASE where this runs).
  Events outside the view are counted and never scored; the poll records only
  containers inside it.
- "The next poll" is the first one that STARTED after the event, on the box's
  clock, which is the daemon's: the subscriber runs on the box. The report
  prints the largest difference between a poll's end on that clock and the
  daemon's own time, so a violated assumption shows as a number.
- A poll witnesses a start when it shows the container started no earlier than
  the event (1 s tolerance), a die when it shows it exited no earlier than the
  event, and a destroy when it is complete and does not list it: a row missing
  from an incomplete poll proves nothing. A failed, unreachable or timed-out
  poll witnesses nothing. A start is superseded by the container's destroy,
  and a die by its next start or its destroy; a transition no poll witnessed
  before it was superseded was never reported.
- Lags are measured on the daemon's clock: the noticing poll's observed_at
  minus the event's timeNano. Percentiles are nearest-rank.
- A skipped tick is not a poll, and a timed-out poll's late answer (marked
  abandoned) is ignored: the timeout already counted it.

## Run

    uv run python -m scripts.events_spike.report LOG [LOG ...] [--json]

from the repository, or `python report.py LOG` beside subscriber.py on a box,
under the box's cassini (`~/.local/share/uv/tools/cassini/bin/python`).
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import pairwise
from pathlib import Path
from typing import Any

from cassini import labels, model

# The subscriber owns the log's format. Run as a file (on a box, beside it),
# the sibling is the one that wrote the log, even where an editable cassini
# install also puts a checkout's scripts/ on the path.
if __package__:
    from scripts.events_spike import subscriber as spike
else:
    import subscriber as spike  # type: ignore[no-redef]

TOLERANCE_NS = 1_000_000_000
TRANSITIONS = ("start", "die", "destroy")
OUTCOMES = ("next_poll", "later_poll", "never", "unscored")
# Worst first: a window that touches several gaps takes the worst one's name.
CAUSES = ("daemon_restart", "subscriber_down", "stream_drop")
REVERSE = ("appeared_without_create", "vanished_without_destroy", "stopped_without_die", "started_without_start")
_REVERSE_SAID = {
    "appeared_without_create": "appeared with no create or start event",
    "vanished_without_destroy": "vanished with no destroy event",
    "stopped_without_die": "stopped with no die event",
    "started_without_start": "started or restarted with no start event",
}
STATUSES = ("complete", "incomplete", "unknown", "unreachable", "failed", "timed_out")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# What supersedes a transition: after these, no poll can show it any more.
_SUPERSEDED_BY = {"start": ("destroy",), "die": ("start", "restart", "destroy"), "destroy": ()}


def _ns(when: datetime) -> int:
    return (when - _EPOCH) // timedelta(microseconds=1) * 1000


def _iso_ns(raw: object) -> int | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return _ns(when if when.tzinfo else when.replace(tzinfo=timezone.utc))


def _daemon_ns(raw: object) -> int | None:
    parsed = model.parse_docker_time(raw if isinstance(raw, str) else None)
    return None if parsed is None else _ns(parsed)


@dataclass(frozen=True)
class Event:
    t: int
    type: str
    action: str
    id: str
    attrs: Mapping[str, str]
    replayed: bool

    @property
    def short(self) -> str:
        return self.id[:12]


@dataclass(frozen=True)
class Row:
    running: bool
    started_ns: int | None
    finished_ns: int | None


@dataclass(frozen=True)
class Poll:
    t_start: int
    t_end: int
    observed: int | None
    status: str
    census: int | None
    rows: dict[str, Row]

    @property
    def usable(self) -> bool:
        return self.status in ("complete", "incomplete", "unknown")

    @property
    def noticed_at(self) -> int:
        return self.observed if self.observed is not None else self.t_end


@dataclass(frozen=True)
class Interval:
    """A stretch the event stream was connected."""

    start: int
    end: int
    dockerd: tuple[object, object] | None
    failed_attempts: int


@dataclass(frozen=True)
class Gap:
    start: int
    end: int
    cause: str


@dataclass
class Log:
    records: list[dict[str, Any]]
    torn_lines: int


def read(paths: Iterable[Path]) -> Log:
    """Every record of the given files, in file order; a line that is not a
    record (a write the process was killed in) is counted, not dropped quietly."""
    records: list[dict[str, Any]] = []
    torn = 0
    for path in paths:
        with Path(path).open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    torn += 1
                    continue
                if isinstance(record, dict) and isinstance(record.get("t"), str):
                    records.append(record)
                else:
                    torn += 1
    return Log(records, torn)


def in_cassini_view(attributes: Mapping[str, str]) -> bool:
    """Whether cassini's poll would attribute this container to a run: the two
    attributions `state._group()` makes, through the functions it calls."""
    if labels.parse({str(k): str(v) for k, v in attributes.items()}).wid:
        return True
    return model.wid_from_workdir(str(attributes.get(model.COMPOSE_WORKDIR, ""))) is not None


def _event(payload: object, replayed: bool) -> Event | None:
    if not isinstance(payload, dict):
        return None
    actor = payload.get("Actor")
    stamp = payload.get("timeNano")
    if not isinstance(actor, dict) or not isinstance(stamp, int):
        return None
    kind, action, ident = payload.get("Type"), payload.get("Action"), actor.get("ID")
    if not (isinstance(kind, str) and isinstance(action, str) and isinstance(ident, str) and ident):
        return None
    attrs = actor.get("Attributes") if isinstance(actor.get("Attributes"), dict) else {}
    return Event(stamp, kind, action, ident, attrs, bool(replayed))


def _poll_status(record: Mapping[str, Any]) -> str:
    if record.get("timed_out"):
        return "timed_out"
    if "error" in record:
        return "failed"
    if record.get("reachable") != model.Reading.YES.value:
        return "unreachable"
    complete = record.get("complete")
    if complete == model.Reading.YES.value:
        return "complete"
    if complete == model.Reading.NO.value:
        return "incomplete"
    return "unknown"


def _poll(record: Mapping[str, Any]) -> Poll | None:
    start, end = record.get("t_start_ns"), record.get("t_end_ns")
    if not isinstance(start, int) or not isinstance(end, int):
        return None
    status = _poll_status(record)
    rows: dict[str, Row] = {}
    if status in ("complete", "incomplete", "unknown"):
        for r in record.get("containers") or []:
            if isinstance(r, dict) and isinstance(r.get("id"), str):
                rows[r["id"][:12]] = Row(
                    bool(r.get("running")), _iso_ns(r.get("started_at")), _iso_ns(r.get("finished_at"))
                )
    census = record.get("census")
    return Poll(
        start, end, _daemon_ns(record.get("observed_at")), status, census if isinstance(census, int) else None, rows
    )


def _identity(raw: object) -> tuple[object, object] | None:
    if not isinstance(raw, dict) or raw.get("pid") is None:
        return None
    return (raw.get("pid"), raw.get("start_ns"))


def _stats(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0, "min": None, "median": None, "p90": None, "max": None}
    v = sorted(values)

    def rank(q: float) -> float:
        return round(v[max(0, math.ceil(q * len(v)) - 1)], 3)

    return {"n": len(v), "min": round(v[0], 3), "median": rank(0.5), "p90": rank(0.9), "max": round(v[-1], 3)}


def _add(into: dict[str, Any], other: Mapping[str, Any]) -> None:
    for key, value in other.items():
        if isinstance(value, Mapping):
            _add(into.setdefault(key, {}), value)
        else:
            into[key] = into.get(key, 0) + value


@dataclass
class Analysis:
    """One log's numbers: counts that add up across boxes, and the raw samples
    every distribution is computed from, so two boxes combine exactly."""

    counts: dict[str, Any]
    samples: dict[str, list[float]]
    window_from: int | None
    window_to: int | None
    window_s: float
    clock_skew_s: float
    polls: list[Poll] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        c = self.counts

        def when(ns: int | None) -> str | None:
            return None if ns is None else datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).isoformat()

        spacing = _stats(self.samples["poll_spacing_s"])
        return {
            "window": {"from": when(self.window_from), "to": when(self.window_to), "seconds": round(self.window_s, 3)},
            "subscriber_starts": c["subscriber_starts"],
            "input": dict(c["input"]),
            "events": {
                "container_in_view": c["events"]["container_in_view"],
                "container_outside_view": c["events"]["container_outside_view"],
                "container_actions": dict(sorted(c["events"]["container_actions"].items())),
                "network": dict(sorted(c["events"]["network"].items())),
            },
            "gaps": {
                "count": sum(c["gaps"][cause]["count"] for cause in CAUSES),
                "seconds": round(sum(c["gaps"][cause]["seconds"] for cause in CAUSES), 3),
                **{
                    cause: {"count": c["gaps"][cause]["count"], "seconds": round(c["gaps"][cause]["seconds"], 3)}
                    for cause in CAUSES
                },
            },
            "polls": {
                "taken": sum(c["polls"][s] for s in STATUSES),
                **{s: c["polls"][s] for s in STATUSES},
                "skipped": c["polls"]["skipped"],
                "spacing_s": spacing,
                "clock_skew_s": round(self.clock_skew_s, 3),
            },
            "q1": {
                "total": sum(c["q1"][o] for o in OUTCOMES),
                **{o: c["q1"][o] for o in OUTCOMES},
                "by_action": {a: {o: c["q1_by_action"][a][o] for o in OUTCOMES} for a in TRANSITIONS},
            },
            "q2": {
                "not_complete": sum(c["q2"]["by_status"].values()),
                "by_status": dict(sorted(c["q2"]["by_status"].items())),
                "stream_unbroken": c["q2"]["stream_unbroken"],
                "containers_events_held": c["q2"]["containers_events_held"],
            },
            "q3": {
                "exits": sum(c["q3"][o] for o in OUTCOMES),
                **{o: c["q3"][o] for o in OUTCOMES},
                "unwitnessed_s": _stats(self.samples["q3_unwitnessed_s"]),
                "poll_spacing_s": spacing["median"],
            },
            "q4": {
                "dies": sum(c["q4"][o] for o in OUTCOMES),
                "noticed": c["q4"]["next_poll"] + c["q4"]["later_poll"],
                "never": c["q4"]["never"],
                "unscored": c["q4"]["unscored"],
                "lag_s": _stats(self.samples["q4_lag_s"]),
            },
            "reverse": {k: {cause: c["reverse"][k][cause] for cause in ("unbroken", *CAUSES)} for k in REVERSE},
        }


def _empty_counts() -> dict[str, Any]:
    return {
        "subscriber_starts": 0,
        "input": {
            "torn_lines": 0,
            "unparsed_lines": 0,
            "malformed_events": 0,
            "duplicate_events": 0,
            "replayed_events": 0,
        },
        "events": {"container_in_view": 0, "container_outside_view": 0, "container_actions": {}, "network": {}},
        "gaps": {cause: {"count": 0, "seconds": 0.0} for cause in CAUSES},
        "polls": {**{s: 0 for s in STATUSES}, "skipped": 0},
        "q1": {o: 0 for o in OUTCOMES},
        "q1_by_action": {a: {o: 0 for o in OUTCOMES} for a in TRANSITIONS},
        "q2": {"by_status": {}, "stream_unbroken": 0, "containers_events_held": 0},
        "q3": {o: 0 for o in OUTCOMES},
        "q4": {o: 0 for o in OUTCOMES},
        "reverse": {k: {cause: 0 for cause in ("unbroken", *CAUSES)} for k in REVERSE},
    }


def _coverage(records: Sequence[Mapping[str, Any]]) -> tuple[list[Interval], list[int], list[int], int | None]:
    """The stretches the stream was connected, in file order, and the times
    of every subscriber start and every reconnect that never connected."""
    intervals: list[Interval] = []
    hellos: list[int] = []
    unreached: list[int] = []
    opened: tuple[int, tuple[object, object] | None, int] | None = None
    last_at: int | None = None
    for record in records:
        kind, at = record["t"], record.get("at_ns")
        if kind == spike.HELLO:
            if opened is not None and last_at is not None:
                intervals.append(Interval(opened[0], last_at, opened[1], opened[2]))
            opened = None
            if isinstance(at, int):
                hellos.append(at)
        elif kind == spike.STREAM_OPEN:
            start = record.get("spawned_ns", at)
            if opened is not None and isinstance(at, int):
                intervals.append(Interval(opened[0], at, opened[1], opened[2]))
            if isinstance(start, int):
                opened = (start, _identity(record.get("dockerd")), int(record.get("failed_attempts") or 0))
        elif kind == spike.STREAM_CLOSED:
            if not record.get("connected", True):
                if isinstance(at, int):
                    unreached.append(at)
            elif opened is not None and isinstance(at, int):
                intervals.append(Interval(opened[0], at, opened[1], opened[2]))
                opened = None
        if isinstance(at, int):
            last_at = at
    if opened is not None and last_at is not None:
        intervals.append(Interval(opened[0], last_at, opened[1], opened[2]))
    return intervals, hellos, unreached, last_at


def _gaps(intervals: Sequence[Interval], hellos: Sequence[int], unreached: Sequence[int], end: int | None) -> list[Gap]:
    def cause(start: int, stop: int, before: Interval, after: Interval | None) -> str:
        changed = after is not None and None not in (before.dockerd, after.dockerd) and before.dockerd != after.dockerd
        if changed or (after is not None and after.failed_attempts > 0) or any(start <= u <= stop for u in unreached):
            return "daemon_restart"
        if any(start < h <= stop for h in hellos):
            return "subscriber_down"
        return "stream_drop"

    gaps = []
    for before, after in pairwise(intervals):
        if after.start > before.end:
            gaps.append(Gap(before.end, after.start, cause(before.end, after.start, before, after)))
    if intervals and end is not None and end > intervals[-1].end:
        gaps.append(Gap(intervals[-1].end, end, cause(intervals[-1].end, end, intervals[-1], None)))
    return gaps


def analyse(log: Log) -> Analysis:
    counts = _empty_counts()
    samples: dict[str, list[float]] = {"poll_spacing_s": [], "q3_unwitnessed_s": [], "q4_lag_s": []}
    records = log.records
    counts["input"]["torn_lines"] = log.torn_lines

    # -- the stream, and the gaps in it ---------------------------------------
    intervals, hellos, unreached, last_at = _coverage(records)
    counts["subscriber_starts"] = len(hellos)
    gaps = _gaps(intervals, hellos, unreached, last_at)
    for gap in gaps:
        counts["gaps"][gap.cause]["count"] += 1
        counts["gaps"][gap.cause]["seconds"] += (gap.end - gap.start) / 1e9
    window_from = intervals[0].start if intervals else None
    window_s = 0.0 if window_from is None or last_at is None else (last_at - window_from) / 1e9

    def covered(lo: int, hi: int) -> bool:
        return any(i.start <= lo and hi <= i.end for i in intervals)

    def state_of(lo: int, hi: int) -> str:
        """`unbroken`, or the worst cause among the gaps the window touches."""
        if covered(lo, hi):
            return "unbroken"
        touched = {g.cause for g in gaps if g.start < hi and g.end > lo}
        return next((c for c in CAUSES if c in touched), "subscriber_down")

    # -- events -----------------------------------------------------------------
    events: list[Event] = []
    seen: set[tuple[int, str, str, str]] = set()
    for record in records:
        if record["t"] == spike.UNPARSED:
            counts["input"]["unparsed_lines"] += 1
        if record["t"] != spike.EVENT:
            continue
        ev = _event(record.get("event"), bool(record.get("replayed")))
        if ev is None:
            counts["input"]["malformed_events"] += 1
            continue
        key = (ev.t, ev.type, ev.action, ev.id)
        if key in seen:
            counts["input"]["duplicate_events"] += 1
            continue
        seen.add(key)
        counts["input"]["replayed_events"] += ev.replayed
        events.append(ev)
    events.sort(key=lambda e: e.t)
    containers = [e for e in events if e.type == "container"]
    by_container: dict[str, list[Event]] = defaultdict(list)
    for ev in containers:
        by_container[ev.short].append(ev)
    in_view = [e for e in containers if in_cassini_view(e.attrs)]
    counts["events"]["container_in_view"] = len(in_view)
    counts["events"]["container_outside_view"] = len(containers) - len(in_view)
    counts["events"]["container_actions"] = dict(Counter(e.action for e in in_view))
    counts["events"]["network"] = dict(Counter(e.action for e in events if e.type == "network"))

    # -- polls ------------------------------------------------------------------
    polls: list[Poll] = []
    for record in records:
        if record["t"] != spike.POLL or record.get("abandoned"):
            continue
        if record.get("skipped"):
            counts["polls"]["skipped"] += 1
            continue
        poll = _poll(record)
        if poll is not None:
            polls.append(poll)
            counts["polls"][poll.status] += 1
    polls.sort(key=lambda p: p.t_start)
    starts = [p.t_start for p in polls]
    samples["poll_spacing_s"] = [(b - a) / 1e9 for a, b in pairwise(starts)]
    skews = [abs(p.observed - p.t_end) / 1e9 for p in polls if p.observed is not None]
    clock_skew_s = max(skews, default=0.0)

    # -- Q1, Q3, Q4: each transition against the polls after it ---------------
    def witnessed(poll: Poll, ev: Event) -> bool:
        if not poll.usable:
            return False
        if ev.action == "destroy":
            return poll.status == "complete" and ev.short not in poll.rows
        row = poll.rows.get(ev.short)
        if row is None:
            return False
        if ev.action == "start":
            return row.started_ns is not None and row.started_ns >= ev.t - TOLERANCE_NS
        return not row.running and row.finished_ns is not None and row.finished_ns >= ev.t - TOLERANCE_NS

    def superseded_at(ev: Event) -> int | None:
        follows = _SUPERSEDED_BY[ev.action]
        return next((e.t for e in by_container[ev.short] if e.t > ev.t and e.action in follows), None)

    # usable_from[i]: whether any poll from the i-th on could witness anything.
    usable_from = [False] * (len(polls) + 1)
    for i in range(len(polls) - 1, -1, -1):
        usable_from[i] = polls[i].usable or usable_from[i + 1]

    def score(ev: Event) -> tuple[str, float | None]:
        first = bisect.bisect_right(starts, ev.t)
        if first == len(polls):
            return "unscored", None
        cut = superseded_at(ev)
        for i in range(first, len(polls)):
            poll = polls[i]
            if cut is not None and poll.t_start >= cut:
                break
            if witnessed(poll, ev):
                return ("next_poll" if i == first else "later_poll"), (poll.noticed_at - ev.t) / 1e9
        if cut is not None or usable_from[first]:
            return "never", None
        return "unscored", None

    for ev in in_view:
        if ev.action not in TRANSITIONS:
            continue
        outcome, lag = score(ev)
        counts["q1"][outcome] += 1
        counts["q1_by_action"][ev.action][outcome] += 1
        if ev.action != "die":
            continue
        counts["q4"][outcome] += 1
        if lag is not None:
            samples["q4_lag_s"].append(lag)
        if labels.parse({str(k): str(v) for k, v in ev.attrs.items()}).role is labels.Role.SUPERVISOR:
            counts["q3"][outcome] += 1
            if lag is not None:
                samples["q3_unwitnessed_s"].append(lag)

    # -- Q2: polls that did not come back complete ------------------------------
    def event_view_at(t: int) -> set[str]:
        """The containers the event stream implies at `t`: the last complete
        poll before it, changed by the in-view events since."""
        base = next((p for p in reversed(polls) if p.status == "complete" and p.t_start < t), None)
        held = set(base.rows) if base is not None else set()
        since = base.t_start if base is not None else -1
        for ev in in_view:
            if since < ev.t < t:
                if ev.action in ("create", "start"):
                    held.add(ev.short)
                elif ev.action == "destroy":
                    held.discard(ev.short)
        return held

    for i, poll in enumerate(polls):
        if poll.status == "complete":
            continue
        by_status = counts["q2"]["by_status"]
        by_status[poll.status] = by_status.get(poll.status, 0) + 1
        lo = polls[i - 1].t_start if i else (window_from if window_from is not None else poll.t_start)
        if covered(lo, poll.t_end):
            counts["q2"]["stream_unbroken"] += 1
            counts["q2"]["containers_events_held"] += len(event_view_at(poll.t_start) - set(poll.rows))

    # -- the other direction: complete polls that changed with no event ---------
    complete = [p for p in polls if p.status == "complete" and window_from is not None and p.t_start >= window_from]
    for a, b in pairwise(complete):
        lo, hi = a.t_start, b.t_end

        def had(cid: str, actions: tuple[str, ...], lo: int = lo, hi: int = hi) -> bool:
            return any(lo < e.t <= hi and e.action in actions for e in by_container.get(cid, ()))

        found: list[str] = []
        found += ["vanished_without_destroy" for cid in a.rows.keys() - b.rows.keys() if not had(cid, ("destroy",))]
        found += [
            "appeared_without_create" for cid in b.rows.keys() - a.rows.keys() if not had(cid, ("create", "start"))
        ]
        for cid in a.rows.keys() & b.rows.keys():
            ra, rb = a.rows[cid], b.rows[cid]
            if ra.running and not rb.running and not had(cid, ("die",)):
                found.append("stopped_without_die")
            restarted = rb.running and (
                not ra.running
                or (
                    ra.started_ns is not None
                    and rb.started_ns is not None
                    and rb.started_ns > ra.started_ns + TOLERANCE_NS
                )
            )
            if restarted and not had(cid, ("start", "restart")):
                found.append("started_without_start")
        if found:
            where = state_of(lo, hi)
            for kind in found:
                counts["reverse"][kind][where] += 1

    return Analysis(counts, samples, window_from, last_at, window_s, clock_skew_s, polls)


def combine(analyses: Sequence[Analysis]) -> Analysis:
    """Several boxes summed. Each box's gaps and comparisons were computed on
    its own timeline; only the numbers are added."""
    counts = _empty_counts()
    samples: dict[str, list[float]] = {"poll_spacing_s": [], "q3_unwitnessed_s": [], "q4_lag_s": []}
    for one in analyses:
        _add(counts, one.counts)
        for key, values in one.samples.items():
            samples[key] += values
    froms = [a.window_from for a in analyses if a.window_from is not None]
    tos = [a.window_to for a in analyses if a.window_to is not None]
    return Analysis(
        counts,
        samples,
        min(froms, default=None),
        max(tos, default=None),
        sum(a.window_s for a in analyses),
        max((a.clock_skew_s for a in analyses), default=0.0),
        [p for a in analyses for p in a.polls],
    )


def _seconds(stats: Mapping[str, Any], *keys: str) -> str:
    if not stats["n"]:
        return "no samples"
    return ", ".join(f"{k} {stats[k]:g} s" for k in keys)


def render(name: str, analysis: Analysis) -> str:
    d = analysis.as_dict()
    i, ev, po, gp = d["input"], d["events"], d["polls"], d["gaps"]
    q1, q2, q3, q4 = d["q1"], d["q2"], d["q3"], d["q4"]
    network = ", ".join(f"{a} {n}" for a, n in ev["network"].items()) or "none"
    by_action = "  ".join(
        f"{a} {q1['by_action'][a]['next_poll']}/{q1['by_action'][a]['later_poll']}/"
        f"{q1['by_action'][a]['never']}/{q1['by_action'][a]['unscored']}"
        for a in TRANSITIONS
    )
    not_complete = ", ".join(f"{n} {s.replace('_', ' ')}" for s, n in q2["by_status"].items()) or "none"
    lines = [
        f"cassini-7d5r.1 divergence report: {name}",
        f"  window {d['window']['from']} .. {d['window']['to']} ({d['window']['seconds'] / 3600:.1f} h); "
        f"subscriber started {d['subscriber_starts']} times",
        f"  could not read: {i['torn_lines']} torn lines, {i['unparsed_lines']} lines docker printed that are not "
        f"JSON, {i['malformed_events']} events missing Type/Action/Actor.ID/timeNano; "
        f"{i['duplicate_events']} duplicates dropped, {i['replayed_events']} events recovered by a replay",
        f"  events: {ev['container_in_view']} container events in cassini's view, "
        f"{ev['container_outside_view']} outside it (not scored), network: {network}",
        f"  polls: {po['taken']} taken ({po['complete']} complete, {po['incomplete']} incomplete, "
        f"{po['unknown']} census unknown, {po['unreachable']} unreachable, {po['failed']} failed, "
        f"{po['timed_out']} timed out), {po['skipped']} ticks skipped; spacing "
        f"{_seconds(po['spacing_s'], 'median', 'max')}; largest wall/daemon clock difference {po['clock_skew_s']:g} s",
        f"  stream gaps: {gp['count']}, {gp['seconds']:g} s ("
        + ", ".join(f"{c.replace('_', ' ')} {gp[c]['count']}/{gp[c]['seconds']:g} s" for c in CAUSES)
        + ")",
        f"Q1 start/die/destroy transitions events saw: {q1['total']}; the next poll reported {q1['next_poll']}, "
        f"a later poll {q1['later_poll']}, no poll {q1['never']}, not yet scorable {q1['unscored']}",
        f"   by action (next/later/never/unscorable): {by_action}",
        f"Q2 polls that did not come back complete: {q2['not_complete']} ({not_complete}); with the event stream "
        f"unbroken: {q2['stream_unbroken']}; containers the event view held that those polls lacked: "
        f"{q2['containers_events_held']}",
        f"Q3 supervisor exits: {q3['exits']}; first witnessed by the next poll {q3['next_poll']}, a later poll "
        f"{q3['later_poll']}, no poll {q3['never']}, not yet scorable {q3['unscored']}; unwitnessed for "
        f"{_seconds(q3['unwitnessed_s'], 'median', 'p90', 'max')} (the spike's poll, every "
        f"{q3['poll_spacing_s'] if q3['poll_spacing_s'] is None else format(q3['poll_spacing_s'], 'g')} s, "
        "stands in for the next status call)",
        f"Q4 die events: {q4['dies']}; a poll noticed {q4['noticed']}, none did {q4['never']}, not yet scorable "
        f"{q4['unscored']}; lag {_seconds(q4['lag_s'], 'min', 'median', 'p90', 'max')}",
        "Reverse: changes two complete polls show with no event for them, by the stream's state",
    ]
    for kind in REVERSE:
        split = ", ".join(f"{c.replace('_', ' ')} {n}" for c, n in d["reverse"][kind].items())
        lines.append(f"   {_REVERSE_SAID[kind]}: {split}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="report.py", description=__doc__.splitlines()[0])
    parser.add_argument("logs", nargs="+", type=Path, help="a log's base path; its rotated siblings are read too")
    parser.add_argument("--json", action="store_true", help="print the numbers as JSON")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    analyses: dict[str, Analysis] = {}
    for base in args.logs:
        files = spike.log_files(base)
        if not files:
            print(f"report: no log at {base}", file=sys.stderr)
            return 2
        analyses[str(base)] = analyse(read(files))
    total = combine(list(analyses.values()))
    if args.json:
        payload = {"logs": {k: a.as_dict() for k, a in analyses.items()}, "total": total.as_dict()}
        print(json.dumps(payload, indent=2))
        return 0
    print("\n\n".join(render(name, a) for name, a in analyses.items()))
    if len(analyses) > 1:
        print("\n" + render("all logs, summed", total))
    return 0


if __name__ == "__main__":
    sys.exit(main())
