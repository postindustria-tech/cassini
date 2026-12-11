"""A run's own statement of what it produced.

## The false green this closes

`run_all_tests.sh` copies per-suite JSON out of `.tox`, and `.tox` stopped
being a per-run volume and became a persistent bind mount. So a suite that did
NOT run in an invocation still leaves its previous report on disk to be
collected, and a wildcard copy publishes it as this run's result.

Three consecutive runs were read that way before an SDK version inside a report
contradicted the SDK actually installed. The sharp case is an opt-in suite
absent from tox's `env_list`: a bare run never invokes it, yet its hours-old
numbers render indistinguishably from freshly measured ones. That is a
false-GREEN — the failure mode that is not merely wrong but actively
reassuring.

`results.summarize()` already mitigates this by cross-checking a `.suites`
file and marking suspect suites STALE, and that mitigation stays. But it
INFERS which suites ran, from evidence left lying around. A manifest lets the
run STATE it.

## Why it lives beside the results rather than in the labels

A container's labels vanish when it is removed, and results are meant to
outlive the run that made them — that is the whole reason results are files at
all (§2: files answer about the PAST). So the manifest sits in the result
directory, and `run_id` is what ties it back to the container that wrote it.

That is the same run-id carried by `cassini.run-id` on the slice, so a report
and the invocation that produced it can be matched even after every container
involved has been garbage-collected.

## unhealthy_required is a second thing the run states, not infers

`results.stack_unreachable_verdict()` used to be the only place that answered
"was the stack, not the code under test, the problem" for a FINISHED run --
and it answered it by grepping failure messages for infra-shaped phrases, a
second, independent guess at the exact fact `model.RunState.unhealthy_required`
already computed from docker's own healthcheck while the run was live
(cassini-zho8). This field is that live fact, captured here at write-time, so
the finished artefact can state it instead of re-guessing it.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone

from cassini import fsutil, labels

MANIFEST_NAME = "manifest.json"

# cassini-98i4 leg A. `MANIFEST_NAME` above is ONE mutable slot per worktree --
# `write()` is a tempfile+os.replace, and the workdir is keyed by the worktree,
# not by any one run -- so a later run of the same worktree destroys the
# previous run's own verdict the moment it finishes. These name the copy taken
# aside at exactly that moment, keyed on the DISPLACED run's own id (never a
# fixed name: several runs of one worktree can be displaced in sequence, and a
# shared name would re-create the loss it exists to close, the same reasoning
# cassini-x5ap and cassini-ksd2 already applied to the supervisor log and the
# slice report).
#
# A PREFIX+SUFFIX pair, not one literal, because there is a family of names
# rather than a name -- and read by `sync.clean_sweep_protects()` as well as by
# `displaced_name()`, since the full sweep on the next launch would otherwise
# prune the preserved record as ordinary residue (cassini-5j42's exact
# mechanism). `sync.PER_RUN_NAME_RE` is the one rule that recognises the family.
#
# Kept for as long as the mirror root exists, like every other record a run
# writes (docs/architecture/results-and-identity.md). A write removes nothing:
# it used to keep the newest ten by counting every name that started and ended
# like these, so it deleted older runs' records and files no run wrote
# (cassini-eqqd). Measured on 2026-11-23 on worker-a-vm, the busiest box: 525
# records under that bound held 400 KB, about 0.8 KB each, so one for each of
# the 1046 runs whose reports and logs it holds comes to under 1 MB, beside
# 155 MB of slice reports.
MANIFEST_DISPLACED_PREFIX = "manifest-displaced-"
MANIFEST_DISPLACED_SUFFIX = ".json"


@dataclass(frozen=True, slots=True)
class Manifest:
    run_id: str
    wid: str
    suites: tuple[str, ...]
    exit_code: int
    # The SAME live-poll fact `cassini status`/`top` read while this run was
    # still running -- model.RunState.unhealthy_required (docker's own
    # healthcheck, filtered to the repo's DECLARED required services) --
    # captured here at write-time, as UnhealthyService.as_dict() dicts, so a
    # reader of this FINISHED artefact (results.stack_unreachable_verdict)
    # can consume the fact directly instead of re-guessing it from failure
    # message text (cassini-zho8: those two were independent oracles for
    # "a required service was unreachable" with no structural guarantee they
    # agreed). Empty, not missing, when nothing was declared unhealthy at
    # write-time -- and defaulted to `()` here so every manifest written
    # before this field existed still loads, the same backward-compatibility
    # promise `load()` already makes for every other field.
    unhealthy_required: tuple[dict, ...] = ()
    # How many tests the run ACTUALLY executed, distinct from `suites` above,
    # which is what the launcher DECLARED and is legitimately empty for a bare
    # full run (cassini-vss: an empty statement is silence, not a claim).
    #
    # None means "not known", and that is a third state rather than a missing
    # zero. A provisioning failure and a report nobody could read both produce
    # no numbers, and only the first says the run executed nothing -- so
    # collapsing them would mark every run with unreadable reports as having run
    # no tests. Defaulted, like the field above, so every manifest written
    # before it existed still loads (cassini-i480).
    executed: int | None = None
    # The run's own statement of WHICH directories under its own
    # workdir/test-results/ it produced -- names relative to that directory,
    # e.g. ("innet_200826_1725",). This is the field cassini-8aob exists for:
    # every OTHER field on this dataclass answers "what did the run do", but
    # nothing before this one answered "which files are mine" at all, so every
    # reader had to INFER attribution from a shared, multi-writer directory
    # (path existence, name-sort "latest", rsync transfer side-effects) --
    # each inference its own way to attribute a stale or concurrent local
    # directory to a run that never produced it (cassini-fiut/2y18/wico/bni4).
    #
    # Populated by supervisor.run() from a before/after snapshot of its own
    # workdir/test-results/ -- the one place a run and its artifacts coexist,
    # so the enumeration is a fact about what THIS run's own command produced,
    # not a guess made later from outside. Empty, not missing, for a slice
    # (which writes no test-results/ directory at all) and for a genuine
    # provisioning failure (the stack never came up, nothing was written) --
    # both real "this run produced no directories of its own" answers, not an
    # absence of the field. Defaulted to `()`, like the two fields above, so
    # every manifest written before this field existed still loads -- and,
    # deliberately, reads as "nothing to attribute" rather than as a licence
    # to fall back to inferring the directory some other way.
    results_dirs: tuple[str, ...] = ()
    # supervisor.run() (cassini-q1tg) used to have NO try/except anywhere in
    # its body -- every call between slot acquisition and this manifest's own
    # write() runs with check=True by default (daemon.Mutator/_run_remote),
    # so a flaky build, a sidecar that never comes up, or any other transient
    # raised an unhandled exception straight out of run(), leaving NO manifest
    # at all. That is indistinguishable from every OTHER cause of "nothing
    # arrived" -- which is why a retry "just working" read as unexplainable
    # rather than as a transient that got recorded.
    #
    # None means "no failure recorded" -- the ordinary completion case, same
    # tri-state discipline as `executed` above: never conflated with an empty
    # string, which would be a false claim that a failure occurred but named
    # nothing. Populated by supervisor.run()'s new failure boundary with the
    # exception's own message (CalledProcessError's own .stderr/.stdout when
    # available, since daemon.py's check=True calls capture_output=True).
    # Defaulted to None, like the fields above, so every manifest written
    # before this field existed still loads.
    provisioning_error: str | None = None
    # cassini-sk6l: "no diagnostics survive a failed run" -- a REAPED
    # supervisor left literally nothing retrievable beyond this manifest's
    # own one-line cause, because nothing durable ever held the suite
    # command's own stdout/stderr; the only copy was the container's own log,
    # gone the moment the container was. supervisor.run()'s full-run path now
    # tees that output, AS IT HAPPENS, into a file living beside this
    # manifest (workdir/supervisor.SUPERVISOR_LOG_NAME) -- so a reader who
    # already has this manifest (whether the daemon still has the container
    # or not) knows the exact relative name to go looking for, the same way
    # `results_dirs` above names directories rather than requiring a reader
    # to already know the convention.
    #
    # None here means "no persisted log for this run" -- either a manifest
    # written before this field existed, a run whose command never took the
    # tee'd path (a slice: not yet in scope, see supervisor.py's own note),
    # or the one degrade-gracefully case where `tee` itself could not be
    # started at all. It must never be confused with "the daemon's own copy
    # is unavailable": that is a SEPARATE, live fact `cassini logs` checks
    # first, before ever consulting this field.
    log_path: str | None = None
    # cassini-unhj (identity roadmap step 4, change 3): "the next tag-
    # destruction incident arrives pre-diagnosed in the run's own artifacts
    # instead of requiring a live watcher and a forensic evening" -- the way
    # tonight's cassini-atty investigation did. supervisor.py's full-run
    # branch greps its own persisted log (log_path above) for atty's own
    # observed failure text (`No such image`, `pull access denied`) and, when
    # found, extracts a bounded `docker events --filter type=image` window
    # covering this run's own lifetime into a file living beside this
    # manifest (named by supervisor.image_events_log_name(run_id), this
    # field's own value) -- the SAME mechanism cassini-atty's own live
    # watcher used, offered here without requiring a human to have one
    # running at the moment it mattered.
    #
    # None here means "no image-events window captured for this run" --
    # every manifest written before this field existed, every run whose
    # command never took the full-run tee'd path (a slice), every run that
    # succeeded outright, or a failure whose own log did not carry the atty
    # signature. Never confused with "cassini could not reach the daemon to
    # ask": that failure is recorded in provisioning_error instead, not here.
    image_events_path: str | None = None
    # cassini-armt: the run's own last words, carried IN the record because
    # nothing else survives to be asked. Verified on the box for the reported
    # run ids: no supervisor log existed for either of them, the supervisor
    # container's own docker log is removed by the reaper or the next launch's
    # clean-at-start sweep, and this manifest is one per-worktree file the
    # next launch overwrites -- so `cause : ... check the supervisor log`,
    # which is the most specific thing reconcile() could previously say about
    # this shape, is advice that dies with the container.
    #
    # Distinct from `provisioning_error` above, deliberately, rather than
    # folded into it: that field's whole contract is "an exception was raised
    # inside run() and here is its message", and reconcile() renders it as
    # "this run recorded an unhandled exception". The run this field exists
    # for raised NOTHING -- its command exited on its own, in its first
    # seconds, having produced no test-results directory at all -- so
    # reporting it through provisioning_error would state something false
    # about what happened. Both may legitimately be set at once (an exception
    # AND captured output), which is a second reason they cannot share a slot.
    #
    # None means "no excerpt captured" -- every manifest written before this
    # field existed, every run that succeeded, and the one degrade-gracefully
    # case where the run's output was never captured anywhere this process
    # could read it back (a slice, or a `tee` that could not be started).
    # Never confused with "captured, and it was empty": that reads as None
    # too, because an empty excerpt is not evidence of anything.
    failure_excerpt: str | None = None
    # cassini-ihks: WHICH KIND of invocation wrote this record -- a full run
    # or a `cassini test` slice. `labels.Kind`'s own value, not a private
    # vocabulary, so this stated fact and the `cassini.kind` label a live
    # supervisor carries can never disagree about the same run (that
    # docstring names two-sources-of-truth as the disease it exists to end).
    #
    # Every OTHER field here answers "what did the run do". None answered
    # "what kind of thing is this", and without it a slice's own legitimate
    # shape -- exit 0, executed > 0, results_dirs empty, log_path None,
    # because a slice grades through its junit report and never creates a
    # test-results directory at all -- is byte-indistinguishable from a full
    # run that provisioned nothing. main.reconcile() therefore rendered a
    # perfectly healthy slice through the full-run provisioning-failure lens,
    # and the reader of that report filed it as a false green.
    #
    # supervisor.run() has always known which it was (it branches on
    # `slice_suite`); it simply threw the fact away at write time. This is
    # where it survives, because the manifest is the one durable artefact a
    # reader still has once the container is reaped.
    #
    # None means "the record does not say" -- every manifest written before
    # this field existed, and a malformed value. Deliberately NOT defaulted to
    # "run": giving a silent record a kind it never claimed would state
    # something false about a slice, which is this bug re-created by its own
    # fix. A reader that needs an answer for a silent record must derive one
    # from something else it can justify (main.reconcile() falls back to
    # model.kind_from_workdir(), the box roots' own structural distinction)
    # and say that is what it did.
    kind: str | None = None
    # cassini-5lzl: the run's own verdict on every NON-SUITE gate step the
    # repo's profile declared -- `({"name": ..., "verdict": ..., "detail":
    # ...}, ...)`, `verdict` being a `profile.GateVerdict` value.
    #
    # Recorded HERE, by the supervisor, rather than re-derived client-side,
    # for exactly the reason `failure_excerpt` is: the evidence a step is
    # graded from (this run's own tee'd log, its own results directory) lives
    # on the box and dies with the container, and `main.reconcile()`'s own
    # recorded lesson is that a pointer to a log outlives neither. The verdict
    # travels; the evidence does not have to.
    #
    # Empty, not missing, when the profile declared no steps -- and defaulted
    # to `()` so every manifest written before this field existed still loads,
    # the same additive promise every field above makes. An empty tuple reads
    # as "this run graded no steps", which is the truth for a repo that
    # declared none and for a slice (which never runs the repo's gate script
    # at all), and it must never read as "the steps passed".
    gate_steps: tuple[dict, ...] = ()
    # cassini-98i4 leg A, and the pair below is only ever set on a PRESERVED
    # copy (`MANIFEST_DISPLACED_PREFIX` above), never on a run's own live
    # `manifest.json`: WHICH later run of this worktree overwrote this record,
    # and WHEN, by the box's own UTC clock at the moment of the overwrite.
    #
    # They exist because the reported symptom -- `cassini status <id>` saying
    # "the box's manifest belongs to a different run" -- names the displacer
    # and nothing else: not when it happened, and not what the displaced run
    # itself had concluded before it was displaced. Both of those facts exist
    # at the instant of the overwrite and nowhere afterwards, which is why
    # they are stamped there rather than reconstructed later.
    #
    # None means "this record does not say it was displaced", which is the
    # truth for every ordinary manifest and every manifest written before
    # these fields existed -- the same degrade-to-None discipline as
    # `provisioning_error` above. A time is deliberately carried as the ISO
    # STRING the box wrote, not re-parsed into a datetime here: this record's
    # whole job is to state what was observed, and a reader that cannot parse
    # it is better off seeing the raw stamp than a silently dropped field.
    displaced_by: str | None = None
    displaced_at: str | None = None
    # cassini-3jj6 D2: FALSE on the PROVISIONAL manifest supervisor.run()
    # writes the moment its exit code is known, before the grading steps that
    # can still worsen it (the image-events capture, the failure excerpt, the
    # gate-step grading). A host reboot killed two supervisors inside exactly
    # that window and both runs died with no record of themselves at all,
    # leaving `cassini status` reading a PREDECESSOR's manifest and refusing --
    # correctly -- to attribute it.
    #
    # Tri-state, and the third state is the load-bearing one: None means "the
    # record does not say", which is every manifest written before this field
    # existed AND every final write, neither of which may read as provisional.
    # Only an explicit False marks a record whose grading never ran.
    #
    # Consumer rule, stated here because it is the whole reason the field
    # exists: a reader must report a False record WITH the caveat that this
    # run's gate steps were never graded, and must never present its
    # `exit_code == 0` as a clean pass. Gate grading only ever WORSENS a code
    # (supervisor.run()'s own `exit_code or 1`), so a provisional 0 shown as
    # green is a false green -- the disease this package exists to prevent.
    finalized: bool | None = None
    # cassini-4mjo: the OTHER half of `results_dirs` above. That field names
    # what this run's own before/after snapshot diff says it ADDED to
    # workdir/test-results/; this one names what the same diff says
    # DISAPPEARED from it -- directories that were already sitting there when
    # this run started and were gone by the time it looked again.
    #
    # A run does not remove another run's results directory, and neither does
    # a fetch (results.py's own cleanup is scoped to the directories THIS
    # manifest names, and removes subdirectories of test-results/, never the
    # node itself). So a non-empty value here is a statement that something
    # else did, while this run was in flight -- with names and a bounded
    # window attached, which is exactly what the reported incident had to be
    # reconstructed from filesystem birth times afterwards for lack of.
    #
    # Empty, not missing, for every ordinary run: nothing vanished, and that
    # is a real observation. Defaulted to `()` like `results_dirs` above, so
    # every manifest written before this field existed still loads, and
    # declared LAST so no positional construction of this dataclass shifts.
    results_dirs_vanished: tuple[str, ...] = ()
    # cassini-s9p9: what DOCKER ITSELF says about the kill -- `.State.OOMKilled`
    # on the slice's own tests container, read by
    # `lifecycle.run_slice_supervised()` the moment that container exits and
    # before it removes it.
    #
    # The reported incident was a slice SIGKILLed at ~91% of an 8554-item suite
    # on a box with 59 GB free, which rules out a host-wide OOM-killer and
    # leaves the container's OWN cgroup ceiling (`--memory TEST_MEMORY`) as the
    # candidate -- a question nobody could answer afterwards, because dmesg had
    # rotated and the container was gone. Docker knows definitively whether its
    # own ceiling did it; this is where that answer survives the container.
    #
    # Tri-state, and the third state is load-bearing as usual. None means "the
    # record does not say" -- every manifest written before this field existed,
    # every full run (no slice container to inspect), and any inspect that could
    # not answer. False is an OBSERVATION: docker was asked and said no, so the
    # kill came from somewhere else. A reader may name the memory ceiling only
    # on an explicit True; blaming a cgroup on the strength of None is the
    # fabricated cause this project refuses everywhere else.
    #
    # Declared LAST so no positional construction of this dataclass shifts.
    oom_killed: bool | None = None
    # cassini-fcfa: whether cassini's own REAPER killed this slice at its TTL
    # (lifecycle.reaped_at_ttl() states the rule). reaper.plan() removes a
    # run-scoped container past its expiry even while it runs, which is a
    # SIGKILL and an exit of 137, and with nothing recording it the caller
    # read that as the kernel's OOM-killer. The supervisor outlives the slice,
    # so it is the one process that can witness this, and this is where the
    # verdict survives it.
    #
    # Tri-state as usual. True: the slice was SIGKILLed at or after its own
    # expiry, and no container was left to inspect (the reaper's `rm -f`
    # removes it). False is an observation: a SIGKILL inside the TTL, or one
    # whose container docker could still describe. None: the record does not
    # say. That covers every exit that was not a SIGKILL, every full run, and
    # every manifest written before this field existed. A reader may name
    # the TTL only on an explicit True.
    #
    # Declared after `oom_killed` so no positional construction shifts.
    reaped_at_ttl: bool | None = None
    # The slice's expiry beside the verdict above whenever that verdict has an
    # answer: the evidence it rests on, and the instant a reader is told the
    # slice was reaped at. Since cassini-rmo4.2 it is derived the way the
    # reaper derives it, the slice's own State.StartedAt plus its TTL, as an
    # ISO string; a record written before then carries the stamped label's.
    # Kept a string, not re-parsed, for the reason `displaced_at` gives.
    slice_expires_at: str | None = None


def path_for(results_dir: str) -> str:
    return os.path.join(results_dir, MANIFEST_NAME)


# cassini-cuhw. Every record above is written AFTER a run's command returns
# (the earliest is cassini-3jj6's provisional copy), so a supervisor killed
# mid-command -- the reaper's `docker rm -f` at its 6h TTL, an OOM, a reboot --
# leaves nothing on the box that says the run ever started. `cassini status`
# could then only report the slot's PREDECESSOR's record, or nothing, for a run
# that plainly existed (salesagent run faddb7f4, worker-a-vm, 2026-11-21).
#
# This marker is the one statement a run makes about itself BEFORE its work:
# which run, which worktree, when. It is deliberately NOT a Manifest -- its own
# file name, its own dataclass, no exit code, no results -- because a marker
# read as a record would report a run that never finished as one that did.
# No manifest reader opens this name; `remote_run_started()` in main.py is its
# one reader, and it matches the marker's run id against the run it is asked
# about rather than trusting the file's existence or its age (bd memory
# cassini-shared-directory-no-ownership-marker).
#
# ONE slot per workdir, like MANIFEST_NAME, so it always names the run that
# STARTED last there; comparing its run id with the manifest's is what says
# "this run started and left no record".
RUN_STARTED_NAME = "run-started.json"


@dataclass(frozen=True, slots=True)
class RunStarted:
    """A run's statement, made before its command starts, that it started.

    Never a verdict. It carries no exit code on purpose: nothing about how the
    run ended is known when it is written."""

    run_id: str
    wid: str
    # The supervisor's own RFC 3339 UTC stamp, as written. Kept a string for
    # the reason `Manifest.displaced_at` gives.
    started_at: str
    # `labels.Kind`'s value ("run" or "test"), for the reason `Manifest.kind`
    # gives; None when the record does not say.
    kind: str | None = None
    suites: tuple[str, ...] = ()


def run_started_path_for(results_dir: str) -> str:
    return os.path.join(results_dir, RUN_STARTED_NAME)


def write_run_started(results_dir: str, marker: RunStarted) -> None:
    """Write `marker` atomically, by the mechanism `write()` uses and with the
    same cross-identity permissions. Does not touch `MANIFEST_NAME`, and does
    no displaced-record preservation: the marker is not a record of a run."""
    os.makedirs(results_dir, exist_ok=True)
    try:
        os.chmod(results_dir, 0o777)
    except PermissionError:
        pass
    payload = dict(asdict(marker))
    payload["suites"] = list(marker.suites)
    _write_json(results_dir, run_started_path_for(results_dir), payload)


def run_started_from_dict(raw: object) -> RunStarted | None:
    """The payload-to-`RunStarted` parse, or None for anything that does not
    carry a run id, a wid and a start time. Never raises. A marker without a
    run id names no run, so it cannot be matched against one."""
    if not isinstance(raw, dict):
        return None
    run_id, wid, started_at = raw.get("run_id"), raw.get("wid"), raw.get("started_at")
    if not (
        isinstance(run_id, str)
        and run_id
        and isinstance(wid, str)
        and wid
        and isinstance(started_at, str)
        and started_at
    ):
        return None
    suites = raw.get("suites")
    return RunStarted(
        run_id=run_id,
        wid=wid,
        started_at=started_at,
        kind=_parse_kind(raw.get("kind")),
        suites=tuple(s for s in suites if isinstance(s, str)) if isinstance(suites, list) else (),
    )


def displaced_name(run_id: str) -> str:
    """The relative filename `run_id`'s own record is preserved under when a
    LATER run of the same worktree overwrites `MANIFEST_NAME` (cassini-98i4).

    ONE function decides this spelling, for the same reason
    `supervisor.supervisor_log_name()` does: `sync.clean_sweep_protects()`
    must spare exactly the family this writes, and `main.reconcile()` must
    find exactly the file it wrote. Two hand-written copies of a filename
    convention is how the slice report came to be swept out from under a live
    slice (cassini-5j42/cassini-ksd2).
    """
    return f"{MANIFEST_DISPLACED_PREFIX}{run_id}{MANIFEST_DISPLACED_SUFFIX}"


def displaced_path_for(results_dir: str, run_id: str) -> str:
    return os.path.join(results_dir, displaced_name(run_id))


def _payload(manifest: Manifest) -> dict:
    """The JSON-ready dict form of `manifest` -- tuples flattened to lists,
    nested dicts copied. One function, because `write()` and the preservation
    step below both serialize a Manifest and a second hand-written field
    treatment is how `remote_manifest_unchecked()` once drifted from this
    dataclass (cassini-jwcu)."""
    payload = dict(asdict(manifest))
    payload["suites"] = list(manifest.suites)
    payload["unhealthy_required"] = [dict(u) for u in manifest.unhealthy_required]
    payload["results_dirs"] = list(manifest.results_dirs)
    payload["results_dirs_vanished"] = list(manifest.results_dirs_vanished)
    payload["gate_steps"] = [dict(s) for s in manifest.gate_steps]
    return payload


def _write_json(results_dir: str, path: str, payload: dict) -> None:
    """`payload` at `path`, atomically and world-readable -- the mechanism
    `write()` has always used, shared with the preservation step so both make
    the same atomicity and cross-identity promises (cassini-qwv9/mn98)."""
    # 0666, not mkstemp's 0600. This is a statement about a run on a box
    # several identities share; one of them writing it and the rest unable
    # to read it makes the record useless to everyone but its author.
    # WORLD-writable, not merely group-writable -- cassini-qwv9 measured
    # that group-writable does not actually cross identities under
    # rootless Docker (see write()'s own docstring below).
    fsutil.write_atomically(path, json.dumps(payload, indent=2), mode=0o666)


def _preserve_displaced(results_dir: str, new_run_id: str) -> None:
    """Copy the record about to be overwritten aside, stamped with who is
    overwriting it and when (cassini-98i4 leg A).

    This is the one instant where the displaced run's own verdict still
    exists: `manifest.json` is a single slot per worktree, so the moment
    `write()` completes below, the previous run's exit code, suites and
    failure excerpt are gone and `cassini status <that run>` can only ever
    answer UNKNOWN. There is no later place to recover them from -- the design
    explicitly rejects reconstructing a verdict by parsing the raw suite log,
    which would be an unverifiable number flowing downstream as if it had been
    graded.

    Nothing is preserved when the record on disk names no run of its own
    (falsy-safe, like `read_verified()`: a record that never claimed an
    identity cannot be filed under one) or names the SAME run as the incoming
    write -- which is the ordinary case for cassini-3jj6 D2's
    provisional-then-final pair, and treating it as a displacement would make
    every run its own displacer.

    BEST-EFFORT, in the direction that matters: losing the previous run's
    record is the bug this closes, and losing the CURRENT run's record to an
    errand on the previous one's behalf would be the same bug with one more
    victim. Every failure here is reported and swallowed.
    """
    try:
        previous = read_unchecked(results_dir)
        if previous is None or not previous.run_id or previous.run_id == new_run_id:
            return
        stamped = replace(
            previous,
            displaced_by=new_run_id,
            displaced_at=datetime.now(timezone.utc).isoformat(),
        )
        _write_json(results_dir, displaced_path_for(results_dir, previous.run_id), _payload(stamped))
    except Exception as exc:  # noqa: BLE001 -- see this function's own contract
        print(
            f"[cassini] could not preserve the displaced run's manifest in {results_dir}: {exc}",
            file=sys.stderr,
            flush=True,
        )


def write(results_dir: str, manifest: Manifest) -> None:
    """Write atomically.

    A half-written manifest that still parses would attribute a partial run's
    numbers to a complete one — the same misattribution in a new place. Written
    to a temp file in the same directory and renamed, so a reader sees either
    the previous manifest or this one, never a fragment.

    cassini-mn98: the directory itself needs the same cross-identity write
    access the file below already reasons about. WORLD-writable, not merely
    group-writable -- cassini-qwv9 measured that group-writable does not
    actually cross identities under rootless Docker (a container's user
    namespace maps only its own invoker's uid; a directory owned by a
    DIFFERENT real identity, even one sharing a host Unix group, is outside
    that mapping and evaluated as "other" from inside the container).
    Best-effort: a chmod failure here (this identity does not own an
    already-existing dir another identity created) must not turn a real run
    into a lost one.

    cassini-98i4 leg A: before the replace, whatever record is already here --
    if it belongs to a DIFFERENT run -- is copied aside under its own run id
    (`_preserve_displaced()`), because this replace is the exact instant that
    run's verdict stops existing anywhere.
    """
    os.makedirs(results_dir, exist_ok=True)
    try:
        os.chmod(results_dir, 0o777)
    except PermissionError:
        pass
    _preserve_displaced(results_dir, manifest.run_id)
    _write_json(results_dir, path_for(results_dir), _payload(manifest))


class ManifestRunMismatch(Exception):
    """A manifest was read, but its run_id does not match the caller's
    expected_run_id -- unlike ManifestMissing (below), this names BOTH ids so
    a caller with its own diagnostic can report which run's manifest it
    actually found.

    This and ManifestMissing exist as TWO exceptions, not one, because
    collapsing them was itself the bug cassini-8aob closes: "there is no
    manifest here" and "there is a manifest here, but it is someone else's"
    are different facts a caller needs to react to differently (one may be
    entirely ordinary -- a run that has not finished yet -- the other is
    exactly the false-green this ticket exists to stop), and a reader that
    returns the same bare None for both leaves every caller unable to tell
    them apart, however carefully it is named."""

    def __init__(self, found_run_id: str, expected_run_id: str) -> None:
        super().__init__(f"manifest belongs to run {found_run_id!r}, not the expected {expected_run_id!r}")
        self.found_run_id = found_run_id
        self.expected_run_id = expected_run_id


class ManifestMissing(Exception):
    """read_verified() was asked to prove a manifest belongs to a specific
    run, and there was no usable manifest at `results_dir` to prove anything
    about -- no file, unparseable JSON, or a payload missing a required
    field. Raised, not returned as None, for the same reason
    ManifestRunMismatch is raised rather than folded into a bare Optional:
    a caller that needs identity proof must be able to tell "nothing to
    check" apart from "checked, and it disagrees" (cassini-8aob)."""

    def __init__(self, results_dir: str) -> None:
        super().__init__(f"no usable manifest at {results_dir!r}")
        self.results_dir = results_dir


