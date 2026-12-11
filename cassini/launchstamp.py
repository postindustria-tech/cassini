"""Which box each worktree's work, and each full run, launched against. This machine's memory.

Two records, both written at launch by `lifecycle.launch()` and read back by
the read-side commands. They exist so that a reading of the WRONG box is
distinguishable from a reading of the right one.

cassini-dche: an agent asked for `worker-a-vm`, its environment never reached
the process, and everything it then saw described `worker-vm` — correctly,
plausibly, and about somebody else's work. Provenance on the host itself
(`runtime.host_source()`) makes that visible AT the moment of the launch; this
makes it visible AFTERWARDS, when a poll of a worktree lands on a box that
worktree never launched against. cassini-ihks reported the same confusion from
the other end (an env-less `cassini status` querying the default box about a
run that was launched elsewhere) and its own notes proposed exactly this
stamp.

**The last launch, per worktree id** (`last_host()`): the box this worktree's
most recent launch of either kind went to. It is NOT authority for anything:
nothing branches on it, nothing refuses because of it, no run is routed by it,
and it feeds one warning (HOST CHANGED) and nothing else. sync.py's own
per-host stamp learned that lesson the expensive way (cassini-0cz0 — "a
per-machine note cannot answer a question about a shared, multi-writer
destination"), and the same reasoning applies here with more force: this file
is rewritten by every launch of the worktree, from ONE machine's cassini
processes, and says nothing about what any box actually holds.

**Each full run's launch record, per run id** (`LaunchRecord`: `complete()`,
`full_runs()`): the machine one full run launched on. Under a fleet
configuration this one IS authority, for one question no box can answer: which
machine to read about a run (cassini-9rx5.12). Placement pins the machine for
the run's own process only, so this record is where the answer survives into
the next command. When the caller pins no host, `main.resolve_run_host()`, the
one answer to "which machine is this run on" (cassini-2i57.6), sends `status`,
`fetch`, `follow`, `logs`, `kill`, `containers` and `is-live` to the named
run's machine, or to the newest full run's when no run is named, naming the
record as the host's origin; and `main._place_on_fleet()` refuses a second
launch elsewhere while the newest full run's machine cannot be read
(`fleet.service.launch_host_unreadable()`).

What makes that authority safe where the last-launch record's would not be is
the key. A run's placement never changes after its launch, and each record is
written once, by the one process that launched that run, and never rewritten:
it cannot go stale, and no other writer can overwrite it. Keyed by worktree it
was neither (cassini-9rx5.35): the second full run of one worktree, placed on
another machine, replaced the first's host, and every command about the first
run then read the second's machine. It still says nothing about what the box
holds — the command reads the box itself — and REMOTE_TEST_HOST always wins.

Full runs only (cassini-9rx5.14). A slice and a full run share a wid and both
launch through `lifecycle.launch()`; a slice is never placed, so it writes the
last-launch record only, and cannot move where a bare id reads. The HOST
CHANGED warning wants the last launch of either kind: cassini-dche's own
incident was a slice.

Under the user's cache dir, not the repo, for the same reason `_box_stamp_
path()` gives: it is a fact about THIS machine's relationship to a box, and
committing it or shipping it to the box would make it a claim about somebody
else. One file per worktree id (the last launch: one line, the host) and one
per full run (`full-run-placement/<wid>/<run id>`: one JSON object holding
the host and the launch time). Each is renamed into place whole, so a partial
parse is not possible. The directory keeps its old name: the type was renamed
from `Placement` to `LaunchRecord` (cassini-2i57.6), because a placement is
the fleet's decision (`fleet.service.Placement`) and this is a record of where
a run launched, and records already written must stay readable.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from typing import NamedTuple

from cassini import fsutil, model


class LaunchRecord(NamedTuple):
    """Where one full run launched, as this machine recorded it at the launch."""

    run_id: str
    host: str
    """The ssh alias `runtime.host()` named when the run launched."""
    launched_at: float
    """Unix seconds at the launch; what makes one run of a worktree the newest."""


def stamp_dir() -> str:
    """`$XDG_CACHE_HOME/cassini/last-launch-host`, or `~/.cache/...`:
    `fsutil.cache_dir`'s own convention for this machine's own cassini
    state."""
    return str(fsutil.cache_dir("last-launch-host"))


def placement_dir(wid: str) -> str:
    """`stamp_dir()`'s sibling holding `wid`'s full runs, one file per run id.

    A directory of its own, so no name in it can be mistaken for a wid in the
    last-launch record, and not the `last-full-run-host` directory the
    per-worktree record used, whose files would stand where these
    directories go."""
    return os.path.join(os.path.dirname(stamp_dir()), "full-run-placement", os.path.basename(wid))


def _path(wid: str, directory: str | None = None) -> str:
    # `os.path.basename` so a wid can never walk out of the stamp directory.
    # wids are `prefix + 8 hex chars` by construction (main.worktree_id), but
    # every read-side command accepts an id from the CALLER, and a path
    # traversal in a cache write is not the place to rely on that. A run id
    # is the caller's too, and goes through the same.
    return os.path.join(directory or stamp_dir(), os.path.basename(wid))


def record(wid: str, host: str, *, run_id: str, full_run: bool = False) -> None:
    """Remember that `wid`'s work most recently went to `host`, and, when
    `full_run`, that its run `run_id` did.

    Best-effort, and silent on failure BY DESIGN: this is called from
    `launch.launch()`, and a run that has already been accepted by the box
    must not fail because a cache directory was read-only. The cost of a
    missed stamp is one warning that does not fire later, which is exactly
    where this feature started, or, under a fleet, a command that reads the
    default host and says it has no record.

    Written to a temp file and renamed, so a concurrent reader sees either the
    previous content or the new one and never half of it. Two launches of the
    SAME worktree racing is a real shape here (a slice beside a full run share
    a wid — cassini-zn0's whole subject); for the last-launch record the last
    writer wins, which is the honest reading of "last launch". A full run's
    own record has one writer, its launch (cassini-9rx5.35), and a slice never
    writes one (cassini-9rx5.14).
    """
    _write(stamp_dir(), wid, host)
    if full_run:
        placed = {"host": host, "launched_at": time.time()}
        _write(placement_dir(wid), run_id, json.dumps(placed))


def _write(directory: str, name: str, content: str) -> None:
    with contextlib.suppress(OSError):
        os.makedirs(directory, exist_ok=True)
    # fsutil.write_atomically, the one atomic write (cassini-2i57.18); a
    # write that fails leaves the old record and no temp file behind.
    fsutil.write_atomically(_path(name, directory), content)


def last_host(wid: str) -> str | None:
    """The host `wid` last launched against, or None.

    None means "this machine has no record", which covers a worktree that has
    never launched, a stamp that could not be written, and an id belonging to
    somebody else's machine entirely. All three must read the same, because
    all three mean the same thing to the caller: there is nothing here to
    compare against, so say nothing.
    """
    try:
        with open(_path(wid)) as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def complete(wid: str, run_id: str) -> LaunchRecord | None:
    """The launch record of the one full run of `wid` that `run_id` names, or None.

    `run_id` is a whole run id or the eight characters a screen shows
    (`model.RunKey.shown`, cassini-c7vj): the exact id's record, else the one
    recorded full run of `wid` whose id it begins, matched by `model.RunKey`'s
    own rule. Raises `model.AmbiguousRunKey`, naming every candidate, when it
    begins two, rather than choosing a machine for either. None reads exactly
    as `last_host()`'s does: no such full run is recorded on this machine.

    The one completion of a run id against this machine's records
    (cassini-2i57.6): `main.resolve_run_host()` routes by it, and the HOST
    CHANGED warning compares with it, so a prefix the box can no longer show
    is still compared with the machine its run launched on.
    """
    exact = _read_record(placement_dir(wid), os.path.basename(run_id))
    if exact is not None:
        return exact
    key = model.RunKey(wid, run_id)
    named = [record for record in full_runs(wid) if key.names(wid, record.run_id)]
    if len(named) > 1:
        raise model.AmbiguousRunKey(key, [record.run_id for record in named])
    return named[0] if named else None


def full_runs(wid: str) -> list[LaunchRecord]:
    """Every full run of `wid` recorded on this machine, newest launch first.

    Empty when none is. A record that cannot be read or parsed is left out,
    as a stamp that was never written would be.
    """
    directory = placement_dir(wid)
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    found = [_read_record(directory, name) for name in names if not name.startswith(".tmp-")]
    return sorted((r for r in found if r is not None), key=lambda r: (r.launched_at, r.run_id), reverse=True)


def full_run_hosts() -> frozenset[str]:
    """Every host any full run's launch record on this machine names, every
    worktree's (cassini-2i57.9). The fleet's look reads it: a server one
    names had a run launched on it, so it may hold results, and the fleet
    never deletes it without a copy on the grounds that no look ever read
    it. A record that cannot be read is left out, as one never written
    would be; so is a directory that cannot be listed. A record can only
    block such a deletion, never allow one."""
    root = os.path.dirname(placement_dir("x"))
    try:
        wids = os.listdir(root)
    except OSError:
        return frozenset()
    return frozenset(record.host for wid in wids for record in full_runs(wid))


def find(run_id: str) -> model.RunKey | None:
    """Resolve a bare full-run id or prefix across this machine's worktrees.

    A run id is global; requiring its worktree before looking up its launch
    record makes the id printed by the launcher unusable on its own. Exact
    matches take precedence over prefixes, as `complete()` does. Ambiguity
    names every candidate and never picks a host.
    """
    root = os.path.dirname(placement_dir("x"))
    try:
        wids = os.listdir(root)
    except OSError:
        return None
    named = [model.RunKey(wid, r.run_id) for wid in wids for r in full_runs(wid) if r.run_id.startswith(run_id)]
    exact = [key for key in named if key.run_id == run_id]
    matches = exact or named
    if len(matches) > 1:
        raise model.AmbiguousRunKey(model.RunKey("recorded worktrees", run_id), [str(key) for key in matches])
    return matches[0] if matches else None


def _read_record(directory: str, run_id: str) -> LaunchRecord | None:
    try:
        with open(os.path.join(directory, run_id)) as fh:
            placed = json.load(fh)
        host, launched_at = str(placed["host"]).strip(), float(placed["launched_at"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return LaunchRecord(run_id=run_id, host=host, launched_at=launched_at) if host else None
