"""The only reader of live state. It asks Docker; it opens no files.

## The four definitions this replaces

    cassini/top.py:128        run_is_live()   pgrep .sa-run.sh + log mtime < 1800
    salesagent-remote-run:231 _run_is_live()  the same rule, rewritten in bash
    cassini/main.py:444       reconcile probe .sa-run.exit / pgrep / ABSENT
    salesagent-remote-run     the ATTACH heuristic

top.py's own comment says it "mirrors" the bash one — four hand-synchronised
copies of a rule that physically cannot import each other, because two of them
live inside strings piped into `ssh host python3 -`.

The drift between them is the epic's founding bug. A run orphaned by a host
kernel panic leaves `.sa-run.sh` and `sa-run.meta` on disk forever, because no
exit code is ever written. The moment any unrelated container touches the same
compose project name — a one-off slice, say — that stale metadata is
resurrected and displayed as `testing`, with whatever elapsed time happened to
be in the old file. Observed live: 78 minutes of elapsed on a 53-minute-old
boot.

A container either exists and is running, or it does not. That fact needs no
synchronising, and it leaves nothing behind for a later run to trip over.

## What this module may not do

No `open()`. No `pgrep`. No filesystem. If a question cannot be answered from
the daemon, this module does not answer it — `results.py` owns the past and
`sync.py` owns the input, and both are legitimately file-backed. A reader that
reaches for a file to fill a gap is how four definitions became four.

One file rides the poll, and it answers a question about the PAST, never about
NOW: an EXITED supervisor's own record, the manifest its run wrote
(cassini-i8uj, cassini-1hgf). Docker still answers whether anything is running
and what phase a run is in. The record answers only how a finished run ended:
whether its tests ran or it broke. It is read on the box inside the poll, so it
costs no round trip of its own, and it is used only when its run id matches the
supervisor's own label (`model.Observation.record`). sa-run.meta was the
opposite case: a file with no identity, answering a question about NOW.
"""

from __future__ import annotations

import contextlib
import enum
import json
import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from cassini import daemon, labels, model, reaper
from cassini.model import DaemonTime, Observation, RunState


@dataclass(frozen=True, slots=True)
class _Reading:
    """What ONE poll reply established, rows and verdict inseparable.

    Private: callers outside this module receive `model.PollStatus`, which adds
    the grouped runs. This is the same value before grouping, and it exists so
    that no code path between the parse and the caller can hold the rows
    without the verdict on them.
    """

    when: str
    observations: list[Observation]
    container_census: int
    complete: model.Reading
    reachable: model.Reading


def _root_kind(group: list[Observation]) -> labels.Kind | None:
    """Which mirror ROOT these containers' run directory sits under.

    Deliberately NOT `RunState.kind`, and the difference is the whole point.
    `RunState.kind` answers "what does this run SAY it is", reading the
    `cassini.kind` label first. That is the right answer for display and the
    wrong one for the grouping below, because the thing it gets compared against
    — a compose container carrying none of our labels — can only ever be placed
    by its DIRECTORY. Comparing a label against a directory is comparing two
    independent signals, and a run whose two signals disagreed would silently
    lose its own work container to an orphan row: the two-sources-of-truth shape
    this module keeps rediscovering, rebuilt inside the fix for it.

    So both sides of that comparison are derived from a path, by the one rule
    (`model.kind_from_workdir`), and disagreement is structurally impossible
    rather than merely unlikely.

    A supervisor's directory is in the `cassini.workdir` LABEL (lifecycle
    stamps it there); compose's `working_dir` is for the containers compose
    made. Both are consulted because a run key can hold either.
    """
    for c in group:
        for workdir in (c.cassini.workdir or "", c.compose_workdir):
            kind = model.kind_from_workdir(workdir)
            if kind is not None:
                return kind
    return None


def _kinds_agree(a: labels.Kind | None, b: labels.Kind | None) -> bool:
    """Whether two kinds are compatible — NOT whether they are equal.

    Silence is not disagreement. `None` means "this did not say", and a pooled
    container may only be kept away from a run when both ends actually named a
    kind and the names differ. Written out rather than inlined as `a is None or
    b is None or a is b` because the asymmetry is the whole point: the equality
    version of this test is the one that regressed cassini-loj.
    """
    return a is None or b is None or a is b


def _supervisor_finish(group: list[Observation]) -> datetime | None:
    """When this run's SUPERVISOR exited, or None when this poll cannot say --
    no supervisor in the group, one still running, or a timestamp Docker did
    not give (its zero time reads as None, `model.parse_docker_time`).

    The supervisor's clock, not the group's, because a supervisor's life
    EQUALS the run's (labels.Role.SUPERVISOR) -- that is the same fact
    `RunState.supervisor`'s own docstring is built on. The latest of them when
    a run key somehow holds several: the run was over when the last one was.

    None is "cannot decide", and every caller must treat it as such. It must
    never read as "finished long ago", which would let a poll that lost one
    field silently disown a run's real containers.

    No liveness test is spelled here, deliberately: `Observation.finished_at`
    is already None for a container that has not exited (Docker's own zero
    time, via `model.parse_docker_time`), so "still running" arrives as
    "cannot decide" through the same door as every other unknown. Re-deriving
    "is this supervisor live" by hand is the exact duplication
    `model.live_supervisors` exists to hold once (five hand-rolled copies, two
    of them wrong), and both callers below ask that question through it.
    """
    real = [f for f in (c.finished_at for c in group if c.is_supervisor) if f is not None]
    return max(real) if real else None


def _could_own(group: list[Observation], containers: list[Observation]) -> bool:
    """Whether the run `group` describes could own ANY container in
    `containers` -- i.e. whether their lifetimes could have overlapped.

    False only on proof: this run's supervisor is known to have exited at a
    known time, and every container in the bucket is known to have started
    after it. Anything less -- a live supervisor, an unknown finish, an
    unknown start -- is True, because this check exists to stop a corpse
    WEARING a stranger's stack, not to start dropping containers whenever a
    timestamp is missing (cassini-98i4 AC3; cassini-loj is the row that must
    survive it).

    ANY, not ALL: a bucket is pooled by workdir and can legitimately hold
    containers from more than one era of one worktree, and the alternative --
    refusing a run because SOME container in the bucket postdates it --
    would disown containers that are genuinely its own.

    A PREFERENCE, not a veto -- see its call site: when NO run of the worktree
    qualifies, the arbitration below is left exactly as it was rather than
    routed somewhere new. This poll cannot say who owns those containers, and
    saying so by inventing a different row would be a second guess dressed as
    an improvement.
    """
    if model.live_supervisors(group):
        return True
    finished = _supervisor_finish(group)
    if finished is None:
        return True
    return any(c.started_at is None or c.started_at <= finished for c in containers)


def _superseded_by(runs: dict[str, list[Observation]], wid_of: dict[str, str]) -> dict[str, str]:
    """run key -> the run id that DISPLACED it, for every run this one poll
    can prove was displaced (cassini-98i4 AC1).

    The proof, and it is all four parts together: this run's supervisor has
    exited at a known time; another run of the SAME worktree and the SAME kind
    exists in this same poll; that run's supervisor started after this one
    finished; and it is therefore holding the box directory this run was using
    (`<root>/<wid>`, reused for a worktree's entire lifetime) and will
    overwrite its manifest when it finishes.

    Same KIND is load-bearing: a full run and a slice of one worktree live
    under DIFFERENT box roots (cassini-zn0), so neither can take the other's
    directory, and reporting one as the other's displacer would re-report
    exactly the false conflict that ticket closed.

    Computed HERE rather than on RunState because it is a fact about SIBLING
    runs, and a RunState is one poll of one run -- it cannot see them. The
    earliest qualifying successor is named: the run that actually took the
    directory next, not whichever came last.
    """
    out: dict[str, str] = {}
    for key, group in runs.items():
        if model.live_supervisors(group):
            continue
        finished = _supervisor_finish(group)
        if finished is None:
            continue
        kind = _root_kind(group)
        successors = []
        for other, other_group in runs.items():
            if other == key or wid_of.get(other) != wid_of.get(key):
                continue
            if _root_kind(other_group) is not kind:
                continue
            started = min(
                (c.started_at for c in other_group if c.is_supervisor and c.started_at is not None),
                default=None,
            )
            if started is not None and started > finished:
                successors.append((started, other))
        if successors:
            _started, winner = min(successors)
            # The run id, not the run KEY: a key is `<wid>:<run id>`, and what
            # a reader needs is the identity `cassini status`/`stats` name runs
            # by. Read off the winner's own containers rather than split out of
            # the key, so this cannot drift from how the key was built.
            found = next((c.cassini.run_id for c in runs[winner] if c.cassini.run_id), None)
            if found:
                out[key] = found
    return out