def read_unchecked(results_dir: str) -> Manifest | None:
    """The manifest at `results_dir`, or None when there isn't a usable one.

    UNCHECKED, and that is the entire contract: this function does not know,
    and does not ask, which run it is supposed to belong to. There is no
    expected_run_id parameter here at all -- not defaulted to None, simply
    absent -- so there is no keyword a caller could forget to pass and no
    silent default that quietly skips a check. A caller that needs identity
    proof calls read_verified() instead; a caller that has one (any reader
    that must not attribute local test-results/ to the wrong run) must go
    through results.attributed_results(), which requires a Manifest object
    as an argument in the first place, not a path.

    None covers every result directory produced before this module existed,
    plus corruption -- a reader that raised on either could not ship, and
    both are ordinary, not exceptional.
    """
    return _read_path(path_for(results_dir))


def _read_path(path: str) -> Manifest | None:
    """The record in the file at `path`, parsed by `from_dict()`; None when
    the file is missing, unreadable, or not a record."""
    try:
        with open(path) as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    return from_dict(raw)


def from_inventory_dict(raw: dict) -> Manifest | None:
    """Read a worker inventory without discarding malformed ownership fields.

    Ordinary readers tolerate optional fields for historical compatibility.
    Authoritative ingestion must refuse a malformed declaration instead of
    silently publishing a copy without the artifacts that declaration named.
    """
    record = from_dict(raw)
    if record is None:
        return None
    if (
        raw.get("results_dirs", []) != list(record.results_dirs)
        or raw.get("log_path") != record.log_path
        or raw.get("image_events_path") != record.image_events_path
        or (raw.get("finalized") is not None and type(raw["finalized"]) is not bool)
    ):
        raise ValueError("invalid completed-run artifact declaration")
    names = (
        record.wid,
        record.run_id,
        *record.results_dirs,
        *filter(None, [record.log_path, record.image_events_path]),
    )
    if any(not name or name in {".", ".."} or os.path.basename(name) != name or "\0" in name for name in names):
        raise ValueError("invalid completed-run artifact declaration: unsafe artifact name")
    return record