def _group(daemon_time: str, found: list[Observation]) -> dict[str, RunState]:
    """Every container the box reported, grouped into RUNS.

    Keyed by run id, not by worktree. A worktree is a place; a run is an event,
    and restarting in the same place produces a second event that has to be
    distinguishable from the first — it was not, because the key was the place.
    The run id was already stamped on every supervisor; only this grouping
    ignored it.

    Three attributions, one pass over one fetch:

    - a container carrying `cassini.run-id` IS part of that run.
    - sidecars and networks are WORKTREE_SCOPED and carry no run id by design
      (labels.build refuses to stamp one, because they outlive any single run),
      so they join the worktree's current run.
    - the app's compose containers carry no label of ours at all, so they are
      attributed by RUN DIRECTORY. That signal is what made an old-path run
      visible, and what lets phase see the work: _PROVISIONING_PREFIXES names
      adcp-server, proxy and postgres and never saw them before.

    The bound is enforced, not avoided: the poll returns the whole box, and
    anything outside /srv/sa-runs is dropped here before it reaches a caller.
    """
    runs: dict[str, list[Observation]] = {}
    wid_of: dict[str, str] = {}
    # Keyed on wid AND KIND, because a wid alone does not name one run's worth
    # of anything: a full run and an ad-hoc slice of the SAME worktree are two
    # live supervisors sharing a wid, and that is the design working (Kind.RUN /
    # Kind.TEST over two mirror roots), not a conflict. Pooling them together
    # made `len(live) == 1` false by construction whenever both were up, so the
    # arbitration below reached its orphan branch for work whose owner was never
    # in doubt — a healthy full run's `tests` container reading as unattributed
    # because a slice happened to be running beside it (cassini-12bx, the
    # mechanism behind cassini-co7c's measured symptom).
    #
    # A None kind is a real member of this key, not a gap: sidecars and networks
    # are WORKTREE_SCOPED and carry no kind on purpose, and they are resolved
    # against every run of the worktree exactly as before.
    pool: dict[tuple[str, labels.Kind | None], list[Observation]] = {}

    for obs in found:
        wid = obs.cassini.wid
        if not wid:
            # Owned but unidentifiable. Skip rather than invent a key — a
            # fabricated identity in the module whose job is reporting facts is
            # worse than a missing one.
            continue
        rid = obs.cassini.run_id
        if rid:
            # Keyed on wid AND run id. A run id is a uuid4 and unique in
            # practice, but a key that merges two WORKTREES if it ever repeats
            # is exactly the coarse-identity failure this change exists to end
            # — one collision would hide a whole run.
            key = str(model.RunKey(wid, rid))
            runs.setdefault(key, []).append(obs)
            wid_of[key] = wid
        else:
            pool.setdefault((wid, _root_kind([obs])), []).append(obs)

    seen = [o for group in runs.values() for o in group]
    for obs in found:
        # BOTH mirror roots, via the one shared rule. This read the run root
        # ALONE until cassini-fudf, so a slice's compose containers (under
        # /srv/sa-tests/<wid>) were dropped here entirely -- which is the
        # mechanical reason state.is_live could not see half of a slice, and
        # why cassini-0rz is not merely a missing `kind` scope.
        wid = model.wid_from_workdir(obs.compose_workdir)
        if wid is None:
            continue  # another tenant's workload
        if wid and obs not in seen:
            # _root_kind, the SAME function the loop above keys with: the two
            # loops must agree on the key or the `obs not in bucket` check below
            # stops deduping — a container reachable from both would simply land
            # in two differently-keyed buckets and be counted twice.
            bucket = pool.setdefault((wid, _root_kind([obs])), [])
            if obs not in bucket:
                bucket.append(obs)

    grouped: dict[str, list[Observation]] = dict(runs)
    for (wid, kind), extra in pool.items():
        # The worktree's runs that could own THIS bucket. Two kinds separate a
        # run from a container only when BOTH are known and they differ — an
        # unknown kind is silence, not a third kind, and treating it as one
        # would narrow the candidate list on the strength of a fact nobody
        # stated. Both directions of that silence are real and neither is
        # hypothetical:
        #
        #   - the BUCKET's kind is None for furniture (sidecars and networks are
        #     WORKTREE_SCOPED, carry no kind by design, and belong to the
        #     worktree rather than to any one kind of run), so it stays eligible
        #     for every run — the pre-existing behaviour, unchanged.
        #   - the RUN's kind is None for a supervisor that recorded no workdir:
        #     `workdir=` is optional on lbl.build, so every supervisor predating
        #     that label is such a run and is still sitting in `docker ps -a`.
        #     Excluding those would have re-orphaned cassini-loj's work
        #     container into a phantom idle-WORKTREE row instead of the orphan
        #     row that bug exists to produce — caught by its own test.
        mine = [rid for rid in runs if wid_of[rid] == wid and _kinds_agree(kind, _root_kind(runs[rid]))]
        # cassini-98i4 AC3, and the narrowest possible form of it: a candidate
        # must be a run this bucket COULD have belonged to.
        #
        # Two runs reported `phase: failed` with a nine-service provisioning
        # string in which every service, postgres included, had exited 255 --
        # the shape of a torn-down stack, not of a stack that failed to start.
        # Those containers were not theirs. `remove_compose_stack()` had
        # already removed each corpse's OWN stack from the daemon, and what
        # the rows were wearing was a LATER run's -- pooled by workdir here,
        # carrying no run id of its own, and grafted onto whichever run key of
        # the worktree sorted most recent. An exited supervisor cannot own a
        # container that started after it finished, exactly as
        # `model.live_supervisors`'s own docstring says about a running one.
        #
        # Refuses on PROOF only: a run stays a candidate unless this poll shows
        # its supervisor finishing before every container in the bucket
        # started. An unreadable timestamp, an absent FinishedAt, a still-live
        # supervisor -- all keep today's attribution, because dropping a
        # genuine orphan into silence is the worse error (cassini-loj's row is
        # the thing that must not regress).
        #
        # A PREFERENCE, and the fallback is deliberate: when NOTHING this
        # worktree has could own the bucket, the arbitration below runs on the
        # full candidate list exactly as it did before. The bug this closes is
        # a corpse wearing ANOTHER VISIBLE RUN's stack -- there the displacer
        # is right here in the poll to be preferred instead. When no candidate
        # overlaps at all, the true owner's supervisor has been reaped out of
        # `docker ps -a` and this poll simply does not know whose those
        # containers are; routing them somewhere new on the strength of that
        # ignorance would replace one guess with another, and it would take
        # cassini-loj's orphan row (`test_one_status_derivation`'s
        # unowned-work world) and every finished-run row in the scenario suite
        # with it. The durable displacement answer does not depend on this
        # either way -- it lives in `cassini status`, backed by the preserved
        # manifest.
        plausible = [rid for rid in mine if _could_own(runs[rid], extra)]
        mine = plausible or mine
        # A pooled container has no run id of its own; "which run is this"
        # is being guessed either way. For furniture (sidecar/network) that
        # guess is safe — the thing is genuinely shared across every run of
        # the worktree, and picking one to display it against (rather than
        # every one) only avoids double-counting its CPU/mem, never invents
        # an owner it does not have.
        #
        # A work container is different: it has exactly one true owner, and
        # when more than one run id is live for this worktree, grafting it
        # onto "the most recent" is not a display simplification, it is a
        # guess that can be wrong — an orphan whose OWN run's supervisor has
        # already aged out of the poll entirely was grafted onto an unrelated
        # concurrent run's supervisor, producing a row whose `elapsed`
        # (the orphan's own, real, long-running clock) exceeded its `age`
        # (the unrelated run's much younger supervisor clock) — an
        # impossible combination that is really two runs' identities
        # blended into one (cassini-loj). With only one candidate run there
        # is no guess to make — that IS the owner — so the graft stays.
        furniture = [o for o in extra if not o.is_work]
        orphan_work = [o for o in extra if o.is_work]
        # LIVE candidate owners, not every run key of the worktree (cassini-1fv).
        # The poll is `docker ps -aq`, so every FINISHED run of this worktree is
        # still a run key here — and supervisors are not created with `--rm`, so
        # one prior exited supervisor was enough to make `len(mine) > 1` and push
        # a genuinely-running tests container into an orphan row that
        # `main.latest_of` then skips, leaving the run reading `provisioning` for
        # its entire life. An exited supervisor cannot own a container that is
        # running right now, so it is not a candidate and never was.
        #
        # The predicate comes from model.live_supervisors — the same one
        # RunState.supervisors uses — rather than being spelled again here. A
        # scan for this epic found five hand-rolled copies of it in top.py with
        # two of them wrong; a sixth would be the disease, not the cure.
        live = [r for r in mine if model.live_supervisors(runs[r])]
        if len(live) == 1:
            # Exactly one run of this worktree can own running work, so there is
            # no guess to make — that IS the owner. Furniture goes to the SAME
            # run: leaving it on `max(mine, key=_latest_start)` while the work
            # moved would attribute a worktree's sidecar and its work to
            # DIFFERENT runs, which is the identity-blending shape the comment
            # below warns about, relocated into the CPU column.
            grouped[live[0]] += extra
            continue
        if mine and (len(mine) == 1 or not orphan_work):
            # The MOST RECENT run, not every run of this worktree. One warm
            # sidecar counted against two runs would double its CPU and memory
            # in a column whose whole point is which run is eating the box.
            grouped[max(mine, key=lambda r: _latest_start(runs[r]))] += extra
            continue
        if mine:
            grouped[max(mine, key=lambda r: _latest_start(runs[r]))] += furniture
            for o in orphan_work:
                # Its own row, keyed by the one identity it has — flagged as
                # unattributed rather than silently worn as another run's.
                grouped[f"{wid}:orphan-{o.short_id}"] = [o]
        else:
            # No run at all: a warm sidecar on its own is an idle WORKTREE. It
            # is a real thing to display and it has no run id, so its key is the
            # only identity it has — the wid, with the kind dropped, because an
            # idle worktree is ONE row however many kinds left debris in it.
            #
            # Accumulated rather than assigned: splitting the pool by kind means
            # one wid can now arrive here twice (an old-path full stack and an
            # old-path slice stack, neither carrying a cassini label between
            # them), and `=` would silently drop whichever came first. Identical
            # to the old assignment when only one bucket exists, since a run key
            # is always `wid:rid` and never a bare wid.
            grouped.setdefault(wid, []).extend(extra)

    observed = DaemonTime(info={"SystemTime": daemon_time})
    # Computed from `runs` (the LABELLED containers, the only ones carrying a
    # run id at all), not from `grouped`, so a pooled container grafted onto a
    # row cannot influence who displaced whom.
    superseded = _superseded_by(runs, wid_of)
    return {
        k: RunState.observe(containers=tuple(o), observed_at=observed, superseded_by=superseded.get(k))
        for k, o in grouped.items()
    }