def from_dict(raw: dict) -> Manifest | None:
    """The payload-to-`Manifest` half of `read_unchecked()`, factored out so
    a caller holding a manifest payload fetched some OTHER way than this
    module's own local `open()` -- main.py's `remote_manifest_unchecked()`,
    which fetches `manifest.json` bytes over ssh rather than opening a local
    path -- still builds a real `Manifest` through the ONE place that knows
    this dataclass's field list, rather than hand-duplicating it a second
    time (cassini-jwcu: that duplication is exactly how `provisioning_error`
    had to be added to main.py's own copy by hand after landing here first).

    None on a payload missing a required field, or one malformed enough that
    a required field will not even coerce -- the same "degrade to None
    rather than raise" contract `read_unchecked()` has always made to ITS
    callers, now made to any caller of this function too.
    """
    try:
        return Manifest(
            run_id=str(raw["run_id"]),
            wid=str(raw["wid"]),
            suites=tuple(str(s) for s in raw["suites"]),
            exit_code=int(raw["exit_code"]),
            # Additive field (cassini-zho8): absent on every manifest written
            # before it existed, and malformed the same way an old manifest
            # written by a supervisor that could not reach the daemon at
            # write-time would be -- both read as "nothing captured" rather
            # than invalidating the whole manifest, which the CORE fields
            # above are still right to do.
            unhealthy_required=_parse_unhealthy_required(raw.get("unhealthy_required")),
            # Additive and tri-state: absent reads as None ("not known"), never
            # as 0 ("executed nothing"). A malformed value reads as None too --
            # the same degrade-rather-than-invalidate rule as the field above.
            executed=_parse_executed(raw.get("executed")),
            # Additive (cassini-8aob): absent on every manifest written before
            # this field existed, and malformed the same way -- both read as
            # "nothing enumerated" rather than invalidating the manifest.
            results_dirs=_parse_results_dirs(raw.get("results_dirs")),
            # Additive and tri-state (cassini-q1tg): absent reads as None ("no
            # failure recorded"), never as "" -- the same degrade-rather-than-
            # invalidate rule as the fields above.
            provisioning_error=_parse_provisioning_error(raw.get("provisioning_error")),
            # Additive and tri-state (cassini-sk6l): absent reads as None ("no
            # persisted log for this run"), never as "" -- the same degrade-
            # rather-than-invalidate rule as the fields above.
            log_path=_parse_log_path(raw.get("log_path")),
            # Additive and tri-state (cassini-unhj): absent reads as None ("no
            # image-events window captured"), never as "" -- the same
            # degrade-rather-than-invalidate rule as the fields above.
            image_events_path=_parse_image_events_path(raw.get("image_events_path")),
            # Additive and tri-state (cassini-armt): absent reads as None ("no
            # excerpt captured"), never as "" -- the same degrade-rather-than-
            # invalidate rule as the fields above.
            failure_excerpt=_parse_failure_excerpt(raw.get("failure_excerpt")),
            # Additive and tri-state (cassini-ihks): absent reads as None ("the
            # record does not say"), never as "run" -- the same degrade-rather-
            # than-invalidate rule as the fields above, and here it is also the
            # whole point: a fabricated kind is the bug.
            kind=_parse_kind(raw.get("kind")),
            # Additive (cassini-5lzl): absent on every manifest written before
            # this field existed, and malformed the same way -- both read as
            # "this run graded no steps" rather than invalidating the manifest.
            # Never as "the steps passed": a step nobody graded has no verdict.
            gate_steps=_parse_gate_steps(raw.get("gate_steps")),
            # Additive and tri-state (cassini-98i4): absent reads as None
            # ("this record does not say it was displaced"), never as "" --
            # the same degrade-rather-than-invalidate rule as the fields above.
            # Only ever present on a preserved copy.
            displaced_by=_parse_displaced_by(raw.get("displaced_by")),
            displaced_at=_parse_displaced_at(raw.get("displaced_at")),
            # Additive and tri-state (cassini-3jj6): absent reads as None ("the
            # record does not say"), which every FINAL and every pre-existing
            # manifest is -- never as False, which would report a fully graded
            # run as one whose grading never ran.
            finalized=_parse_finalized(raw.get("finalized")),
            # Additive (cassini-4mjo): absent on every manifest written before
            # this field existed, and malformed the same way -- both read as
            # "this record does not say anything vanished", never as a claim
            # that something did. Parsed by the SAME function `results_dirs`
            # above uses: it is the same shape (a list of directory names) and
            # a second hand-written copy of that treatment is the drift
            # cassini-jwcu already paid for once.
            results_dirs_vanished=_parse_results_dirs(raw.get("results_dirs_vanished")),
            # Additive and tri-state (cassini-s9p9): absent reads as None ("the
            # record does not say whether docker blamed its own memory
            # ceiling"), never as False, which is a real observation this
            # record never made. Parsed by the same bool-only rule `finalized`
            # above uses, and for the same reason.
            oom_killed=_parse_oom_killed(raw.get("oom_killed")),
            # Additive and tri-state (cassini-fcfa): absent reads as None ("the
            # record does not say the reaper killed it"), never as False.
            # Bool-only, like `oom_killed` above and for the same reason.
            reaped_at_ttl=_parse_reaped_at_ttl(raw.get("reaped_at_ttl")),
            slice_expires_at=_parse_slice_expires_at(raw.get("slice_expires_at")),
        )
    except (KeyError, TypeError, ValueError):
        return None