def _status(reading: _Reading) -> model.PollStatus:
    """The poll's own verdict, carrying the runs it grouped.

    ONE construction site for PollStatus, so `poll_with`, `runs_from` and
    `list_runs` cannot drift into three answers for the same reply — which is
    the shape of every bug this module keeps finding.
    """
    return model.PollStatus(
        reachable=reading.reachable,
        poll_complete=reading.complete,
        container_census=reading.container_census,
        observed_at=DaemonTime(info={"SystemTime": reading.when}),
        runs=_group(reading.when, reading.observations),
    )


def _latest_start(group: list[Observation]) -> str:
    """Sort key for 'which run is the current one'. Lexical on the ISO stamp,
    which orders correctly and needs no parse — a container that never started
    sorts first, which is what "0001-01-01" means."""
    return max((str(o.attrs.get("State", {}).get("StartedAt") or "") for o in group), default="")


def poll_with(observer: daemon.Observer, *, include_disk: bool = False) -> tuple[str, model.PollStatus]:
    """Read fixed host facts and the container poll in ONE command, returning both halves.

    The monitor wants /proc AND the containers; two commands over one connection
    beats two connections. It used to build that combined string itself by
    reaching for the poll's docker script, which meant a module outside this
    one was assembling a docker command. The script is the observer's now
    (`daemon.Observer.poll()`, cassini-ry7g.6), and it runs through the
    observer the caller was handed.
    """
    head, _, rest = observer.poll(include_host=True, include_disk=include_disk).partition(daemon.POLL_SPLIT)
    return head, _status(_parse(rest))


def runs_from(payload: str) -> model.PollStatus:
    """Build the run map from an already-fetched poll reply.

    Lets a caller fold this into ONE ssh round trip with whatever else it needs
    — the monitor also wants /proc, and two commands over one connection beats
    two connections.
    """
    return _status(_parse(payload))


def _poll(observer: daemon.Observer) -> _Reading:
    """Daemon time and every container, in ONE command on the box, asked of
    the observer the caller was handed (`daemon.Observer.poll()`).

    Two `docker` invocations joined by a shell, so it is a single ssh round trip
    rather than two — the same trick the old sa-top's probe used, and the reason
    it was fast.
    """
    # `docker ps -aq` once into a variable, then that variable piped to `xargs
    # docker inspect` — still ONE ssh round trip, because the pipeline runs on
    # the box. (It read `docker ps -aq | xargs docker inspect` until cassini-ou2
    # moved the listing into a variable so the header count and the rows
    # describe the same reading; the round-trip argument below is unchanged.)
    # ps alone cannot give StartedAt, and dropping it broke `elapsed` entirely;
    # inspect over the wire per container is what made this ten times too slow
    # in the first place. Doing both THERE is the shape the old sa-top probe had.
    #
    # Labels as JSON, not comma-separated: a label VALUE may contain a comma,
    # and splitting on one silently corrupts it.
    out = observer.poll()
    if not out.strip():
        # check=False never raises, so a transport-level failure (unreachable
        # host, ssh can't even connect) comes back as a plain empty string —
        # _parse("") would silently produce an empty run map, indistinguishable
        # from a genuinely idle box with zero containers (cassini-k5f). Same
        # pattern already landed for top.py (cassini-7at) and stats.py
        # (cassini-qay.33).
        raise RuntimeError("empty probe reply — box unreachable or daemon down")
    return _parse(out)


def _parse(out: str) -> _Reading:
    """One poll reply, and everything it establishes ABOUT ITSELF.

    Returns a reading rather than `(when, obs)`. Every poll-level fact used to
    have nowhere to live and each found a different smuggling route — the
    census disagreement to stderr, the transport failure to a raise in one
    caller of three, reachability to a /proc core count two modules away. A
    caller cannot now hold the rows without also holding the verdict on them.
    """
    container_census = -1
    # lstrip first: poll_with splits this section off a larger reply, so it
    # arrives with the newline the split left behind. Without it the count line
    # is not recognised and then not removed, and it ends up prepended to the
    # daemon's SystemTime — which fails at render time, not at parse time.
    out = out.lstrip()
    if out.startswith("count="):
        head, _, out = out.partition("\n")
        with contextlib.suppress(ValueError):
            container_census = int(head[len("count=") :].strip())
    when, _, rest = out.partition("---")
    rest, _, stats_part = rest.partition("---STATS---")
    stats_part, _, logs_part = stats_part.partition("---LOGS---")
    logs_part, _, banner_part = logs_part.partition("---BANNERS---")
    banner_part, _, records_part = banner_part.partition("---RECORDS---")
    stats = _parse_stats(stats_part)
    records = _parse_records(records_part)
    logs = _parse_logs(logs_part)
    # The SAME shape as the log tail, deliberately a separate map: appending
    # these to `cassini.log` would date `last_output_at` to an old banner and
    # silently regress `quiet_for` (cassini-d7z's constraint).
    banners = _parse_logs(banner_part)
    obs = []
    for line in rest.splitlines():
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        # The short id joins this row to its `docker stats` line — the two
        # commands run on the same round trip but return separate tables.
        cid, running, started, code, raw = parts[0], parts[1], parts[2], parts[3], parts[4]
        # Three sub-fields in one column, \x1f-separated: docker's verdict, the
        # consecutive failure count, and every probe start the daemon still
        # holds. Split on a control character rather than a tab because the
        # column is positional and \t would silently shift every field after it.
        health_raw = parts[5] if len(parts) > 5 else ""
        health_bits = health_raw.split("\x1f")
        health = health_bits[0].strip()
        streak = int(health_bits[1]) if len(health_bits) > 1 and health_bits[1].strip().isdigit() else 0
        starts = tuple(s for s in (health_bits[2].split(",") if len(health_bits) > 2 else []) if s.strip())
        finished = parts[6].strip() if len(parts) > 6 else ""
        try:
            lbls = json.loads(raw) or {}
        except ValueError:
            continue
        obs.append(
            Observation(
                attrs={
                    "Id": cid.strip(),
                    "cassini.stats": stats.get(cid.strip(), {}),
                    # None, not (), for a container the output loops above
                    # never visited (cassini-n1g1). Those loops list RUNNING
                    # containers only, so an exited supervisor arrives with no
                    # output section at all -- and an empty tuple made "we did
                    # not read it" indistinguishable from "it printed nothing",
                    # which RunState.reached_work then reported as a confident
                    # NO for runs that had finished thousands of tests. The
                    # same non-observation-is-not-a-value rule ExitCode below
                    # follows (cassini-muhx).
                    "cassini.log": logs.get(cid.strip()),
                    "cassini.banner": banners.get(cid.strip()),
                    # The run's own record, for an exited supervisor whose
                    # workdir held one naming it; None otherwise, never an
                    # empty record (model.Observation.record decides whose it
                    # is).
                    "cassini.record": records.get(cid.strip()),
                    "State": {
                        "Running": running.strip() == "true",
                        "StartedAt": started.strip(),
                        # None, not 0, when the field can't be parsed (an empty
                        # or template-error reply) -- 0 is Docker's OWN value
                        # for a genuinely clean exit, so falling back to it made
                        # a non-observation indistinguishable from a pass
                        # (cassini-muhx). model.Observation.exit_code already
                        # expects int | None; this is the same tri-state
                        # discipline model.Reading exists for, applied at the
                        # one call site cassini-03k.39's docker_wait() fix
                        # (lifecycle.py) already established the house style
                        # for and this parser missed.
                        "ExitCode": int(code) if code.strip().lstrip("-").isdigit() else None,
                        "Health": {"Status": health, "FailingStreak": streak, "Log": [{"Start": s} for s in starts]},
                        "FinishedAt": finished,
                    },
                    "Config": {"Labels": lbls},
                }
            )
        )
    if container_census >= 0 and len(obs) != container_census:
        # Loud, and on stderr so it survives `--once | jq`. Silence here is what
        # made a poll missing half the box indistinguishable from a quiet one.
        #
        # `!=`, not `<` (cassini-ou2). The guard used to check one direction, so
        # the inflation actually observed in the wild — more rows parsed than
        # the header claimed — was accepted without a word. Both directions are
        # now impossible from a race, because the poll enumerates the box once,
        # so either one means something real: a container inspect failed, a
        # --format field errored (the cassini-63e shape), or _parse built a row
        # out of something that is not a container.
        # "parsed N of M containers" is kept verbatim from before cassini-ou2.
        # Two existing tests read that phrasing (test_state.py's short-reply
        # case and test_capture_selection.py, which keeps the committed
        # recording's own count so this warning stays exercised over real data),
        # and the wording is better than what replaced it — the two numbers
        # belong side by side. Only the trailing clause is new, to say WHICH
        # direction the disagreement runs in.
        detail = (
            "the rest were dropped by the daemon or the format, and any run among them is invisible in this reading"
            if len(obs) < container_census
            else "MORE rows than the box claimed containers — a row here is not a container"
        )
        print(
            f"cassini: poll parsed {len(obs)} of {container_census} containers — {detail}",
            file=sys.stderr,
        )
    when = when.strip()
    # Reachability is the DAEMON's clock parsing, not a non-empty string. An
    # unreachable local daemon still produces a well-formed reply — the poll's
    # own shell echoes the count header and every marker — so the emptiness
    # check `_poll` performs never fires there (cassini-ahb). And an error
    # sentence like "Cannot connect to the Docker daemon" IS non-empty, so
    # `when != ""` would answer YES exactly where DaemonTime.value raises.
    # model.parse_docker_time already decides what an unusable SystemTime
    # means; asking it is one parse with one meaning instead of two.
    reachable = model.Reading.YES if model.parse_docker_time(when) is not None else model.Reading.NO
    # TRI-state, not a bool. `container_census < 0` means the reply carried no
    # census header AT ALL (a recorded capture, a truncated reply) — that is
    # "I do not know whether this box was whole", and a bool renders it as
    # "yes, whole", which is the founding defect of this epic one field over
    # (cassini-9kw).
    if container_census < 0:
        complete = model.Reading.UNKNOWN
    else:
        complete = model.Reading.YES if len(obs) == container_census else model.Reading.NO
    return _Reading(
        when=when, observations=obs, container_census=container_census, complete=complete, reachable=reachable
    )


def _parse_stats(part: str) -> dict[str, dict[str, str]]:
    """`docker stats` output keyed by the short container id.

    Best-effort: stats can fail (a container exiting mid-sample) and a monitor
    must not lose the whole poll because one number was unavailable.
    """
    out: dict[str, dict[str, str]] = {}
    for line in part.splitlines():
        bits = line.split("\t")
        if len(bits) < 3:
            continue
        # Keyed on the FIRST 12 CHARS, because the two commands disagree about
        # id width: `inspect` is asked for a 12-char slice, while `docker stats`
        # with a custom --format emits the full 64-char id. A test fixture that
        # invented matching ids passed; the real box joined nothing and the
        # column stayed "-" — the defect this parse exists to fix, reintroduced
        # one layer down.
        out[bits[0].strip()[:12]] = {"cpu": bits[1].strip(), "mem": bits[2].strip()}
    return out


def _parse_logs(part: str) -> dict[str, tuple[str, ...]]:
    """The tail of each container's output, keyed by short id.

    `docker logs --timestamps` prefixes every line with an RFC3339 stamp from
    the DAEMON's clock, which is what makes "quiet for 12 minutes" a fact rather
    than a subtraction across two machines — the same reason the run clock comes
    from `docker info`.
    """
    out: dict[str, list[str]] = {}
    current = ""
    for line in part.splitlines():
        if line.startswith("=="):
            current = line[2:].strip()[:12]
            out.setdefault(current, [])
        elif current and line.strip():
            out[current].append(line)
    return {k: tuple(v) for k, v in out.items()}


def _parse_records(part: str) -> dict[str, dict]:
    """Each exited supervisor's record from the poll's RECORDS section, keyed
    by short id, as the JSON object the file holds.

    A block is `==<id>` followed by the file's bytes. The manifest writer emits
    JSON, whose lines never begin with `==`, so the header cannot be forged
    from inside a record. A block that is not a JSON object is dropped: an
    unreadable record is no record, and the run's ending stays UNKNOWN.
    """
    blocks: dict[str, list[str]] = {}
    current = ""
    for line in part.splitlines():
        if line.startswith("=="):
            current = line[2:].strip()[:12]
            blocks[current] = []
        elif current:
            blocks[current].append(line)
    out: dict[str, dict] = {}
    for cid, lines in blocks.items():
        try:
            payload = json.loads("\n".join(lines))
        except ValueError:
            continue
        if isinstance(payload, dict):
            out[cid] = payload
    return out


def list_runs(observer: daemon.Observer) -> model.PollStatus:
    """Every RUN cassini currently owns on the daemon, keyed by `wid:run_id`.

    Per RUN, not per worktree and not per container. A warm sidecar and the
    slice using it are one run — reporting those separately would show a phantom
    second run for every worktree with a warm database — but two `cassini test`
    invocations in the same worktree are two runs and are returned as two.

    This docstring said "one RunState per WORKTREE" for as long as its own
    callee `_group()` said the opposite, and the two disagreeing is not a
    documentation nit: a reader who believed this one would conclude that
    N rows for one worktree was impossible, which is exactly the bug that then
    shipped (cassini-03k.31). Collapsing to one row per worktree is a DISPLAY
    decision and lives in `top._visible`, where a `--all` flag can undo it.

    The query is scoped by the owner label rather than listing everything and
    filtering locally. A monitor that enumerates the whole box sees other
    tenants' containers, and a reader that can see them is one refactor away
    from a cleanup that removes them.

    `observer` is the one the caller's entry point built (cassini-ry7g.6):
    the poll is `daemon.Observer.poll()`, so a module that was handed no
    observer cannot poll the box.
    """
    # `all=True` so a container that has exited is still visible — it is what
    # distinguishes "finished" from "never existed", and both are legitimate
    # answers. The label filter keeps the cost bounded: docker-py performs a
    # full inspect per returned container, so an unfiltered list on a busy box
    # is measured in seconds, not milliseconds.
    # ONE round trip for everything, aggregated on the box.
    #
    # This used docker-py: containers.list() then a full INSPECT per container,
    # each an HTTP request over the ssh tunnel, plus one compose query per
    # discovered wid. Measured against a raw `ssh docker ps` doing the same
    # work: 4.57s vs 0.46s, ten times slower — and docker-py's ssh adapter
    # opens a connection per request, which exhausted the descriptor table and
    # killed the monitor with OSError(24).
    #
    # The old sa-top piped a probe to the box and let it aggregate there. That
    # was the right shape; it was lost in the move to docker-py, not improved
    # on. `docker ps --format` gives names, state and labels in one call, and
    # the docker CLI process exits when it is done — nothing to leak.
    return _status(_poll(observer))


def is_live(observer: daemon.Observer, wid: str, *, kind: model.labels.Kind | None = None) -> bool:
    """Poll once and ask THE liveness predicate, `model.PollStatus.is_live()`.

    The predicate is defined on the poll, not here, so a caller that already
    holds a poll asks it directly and one that does not pays one round trip:
    liveness is a property of that snapshot, not a separate errand. This
    used to issue its own two queries, a second place asking the daemon the
    same question, which is the shape of every bug this epic fixed.
    """
    return list_runs(observer).is_live(wid, kind=kind)


def run_work_still_live(observer: daemon.Observer, wid: str) -> bool:
    """Does `wid` still read as having a full run in flight?

    cassini-souh: the ONE question a kill exists to change the answer to, and
    the one it never used to ask again afterwards. Deliberately the SAME
    predicate `cassini run`'s own guard reads -- `is_live(kind=RUN)` -- because
    "did the kill work" is only meaningful as "will the next `cassini run`
    still refuse". Asking a different question here would reproduce the
    disagreement souh is about, one command over.

    kind=RUN, not unscoped: an unrelated `cassini test` slice of the same
    worktree is not something a kill scoped to a run was ever meant to remove,
    and reddening the kill over it would be a false failure (cassini-0rz's own
    reason for the kind scope).

    False when the daemon cannot be reached at all. That is not a claim the
    worktree is quiet -- it is a refusal to turn an unreachable box into a
    FAILED kill that actually succeeded. The caller already has its own removal
    report; this check exists to catch a kill that demonstrably left work
    behind, and a question that could not be asked has demonstrated nothing.
    Every other liveness read is deciding whether to LAUNCH and so treats
    unreachable as its own outcome (`is_live` itself raises, cassini-k5f); this
    one is only deciding whether to complain, which is why it may swallow.

    Lives HERE, not in main.py where cassini-souh first wrote it, because
    main.py is the top of the import graph (tests/test_import_boundaries.py:
    "a module that needs something from main.py has found a thing main.py
    should not own"). stats_app.py's TUI kill needed exactly this predicate and
    could not reach it, so it went without one at all and shipped souh's defect
    a second time -- cassini-5kxe. A rule two consumers must agree on belongs
    in the module whose founding bug (see this file's own docstring) was four
    hand-synchronised copies of a liveness rule that could not import each
    other.
    """
    try:
        return is_live(observer, wid, kind=labels.Kind.RUN)
    except Exception:
        return False