def read_verified(results_dir: str, expected_run_id: str) -> Manifest:
    """The manifest at `results_dir`, PROVEN to belong to `expected_run_id`,
    or an exception that names exactly why not.

    This is the VERIFIED half of the split read_unchecked() is the other
    half of: it either hands back a Manifest a caller may trust to be this
    run's own, or it raises -- never a bare None that a caller could
    mistake for "nothing to worry about" and read on past. Raises
    ManifestMissing when there is nothing usable at results_dir at all, and
    ManifestRunMismatch when there is a manifest but it names a different
    run -- two different facts, never collapsed into one (cassini-8aob: this
    module's own read_unchecked()/load() used to do exactly that, hiding the
    same disease this whole ticket exists to close one level deeper than the
    callers who read it were ever told about).

    expected_run_id must be truthy: an accessor whose entire purpose is
    proving identity cannot prove it against nothing. A caller with no real
    id to check should call read_unchecked() instead of passing one in --
    that is a different, honestly-unchecked request, not this one.

    The one exception to "prove or raise": when the manifest FOUND here
    carries an empty run_id (every manifest written before that field
    existed, or a payload where it failed to parse as truthy), there is
    nothing on this side to compare against either, and the comparison is
    skipped -- mirroring cassini/lifecycle.py's stale_from_previous_runs()
    idiom for the same "cannot decide" shape. This is not the same skip
    load() used to make: the OTHER side (expected_run_id) is never allowed
    to be empty here, only got.run_id may be.
    """
    if not expected_run_id:
        raise ValueError("read_verified() requires a real expected_run_id; call read_unchecked() when there is none")
    got = read_unchecked(results_dir)
    if got is None:
        raise ManifestMissing(results_dir)
    if got.run_id and got.run_id != expected_run_id:
        raise ManifestRunMismatch(got.run_id, expected_run_id)
    return got


def read_own(results_dir: str, run_id: str) -> Manifest | None:
    """The record `run_id` itself wrote in `results_dir`, or None when that
    directory holds none.

    Its `MANIFEST_NAME` while the run still holds that one slot, and, once a
    later run of the worktree took it, the copy `write()` kept aside under
    `displaced_name(run_id)` (cassini-98i4). A record counts only when its
    run id EQUALS `run_id`. That is stricter than `read_verified()`, which
    lets a record with an empty run id through, for the reason
    `model.RunState.record` gives: a record that names no run proves nothing
    about this one. So a reader that must prove which run a result directory
    belongs to asks this, never the slot alone, and never the shape of a
    name (results.read_pull_marker, cassini-2i57.12).
    """
    if not run_id:
        return None
    for path in (path_for(results_dir), displaced_path_for(results_dir, run_id)):
        got = _read_path(path)
        if got is not None and got.run_id == run_id:
            return got
    return None


def _parse_executed(raw: object) -> int | None:
    """Best-effort parse of the optional executed count. Never raises.

    Anything that is not a usable non-negative integer reads as None, i.e. "not
    known". It must never read as 0: that would state the run executed nothing,
    which is a claim this function has no evidence for.
    """
    # bool is an int subclass, so True would otherwise parse as 1.
    if not isinstance(raw, (int, float, str)) or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _parse_unhealthy_required(raw: object) -> tuple[dict, ...]:
    """Best-effort parse of the optional field above -- never raises, so a
    malformed or absent value degrades to "nothing captured" rather than
    invalidating fields that parsed fine."""
    if not isinstance(raw, list):
        return ()
    return tuple(item for item in raw if isinstance(item, dict))