def system_df(observer: daemon.Observer) -> str:
    """`docker system df`'s own reply, unparsed — a READ, so this module owns
    it, through the observer the invocation built (cassini-ry7g.3).

    Not run-scoped like everything else here — it answers a question about
    the DAEMON, not any one worktree's RunState — but it is still a read, and
    a second sanctioned reader for the same daemon defeats the one this file
    already is. cassini stats (cassini-03k.41) is the one caller; parsing the
    reply into rows is its concern, not this module's.
    """
    return observer.disk_usage()


# Compose's ownership signal (model.py, one vocabulary, cassini-fudf).
COMPOSE_PROJECT = model.COMPOSE_PROJECT
COMPOSE_WORKDIR = model.COMPOSE_WORKDIR


# -- ownership: which containers belong to a run ------------------------------
#
# Read here, not in lifecycle.py (cassini-ry7g.2): the code that removes what a
# run owns is handed this answer, so it cannot ask the daemon anything itself.


def supervisor_refs(
    observer: daemon.Observer,
    wid: str,
    *,
    running_only: bool,
    run_id: str | None = None,
    kind: labels.Kind | None = None,
    role: labels.Role | None = labels.Role.SUPERVISOR,
) -> list[daemon.ContainerRef]:
    """This worktree's supervisors (or, with `role=None`, every container it
    owns by label) as the daemon's references. `find_supervisor()`
    documents each filter; this is the one place the label terms are built."""
    terms = [f"{labels.OWNER}={labels.OWNER_VALUE}"]
    if role is not None:
        terms.append(f"{labels.ROLE}={role.value}")
    terms.append(f"{labels.WID}={wid}")
    if run_id is not None:
        terms.append(f"{labels.RUN_ID}={run_id}")
    if kind is not None:
        terms.append(f"{labels.KIND}={kind.value}")
    return observer.labelled_ids(terms, running_only=running_only)


def containers_for(
    observer: daemon.Observer, wid: str, *, run_id: str | None = None, kind: labels.Kind | None = None
) -> model.Attribution:
    """Every container belonging to this run. THE canonical ownership lookup.

    One answer, read by every command that stops, reaps, reports or gates on a
    run. Before this, each of them re-derived its own subset from a private
    signal — a container-name parse, a single-root workdir prefix, a
    running-only supervisor query, a compose project name — and each subset
    covered a different part of the real population, which is why fixing one
    exposed the next (cassini-fudf).

    Enters from BOTH ends and unions:

        owned        by label (owner + wid [+ run-id] [+ kind]), kept only for
                     roles in labels.RUN_SCOPED — supervisors AND slices today
        workdirs     = their cassini.workdir labels  U  <root>/<wid> for BOTH roots
        projects     = compose projects created in those workdirs
        stack        = slices (from `owned`)  U  containers of those projects

    The `<root>/<wid>` term is what removes the live-supervisor precondition.
    `kill_supervisor` used to reach the compose stack ONLY through
    `find_supervisor(..., running_only=True)`, so a run whose supervisor had
    EXITED (cassini-fmm) or carried no workdir label (cassini-8uii) left its
    whole stack unreachable. Resolving the workdir from the wid directly fixes
    both, and they stop being separate bugs.

    The first entry point used to be `find_supervisor` alone — role=supervisor,
    hand-enumerated in that function's own `--filter`. A slice created by
    `run_slice_supervised` via plain `docker run` carries role=slice, belongs
    to no compose project, and so matched NEITHER entry point: invisible to
    this lookup, and therefore to `kill_supervisor`, 100% of the time, by
    construction (cassini-oyls). Fixing the shape rather than the instance:
    `find_supervisor(..., role=None)` fetches candidates by owner+wid alone
    (role-unfiltered — see that function's own docstring for why docker
    cannot filter an OR over one label key), and membership in
    `labels.RUN_SCOPED` — not a name check against `Role.SUPERVISOR` —
    decides which of them belong to the run. A role added to `Role` later
    lands on one side of that partition automatically; nothing here has to
    remember to ask for it by name the way the OLD entry query did.

    Each member records HOW it was reached, because widening the entry widens
    the blast radius unless the EXIT is bounded too: a project name only finds
    candidates, it never authorises removal. See model.Reach. Membership in
    `labels.RUN_SCOPED` is itself an EXIT bound in the other direction: a
    sidecar or net carries the same owner+wid labels as everything else this
    function reads, and is excluded from `supervisors`/`stack` by that same
    role test — never newly reachable for `kill_supervisor` to remove.
    """
    return attributed(observer, wid, run_id=run_id, kind=kind)[0]


def attributed(
    observer: daemon.Observer, wid: str, *, run_id: str | None = None, kind: labels.Kind | None = None
) -> tuple[model.Attribution, dict[str, daemon.ContainerRef]]:
    """`containers_for()`'s answer, and the daemon's reference for every
    member in it, keyed by the member's id.

    The references are what lets `kill_supervisor()` remove what this lookup
    found: a member's id is a string anyone could have typed, and the
    `Mutator` takes only a container the daemon listed.
    """
    ident_kind = kind
    owned = supervisor_refs(observer, wid, running_only=False, run_id=run_id, role=None)
    owned_ids = [ref.name for ref in owned]
    refs = {ref.short.name: ref.short for ref in owned}
    owned_labels = observer.container_labels(owned_ids)
    owned_running = observer.running_by_id(owned_ids)

    supervisors: list[model.Member] = []
    # Everything RUN_SCOPED that is not a supervisor — just Role.SLICE today,
    # but named for the membership test rather than the one role it currently
    # matches, same reasoning as RUN_SCOPED itself.
    run_scoped_extra: list[model.Member] = []
    workdirs: set[str] = set()
    for cid in (c[:12] for c in owned_ids):
        lb = owned_labels.get(cid, {})
        role = labels.parse(lb).role
        if role not in labels.RUN_SCOPED:
            continue  # WORKTREE_SCOPED (sidecar/net) or unlabelled — never this run's to kill
        if kind is not None and lb.get(labels.KIND) != kind.value:
            continue
        wd = lb.get(labels.WORKDIR, "")
        if wd:
            workdirs.add(wd)
        member = model.Member(
            id=cid,
            reach=model.Reach.LABEL,
            running=owned_running.get(cid, False),
            run_id=lb.get(labels.RUN_ID),
            workdir=wd,
            role=role,
        )
        if role is labels.Role.SUPERVISOR:
            supervisors.append(member)
        else:
            run_scoped_extra.append(member)

    # The wid alone resolves a workdir under EITHER root — no supervisor needed.
    # Bounded by the roots and nothing else: a recognisable project NAME is not
    # ownership (reaper.foreign_but_recognizable exists because of that).
    for root in model.cassini_roots():
        if kind is None or model.kind_from_workdir(f"{root}/{wid}") is kind:
            workdirs.add(f"{root}/{wid}")

    projects: set[str] = set()
    for wd in sorted(workdirs):
        projects.update(compose_projects_for(observer, wd))

    stack: list[model.Member] = list(run_scoped_extra)
    seen_ids = {m.id for m in supervisors} | {m.id for m in run_scoped_extra}
    for project in sorted(projects):
        for wd in sorted(workdirs):
            # BOTH terms. The project name finds candidates; the workdir is what
            # makes removing them legitimate. Docker label filters are AND-ed
            # and exact-match, so this is a true bound at no extra round trip.
            bounded = observer.every_labelled_id([f"{COMPOSE_PROJECT}={project}", f"{COMPOSE_WORKDIR}={wd}"])
            for ref in (c.short for c in bounded):
                cid = ref.name
                refs.setdefault(cid, ref)
                if cid not in seen_ids:
                    seen_ids.add(cid)
                    stack.append(model.Member(id=cid, reach=model.Reach.WORKDIR, workdir=wd))
        # Same project, no workdir of ours: reported, never removed.
        loose = observer.every_labelled_id([f"{COMPOSE_PROJECT}={project}"])
        for ref in (c.short for c in loose):
            cid = ref.name
            refs.setdefault(cid, ref)
            if cid not in seen_ids:
                seen_ids.add(cid)
                stack.append(model.Member(id=cid, reach=model.Reach.PROJECT_ONLY))

    stack_ids = [m.id for m in stack]
    stack_labels = observer.container_labels(stack_ids)
    stack_running = observer.running_by_id(stack_ids)
    stack = [
        model.Member(
            id=m.id,
            reach=m.reach,
            running=stack_running.get(m.id, False),
            run_id=stack_labels.get(m.id, {}).get(labels.RUN_ID),
            workdir=m.workdir or stack_labels.get(m.id, {}).get(COMPOSE_WORKDIR, ""),
            service=stack_labels.get(m.id, {}).get(model.COMPOSE_SERVICE, ""),
            # Preserved from the LABEL pass above (a slice, e.g.) rather than
            # re-derived here — compose containers carry none of our role
            # label to re-derive it FROM, so this rebuild must not clobber the
            # one member kind that actually had one.
            role=m.role,
        )
        for m in stack
    ]

    # Live RUN_SCOPED siblings of this wid this query did NOT scope to. The
    # "owned it alone" guard, promoted from an invisible inline `if` to a
    # value the caller must look at and can report.
    #
    # role=None (cassini-sxfp), same reasoning as `owned_ids` above: this used
    # to ask find_supervisor's own default (role=Role.SUPERVISOR), so a live
    # role=SLICE sibling under the same worktree but a DIFFERENT run_id was
    # silently invisible here even though it is exactly as much a conflict as
    # a differently-scoped supervisor is. `kill_supervisor`'s exit bounds are
    # untouched by this — `mine` still excludes every RUN_SCOPED member this
    # call's own scope already owns (both `supervisors` and
    # `run_scoped_extra`), so a sibling slice can only ever be REPORTED here,
    # never removed by it.
    conflicts: list[model.Member] = []
    if run_id is not None or kind is not None:
        mine = {m.id for m in supervisors} | {m.id for m in run_scoped_extra}
        every = [ref.name for ref in supervisor_refs(observer, wid, running_only=True, role=None)]
        every_labels = observer.container_labels(every)
        for cid in (c[:12] for c in every):
            if cid in mine:
                continue
            lb = every_labels.get(cid, {})
            role = labels.parse(lb).role
            if role not in labels.RUN_SCOPED:
                continue  # WORKTREE_SCOPED (sidecar/net) or unlabelled -- never a conflict
            conflicts.append(
                model.Member(
                    id=cid,
                    reach=model.Reach.LABEL,
                    running=True,
                    run_id=lb.get(labels.RUN_ID),
                    workdir=lb.get(labels.WORKDIR, ""),
                    role=role,
                )
            )

    attribution = model.Attribution(
        wid=wid,
        run_id=run_id,
        kind=ident_kind,
        supervisors=tuple(supervisors),
        stack=tuple(stack),
        workdirs=tuple(sorted(workdirs)),
        projects=tuple(sorted(projects)),
        conflicts=tuple(conflicts),
    )
    return attribution, refs