def _parse_gate_steps(raw: object) -> tuple[dict, ...]:
    """Best-effort parse of the optional field above -- never raises, so a
    malformed or absent value degrades to "this run graded no steps" rather
    than invalidating fields that parsed fine.

    Entries missing a `name` are dropped rather than kept: every reporting
    line about a step is keyed on its name, and an unnamed verdict cannot be
    rendered as anything a reader could act on. Dropping it leaves the step
    unaccounted for, which the expected-vs-recorded reconciliation in
    `results.py` then reports as ABSENT -- the honest answer -- instead of
    printing a nameless verdict.
    """
    if not isinstance(raw, list):
        return ()
    return tuple(item for item in raw if isinstance(item, dict) and item.get("name"))


def _parse_results_dirs(raw: object) -> tuple[str, ...]:
    """Best-effort parse of the optional DIRECTORY-NAME-LIST fields above --
    `results_dirs` and `results_dirs_vanished`, which carry the same shape and
    are parsed here once rather than twice. Never raises, so a malformed or
    absent value degrades to "nothing enumerated" rather than invalidating
    fields that parsed fine. Absent must never read as "read whatever is on
    disk instead" -- that fallback is the exact inference these fields exist
    to replace."""
    if not isinstance(raw, list):
        return ()
    return tuple(str(item) for item in raw if isinstance(item, str))