def compose_projects_for(observer: daemon.Observer, workdir: str) -> list[str]:
    """Compose projects whose containers were created in this run directory.

    Keyed on the working DIRECTORY, not the project name. The name compose
    generates (adcp-test-50) is arbitrary and looks shared; the working_dir is
    /srv/sa-runs/<wid>, which is exactly the blast radius we want — it cannot
    match another worktree's stack, and it cannot match a non-cassini workload,
    which has no /srv/sa-runs working_dir at all.
    """
    return observer.label_values([f"{COMPOSE_WORKDIR}={workdir}"], COMPOSE_PROJECT)


def compose_networks(observer: daemon.Observer, project: str) -> list[daemon.NetworkName]:
    """The networks compose made for `project`. They carry the project label but
    not working_dir, so a caller removes them only for a project a container of
    which resolved inside one of its own workdirs."""
    return observer.labelled_networks(f"{COMPOSE_PROJECT}={project}")


def compose_volumes(observer: daemon.Observer, project: str) -> list[daemon.VolumeName]:
    """The volumes compose made for `project`; see `compose_networks()`."""
    return observer.labelled_volumes(f"{COMPOSE_PROJECT}={project}")


# --- Reads that left lifecycle.py (cassini-ry7g.2) ---------------------------
#
# lifecycle.py removes and creates; it receives a mutator and no observer
# (docs/architecture/daemon-boundary.md, design step 4). The reads below are
# the ones it used to make for callers that never needed it to write: the
# reaper's report of foreign stacks, `cassini logs`' dump, and the supervisor's
# image diagnostics. Each takes the `daemon.Observer` its caller was handed.


def foreign_compose_projects(observer: daemon.Observer) -> list[str]:
    """Compose projects matching a recognizable name family, launched OUTSIDE
    cassini entirely (cassini-qay.19).

    Asks for each compose container's project name and working_dir, and counts
    a project as cassini's when any of its containers resolves to a cassini
    root (`model.wid_from_workdir`, the one root-prefix rule). A working_dir
    outside cassini's roots means "not ours", but only a recognizable NAME (the
    adcp-* family) makes it worth a human's attention, which
    `reaper.foreign_but_recognizable()` judges. Reported by `cassini reap`,
    never removed.
    """
    pairs = observer.compose_project_workdirs(project_label=COMPOSE_PROJECT, workdir_label=COMPOSE_WORKDIR)
    projects: dict[str, bool] = {}
    for project, workdir in pairs:
        if not project:
            continue
        owned = bool(workdir) and model.wid_from_workdir(workdir) is not None
        # OR, not overwrite: one project can have several containers, and a
        # project counts as ours if ANY of them resolves to a cassini root.
        projects[project] = projects.get(project, False) or owned
    return reaper.foreign_but_recognizable(projects.items())


# cassini-sk6l: `docker logs <cid>` (no `-f`) against a container that exists
# is bounded by the daemon's own reply, unlike a follow's `-f`. It still carries
# an explicit timeout (tests/test_guards_bounded_docker_wait.py requires one on
# every `stream=True` call, cassini-afyh) as a backstop against a daemon
# connection that never answers at all. lifecycle's slice-output read uses the
# same bound.
DUMP_LOGS_TIMEOUT_S = 120.0


def dump_supervisor_logs(observer: daemon.Observer, cid: str) -> int:
    """Print `cid`'s own stdout/stderr to this process's stdout and return its
    exit code: a plain dump, not a follow. `cassini logs` routes through this
    rather than asking the daemon itself."""
    return observer.dump_logs(cid, timeout=DUMP_LOGS_TIMEOUT_S)


@contextlib.contextmanager
def _env_overlay(overlay: dict[str, str]) -> Iterator[None]:
    """Temporarily overlay `overlay` onto `os.environ` for the scope of one
    Observer call that needs it.

    The daemon boundary derives the CLI's environment from `os.environ` for
    every call and takes no per-call override, so this is the narrow way to
    hand a SINGLE call a fact (`COMPOSE_PROJECT_NAME`, for
    `compose_image_refs()` below) the general derivation has no reason to know
    about. Restores whatever was there before, including "was unset", on every
    exit path.
    """
    previous = {k: os.environ.get(k) for k in overlay}
    os.environ.update(overlay)
    try:
        yield
    finally:
        for k, v in previous.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def compose_image_refs(
    observer: daemon.Observer, *, workdir: str, compose_file: str, env: dict[str, str] | None = None
) -> tuple[str, ...]:
    """Every image `compose_file` resolves to, via `docker compose ... config
    --images`: a CLIENT-side read of the compose file's env interpolation and
    `image:` fields, with no daemon round trip.

    identity roadmap step 4, change 3 (cassini-unhj): the full-run path's
    compose files belong to the tested repo, so cassini cannot switch their
    references to a digest the way a slice launches by one. Knowing what they
    name is the lever left: `images_missing_from_daemon()` checks each against
    the verified daemon immediately before the run's own `docker compose ...
    up`.

    Best-effort: an unreadable or missing compose file, or a `docker compose`
    that cannot resolve it, returns `()` rather than raising. This is a
    DIAGNOSTIC, not a gate. Routed through `daemon.Observer` so it shares
    `verified_daemon()`'s precondition with every other daemon-touching call,
    even though `config` itself never reaches the daemon.
    """
    with _env_overlay(env or {}):
        return observer.compose_image_refs(str(Path(workdir, compose_file)))


def images_missing_from_daemon(observer: daemon.Observer, images: tuple[str, ...]) -> tuple[str, ...]:
    """Which of `images` do NOT resolve on the verified daemon right now.

    Empty when every image resolves. This asks "is X present at all", not
    "what is X's digest" (lifecycle's digest confirmation), for images cassini
    did not build and has no digest to compare against.
    """
    return tuple(image for image in images if not observer.image_exists(image))


def image_events_window(observer: daemon.Observer, *, since: str, until: str) -> str:
    """`docker events --filter type=image` between `since` and `until`
    (RFC3339). Both should already be in the past when this reaches the
    daemon, so `docker events` replays the bounded window and returns
    immediately rather than streaming.

    identity roadmap step 4, change 3: the mechanism cassini-atty's live
    watcher used to catch the create/tag->untag/delete->60s->create/tag
    sequence (Incident C, docs/architecture/topology.md), offered as a call
    the supervisor's failure reporting makes when a full run's persisted log
    shows that failure shape. `""` on any failure: forensic best-effort, never
    something a run's own outcome depends on. Its `--filter type=image` stays
    UNCAPTURED in tests/test_captured_command_ratchet.py's ledger, with the
    reason recorded there.
    """
    return observer.image_events(since=since, until=until)


# --- Following a supervisor (cassini-ry7g.2) ---------------------------------
#
# `cassini logs` and `cassini run`'s ATTACH find a supervisor; `cassini follow`,
# `run` and `test` follow one through cassini/follow.py, which asks here. Reads
# only, which lifecycle used to make with its own observer. Each takes the
# `daemon.Observer` the command built.