def _parse_provisioning_error(raw: object) -> str | None:
    """Best-effort parse of the optional field above -- never raises, so a
    malformed or absent value degrades to None ("no failure recorded")
    rather than invalidating fields that parsed fine. Must never read a
    malformed value as an empty string -- a false claim that a failure was
    recorded but named nothing."""
    if not isinstance(raw, str) or not raw:
        return None
    return raw


def _parse_log_path(raw: object) -> str | None:
    """Best-effort parse of the optional field above -- never raises, so a
    malformed or absent value degrades to None ("no persisted log for this
    run") rather than invalidating fields that parsed fine. Must never read
    a malformed value as an empty string -- a false claim that a log was
    captured but named nowhere to find it."""
    if not isinstance(raw, str) or not raw:
        return None
    return raw


def _parse_image_events_path(raw: object) -> str | None:
    """Best-effort parse of the optional field above -- never raises, so a
    malformed or absent value degrades to None ("no image-events window
    captured") rather than invalidating fields that parsed fine. Must never
    read a malformed value as an empty string -- a false claim that a window
    was captured but named nowhere to find it."""
    if not isinstance(raw, str) or not raw:
        return None
    return raw


def _parse_kind(raw: object) -> str | None:
    """Best-effort parse of the optional field above -- never raises, so a
    malformed or absent value degrades to None ("the record does not say")
    rather than invalidating fields that parsed fine.

    Validated against `labels.Kind`'s own members rather than accepted as any
    string: a reader branches on this, and a value no reader recognises would
    silently take whichever branch "not a slice" happens to be -- the same
    fabricated answer a default of "run" would give, arrived at by accident
    instead of on purpose.
    """
    if not isinstance(raw, str):
        return None
    return raw if raw in {k.value for k in labels.Kind} else None