def find_supervisor(
    observer: daemon.Observer,
    wid: str,
    *,
    running_only: bool = True,
    run_id: str | None = None,
    kind: labels.Kind | None = None,
    role: labels.Role | None = labels.Role.SUPERVISOR,
) -> list[str]:
    """Container ids of this worktree's supervisor. One definition, several callers.

    By LABEL rather than name: a name filter (`sa-<wid>`) also matches the
    sidecar and the slices, and killing a run must not take the warm database
    out from under a sibling.

    `running_only=False` includes exited supervisors, which is what asking
    "what did this run exit with?" needs after it has finished.

    `run_id`, when given, narrows to that ONE run within the worktree
    (cassini-u39) — a worktree can carry several concurrent runs (different
    slots), so a caller that means one specific run must say so explicitly;
    the default (None) keeps every existing caller's behavior unchanged.

    `kind`, when given, narrows to supervisors of that ONE kind (RUN vs TEST)
    — a full run and a test slice of the same worktree carry the SAME wid, so
    a caller that means "the full run" specifically (not "whatever is live
    for this worktree") must say so explicitly, same reasoning as `run_id`.
    The default (None) keeps every existing caller's behavior unchanged.

    `role`, when given, narrows the ROLE filter itself — the default
    (`Role.SUPERVISOR`) is every existing caller's behavior unchanged, name
    included: this function still means "the supervisor" by default. `None`
    drops the role filter entirely rather than widening it to a second value,
    because docker's own label filter ANDs same-key values together —
    verified against a live daemon: `--filter label=cassini.role=supervisor
    --filter label=cassini.role=slice` on ONE query matches nothing, since a
    container can only ever carry one value for a given label key. There is
    therefore no single `ps` query that means "role is supervisor OR slice";
    `containers_for` (cassini-oyls) asks for no role filter at all and decides
    membership itself afterwards, from each candidate's own inspected label,
    against `labels.RUN_SCOPED` — which is why a `docker run` slice (role
    slice, no supervisor label, no compose project) used to be invisible to
    it: the entry query asked for role=supervisor specifically, same as this
    function's own default still does for its own callers.
    """
    return [
        ref.name
        for ref in supervisor_refs(observer, wid, running_only=running_only, run_id=run_id, kind=kind, role=role)
    ]


class SupervisorCount(enum.Enum):
    """NONE / ONE / MANY -- the multiplicity a caller must look at, not guess."""

    NONE = "none"
    ONE = "one"
    MANY = "many"


@dataclass(frozen=True)
class SupervisorMatch:
    """What matches wid[+run_id][+kind] right now -- multiplicity-aware.

    NONE / ONE(id) / MANY(ids) collapsed into one type so a caller reading it
    must decide what MANY means for itself, rather than reaching for `ids[0]`
    (silently picking one, `main.py`'s own follow() docstring calls this "the
    disease this module keeps finding") or `bool(ids)` (collapsing ONE and
    MANY into the same truthy answer).
    """

    ids: tuple[str, ...] = ()

    @property
    def count(self) -> SupervisorCount:
        if not self.ids:
            return SupervisorCount.NONE
        if len(self.ids) == 1:
            return SupervisorCount.ONE
        return SupervisorCount.MANY

    @property
    def one(self) -> str | None:
        """The id, ONLY when exactly one matched. Never `ids[0]`."""
        return self.ids[0] if len(self.ids) == 1 else None


def resolve_supervisor(
    observer: daemon.Observer,
    wid: str,
    *,
    running_only: bool = True,
    run_id: str | None = None,
    kind: labels.Kind | None = None,
) -> SupervisorMatch:
    """THE answer to 'which supervisor(s) currently match this wid[+run_id/+kind]'.

    A thin typed wrapper over `find_supervisor()` — every caller that used to
    take `ids[0]` of that list directly reads `.count`/`.one` instead, so a
    MANY match is a fact it is structurally forced to look at.
    """
    return SupervisorMatch(
        ids=tuple(find_supervisor(observer, wid, running_only=running_only, run_id=run_id, kind=kind))
    )


def reap_candidates(observer: daemon.Observer, *, unaged: list[str] | None = None) -> list[reaper.Candidate]:
    """Everything cassini owns, as data the reaper can decide about.

    `unaged`, when given, collects the name of every resource Docker gave no
    readable timestamp for at all, so the reap can say it spared each one
    (`reaper.expiry()` derives nothing from nothing); `observe_reap()` hands
    one in.

    Reads NO clock (cassini-rmo4.2). It hands each resource over with
    Docker's own timestamps, and `reaper.plan()` compares them with the reap
    pass's one `now`. Before, this computed a corpse's `exited_minutes`
    against a `now` of its own, first its own `datetime.now()` (cassini-ay66)
    and then one threaded in to agree with plan()'s: a second clock that
    could be made to agree but did not have to. Now nothing is left here to
    read one.

    check=False on both listings below is deliberate — a courtesy sweep must
    not itself raise on the happy path of `docker ps`/`docker network ls`
    exiting non-zero for a mundane reason (context flapping, say) without a
    chance to say so. But check=False also means a failed listing returns
    exit-code-nonzero with EMPTY stdout, same shape as "nothing to list" — and
    the reap's own docstring promises the qay.9 contract that a total
    failure and a genuinely empty reap are distinguishable. Silently reading
    `out.stdout` here without checking `out.returncode` makes that promise
    false: a dead daemon reaps nothing and reports nothing, exactly like a
    tidy box. So a nonzero returncode is raised here, not swallowed — this
    function's caller (observe_reap) keeps it as the observation's
    `candidates_error`, which the reap routes to on_error, which is where "must not raise past me" belongs, not
    here where the distinction still exists to raise.
    """
    # Reuses labels.owned_filter's terms so nothing can drift about what
    # "ours" means. The raise on a failed listing lives in the capability now
    # (daemon.Observer.owned_containers), for the same reason it lived here.
    rows = []
    refs: dict[str, daemon.ContainerRef] = {}
    for row in observer.owned_containers(labels.owned_filter()["label"]):
        lbls = dict(kv.split("=", 1) for kv in row.labels.split(",") if "=" in kv)
        rows.append((row.name, row.state, lbls))
        refs[row.name] = row.container

    # A corpse is judged on when it actually EXITED, and a living container on
    # when it STARTED (reaper.expiry()). `docker ps` has no per-item
    # machine-readable moment at all (only `.Status`'s English prose does);
    # `docker inspect` has both, `.State.StartedAt` and `.State.FinishedAt`,
    # so every name is inspected, in ONE batched call, never one per container.
    all_names = [name for name, _state, _lbls in rows]
    started_at: dict[str, datetime] = {}
    finished_at: dict[str, datetime] = {}
    if all_names:
        inspected = observer.container_times(all_names)
        # check=False and no returncode raise here, deliberately, unlike the two
        # listings above: a name docker no longer recognises (raced away between
        # the `ps -a` above and this `inspect`) makes this exit nonzero while
        # still answering for every name it DOES recognise. Raising on that
        # would abort candidates the listing above saw just fine, for a race
        # this function cannot avoid; a name that went unanswered carries no
        # timestamp, so it is spared and named in `unaged`.
        for name, (raw_started, raw_finished) in inspected.items():
            when_started = parse_state_time(raw_started)
            if when_started is not None:
                started_at[name] = when_started
            when_finished = parse_state_time(raw_finished)
            if when_finished is not None:
                finished_at[name] = when_finished

    candidates = []
    # `row_state`, not `state`: the module of that name is imported here, and
    # the shadow only stayed invisible while an earlier binding hid it.
    for name, row_state, lbls in rows:
        running = row_state == "running"
        started, finished = started_at.get(name), None if running else finished_at.get(name)
        if started is None and finished is None and unaged is not None:
            unaged.append(name)
        candidates.append(
            reaper.Candidate(
                name=name,
                labels=lbls,
                running=running,
                started_at=started,
                finished_at=finished,
                ref=refs[name],
            )
        )

    # NETWORKS TOO. This enumerated `docker ps -a` only, so a network was never
    # a candidate — and cassini creates one per worktree. Observed live:
    # sa-abd78d70-net, expired at 16:33, still there hours later.
    #
    # ensure_sidecar's comment states the intent that was never wired: the
    # reaper once removed <wid>-pg and left <wid>-net behind, exhausting
    # Docker's bridge address pool (~31 networks) and breaking every worktree on
    # the box at once. Candidate.attachments and plan()'s refusal to remove a
    # joined network were both written for this; only the listing was missing,
    # which is why every test of the reaper's DECISIONS passed.
    # The raise on a failed listing lives in the capability
    # (daemon.Observer.owned_networks), for the reason owned_containers gives.
    #
    # A network neither starts nor exits, so it carries its `.Created` and no
    # other timestamp (cassini-18ht, cassini-rmo4.2): the corpse rule has
    # nothing to read for it by construction.
    for owned_net in observer.owned_networks(labels.owned_filter()["label"]):
        lbls = dict(kv.split("=", 1) for kv in owned_net.labels.split(",") if "=" in kv)
        created = _parse_docker_timestamp(owned_net.created)
        if created is None and unaged is not None:
            unaged.append(owned_net.network.name)
        candidates.append(
            reaper.Candidate(name=owned_net.network.name, labels=lbls, created_at=created, ref=owned_net.network)
        )
    return candidates