def _parse_displaced_by(raw: object) -> str | None:
    """Best-effort parse of the optional field above -- never raises, so a
    malformed or absent value degrades to None ("this record does not say it
    was displaced") rather than invalidating fields that parsed fine. Must
    never read a malformed value as an empty string -- a claim that a
    displacement happened while naming no displacer is worse than silence,
    because the whole point of the field is naming one."""
    if not isinstance(raw, str) or not raw:
        return None
    return raw


def _parse_displaced_at(raw: object) -> str | None:
    """Best-effort parse of the optional field above -- same contract as
    `_parse_displaced_by`. The stamp is NOT re-parsed into a datetime here: a
    time this reader cannot understand is still evidence, and dropping it
    would leave a record that says it was displaced and refuses to say when."""
    if not isinstance(raw, str) or not raw:
        return None
    return raw


def _parse_finalized(raw: object) -> bool | None:
    """Best-effort parse of the optional field above -- never raises.

    Only a real bool answers; anything else (absent, a string, a number)
    degrades to None, "the record does not say". Deliberately NOT truthiness:
    `bool("no")` is True, and reading a malformed value as False would mark a
    fully graded run provisional -- while reading one as True would do the
    reverse and hand a reader a false green, which is the failure this whole
    field exists to prevent."""
    return raw if isinstance(raw, bool) else None


def _parse_oom_killed(raw: object) -> bool | None:
    """Best-effort parse of the optional field above -- never raises.

    Only a real bool answers, exactly as `_parse_finalized` above: absent, a
    string, a number all degrade to None ("the record does not say"). NOT
    truthiness, because the value this field carries arrives as the TEXT docker
    prints (`"false"`), and `bool("false")` is True -- reading a malformed
    value that way would blame the memory ceiling for a kill nothing attributed
    to it, which is a fabricated cause, not a cautious one."""
    return raw if isinstance(raw, bool) else None


def _parse_reaped_at_ttl(raw: object) -> bool | None:
    """Best-effort parse of `reaped_at_ttl` -- never raises. Only a real bool
    answers, by the rule `_parse_oom_killed` states: reading a malformed value
    by truthiness would blame the TTL for a kill nothing attributed to it."""
    return raw if isinstance(raw, bool) else None


def _parse_slice_expires_at(raw: object) -> str | None:
    """Best-effort parse of `slice_expires_at` -- never raises. A non-string
    or empty value degrades to None ("the record does not say"), never "",
    which would claim an expiry was recorded and name none."""
    if not isinstance(raw, str) or not raw:
        return None
    return raw


def _parse_failure_excerpt(raw: object) -> str | None:
    """Best-effort parse of the optional field above -- never raises, so a
    malformed or absent value degrades to None ("no excerpt captured")
    rather than invalidating fields that parsed fine. Must never read a
    malformed value as an empty string -- a false claim that the run's own
    output was captured and said nothing."""
    if not isinstance(raw, str) or not raw:
        return None
    return raw