def compose_candidates(
    observer: daemon.Observer, *, now: datetime | None = None, unaged: list[str] | None = None
) -> tuple[list[reaper.ComposeContainer], set[str] | None]:
    """The RUN's own containers, and which worktrees still have a live owner.

    `unaged` collects the containers whose age could not be read, as
    `reap_candidates()`'s does.

    The owner-label filter cannot see these: `docker compose` makes them inside
    the run, so they carry compose's labels and none of ours. They are found the
    way state._group already finds them — by run directory — and one query
    covers both roots.

    Live supervisors come back as None if that probe fails, which the policy
    reads as "condemn nothing".

    `now` feeds `_minutes_since` below (None -> real wall-clock time,
    unchanged production behavior) — the SAME `now` `observe_reap` carries
    for `reaper.plan()`'s own `now` (cassini-u4ku). Before this parameter
    existed, this function had its OWN `datetime.now(timezone.utc)` call
    here, deaf to whatever `now` a caller had frozen for the expiry checks: a
    replay test could pin those and still watch `running_minutes` (feeding
    `reaper.orphaned_stacks()`'s ORPHAN_GRACE_MINUTES check) keep advancing
    with real time, an un-injected clock racing the rest of the same reap
    pass. One `now` (or the real clock, if none is given) now governs every
    check of a pass.
    """
    # CreatedAt, not RunningFor's prose: see daemon.Observer.running_compose.
    listed = observer.running_compose(workdir_label=COMPOSE_WORKDIR)
    if listed is None:
        return [], None
    found = []
    if now is None:
        now = datetime.now(timezone.utc)
    for row in listed:
        if not row.workdir:
            continue
        name, workdir, created = row.container.name, row.workdir, row.created
        wid = model.wid_from_workdir(workdir)
        if not wid:
            continue
        found.append(
            reaper.ComposeContainer(
                name=name,
                wid=wid,
                running_minutes=_minutes_since(_parse_docker_timestamp(created), now=now, what=name, unaged=unaged),
                ref=row.container,
            )
        )

    # By LABEL, never by parsing the NAME. This read
    # `{n.split("-supervisor-")[0] for n in names if "-supervisor-" in n}`, and
    # the set it built is what tells reaper.orphaned_stacks which stacks have a
    # live owner — so a supervisor named anything else, or a rename at the one
    # site that constructs the name, would silently make EVERY stack look
    # orphaned and condemn it. A readable name is fine; reading identity back
    # out of one is the disease (cassini-fudf).
    live = observer.live_wids(
        owner_label=f"{labels.OWNER}={labels.OWNER_VALUE}",
        role_label=f"{labels.ROLE}={labels.Role.SUPERVISOR.value}",
        wid_label=labels.WID,
    )
    # None rides straight through: it means "could not tell", and the caller
    # must not read it as "no supervisor is live" and condemn every stack.
    return found, live


def _minutes_since(when: datetime | None, *, now: datetime, what: str, unaged: list[str] | None) -> int:
    """Minutes elapsed since `when`, or 0 — and SAY SO when 0 means "I could
    not read it": `what` joins `unaged`, which the reap reports
    (`lifecycle.remove_expired()`), one line per name. A poll-module print
    would reach nobody the poll serves (cassini-9kw); the reap's own lines
    are where its reader looks.

    Where the sentinel stops. `reaper.ComposeContainer.running_minutes` is
    consumed by arithmetic — `>= ORPHAN_GRACE_MINUTES` in
    `reaper.orphaned_stacks()` — which raises TypeError on None. The reap
    catches that and reports it via `on_error` (cassini-qay.9), so a single
    None escaping here would abort the ENTIRE sweep — loudly now rather than
    silently, but a per-item unknown promoted to a whole-pass no-op is still
    strictly worse than the bug this exists to fix.

    `when` is a REAL timestamp docker itself stamped (`.CreatedAt`), not
    English prose reverse-engineered from one — so `None` here means docker
    genuinely gave nothing usable, not a rung of some duration ladder nobody
    wrote a branch for.
    """
    if when is None:
        if unaged is not None:
            unaged.append(what)
        return 0
    return max(0, int((now - when).total_seconds() // 60))


def _parse_docker_timestamp(raw: str) -> datetime | None:
    """Go's default `time.Time.String()`, as `--format {{.CreatedAt}}`
    renders it: "2026-08-24 19:17:47 +0200 CEST" from `docker ps`, and with
    nanoseconds, "2026-11-22 14:29:19.631821515 +0000 UTC", from `docker
    network ls` (cassini-rmo4.2).

    Only the date, time and numeric offset are parsed — the trailing zone
    abbreviation (CEST, PST, ...) is dropped rather than matched, since Go's
    zone names are not a fixed set %Z can reliably read back. A fraction is
    cut to the microseconds a datetime holds, which `%f` cannot do itself.
    """
    parts = raw.strip().split(" ")
    if len(parts) < 3:
        return None
    clock, _, fraction = parts[1].partition(".")
    if fraction and not fraction.isdigit():
        return None
    micros = f".{fraction[:6].ljust(6, '0')}" if fraction else ""
    try:
        return datetime.strptime(
            f"{parts[0]} {clock}{micros} {parts[2]}", f"%Y-%m-%d %H:%M:%S{'.%f' if micros else ''} %z"
        )
    except ValueError:
        return None


def parse_state_time(raw: str) -> datetime | None:
    """`docker inspect`'s `.State.StartedAt` or `.State.FinishedAt` (the
    same RFC3339Nano rendering, e.g. "2026-08-24T17:25:00.794044256Z"), or
    None for Go's zero value ("0001-01-01T00:00:00Z"), a moment that never
    happened — a container that has never finished, or one that has never
    actually started (cassini-rmo4.1). Either way the zero value means the
    moment genuinely cannot be read, not that the container is brand new,
    and is treated the same as unparseable.

    Public because the reap's candidates and a slice's own supervisor read
    the same field, and must read it the same way (cassini-rmo4.2).
    """
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.year <= 1:
        return None
    return parsed


@dataclass(frozen=True)
class ReapObservation:
    """Everything the reap decides from, read before it removes anything.

    `lifecycle.remove_expired()` is handed this and holds no observer
    (cassini-ry7g.2), so a listing that FAILED has to arrive as part of the
    value: a failed listing and an empty box are different answers, and the
    reap names the first through its `on_error` instead of reading it as the
    second (cassini-qay.9). `stack_error` is the compose listing's failure,
    `candidates_error` the owned listing's; either one leaves its own fields
    at their empty defaults.

    `now` is the one clock every check of the pass reads: the plan compares
    every candidate's derived expiry with it (cassini-rmo4.2), and the stack
    ages below were computed from it (cassini-u4ku). None means the real
    clock.
    """

    now: datetime | None
    stacks: list[reaper.ComposeContainer] = field(default_factory=list)
    # None when the probe could not tell, which the policy reads as "condemn
    # nothing" -- never as "no supervisor is live".
    live: set[str] | None = None
    stack_error: BaseException | None = None
    candidates: list[reaper.Candidate] = field(default_factory=list)
    candidates_error: BaseException | None = None
    # Resources whose age could not be read: spared, and named.
    unaged: tuple[str, ...] = ()


def observe_reap(observer: daemon.Observer, *, now: datetime | None = None) -> ReapObservation:
    """Read what the reap decides from. Never raises: a listing's failure is
    kept in the observation, for `lifecycle.remove_expired()` to name.

    The stack listing comes FIRST, as it always has: a worktree whose compose
    stack is still running must protect its own sidecar, and the roles
    `reaper.plan()` can see cannot tell it that. The recorded write-side
    queries (tests/data/qay8_write_side.json) replay this order.
    """
    stacks: list[reaper.ComposeContainer] = []
    live: set[str] | None = None
    stack_error: BaseException | None = None
    unaged: list[str] = []
    try:
        stacks, live = compose_candidates(observer, now=now, unaged=unaged)
    except Exception as exc:  # noqa: BLE001 -- kept, and named by the reap
        stack_error = exc
    try:
        candidates = reap_candidates(observer, unaged=unaged)
    except Exception as exc:  # noqa: BLE001 -- kept, and named by the reap
        return ReapObservation(
            now=now, stacks=stacks, live=live, stack_error=stack_error, candidates_error=exc, unaged=tuple(unaged)
        )
    return ReapObservation(
        now=now, stacks=stacks, live=live, stack_error=stack_error, candidates=candidates, unaged=tuple(unaged)
    )


def sidecar_published_port(observer: daemon.Observer, wid: str) -> int | None:
    """The loopback port `sidecar.ensure_sidecar(..., publish=True)` bound 5432
    to, or None if the `<wid>-pg` sidecar has no published port right now.

    Queried fresh from the daemon rather than threaded through
    `ensure_sidecar()`'s own return value: the sidecar is worktree-scoped and
    reused warm across separate supervisor processes, so the caller asking for
    the port here -- a full run's supervisor -- did not necessarily run the
    `docker run` that created it; that may have happened in an entirely
    different process, possibly minutes or days earlier. Asking the daemon is
    the only way to learn a fact this process never held.
    """
    out = observer.published_port(f"{wid}-pg", "5432/tcp")
    if not out:
        return None
    # "127.0.0.1:PORT" -- a single line, since the sidecar only ever publishes
    # the one loopback address, never "0.0.0.0" or an IPv6 pair.
    return int(out.splitlines()[0].rsplit(":", 1)[-1])
