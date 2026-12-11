"""A machine's own record that its provider is reclaiming it, and the runs that ended with it (cassini-2i57.30).

EC2 posts a spot interruption notice two minutes before it stops or
terminates a Spot Instance, "on a best effort basis", at the instance
metadata's `spot/instance-action`; Azure posts a Scheduled Event `Preempt`
for a Spot VM up to 30 seconds ahead, also best effort. The sources, pinned
and quoted, are in docs/architecture/fleet-state.md, "Provider mapping".

Every fleet server runs a watcher, as root, from its cloud-init
(cassini/fleet/cloud-init.yaml, `reclaim-watch.py`). On a notice it writes
this record into each run root, beside the run directories as a pull marker
sits, naming every live run on the machine, and only then kills those runs'
supervisors. So a follower that reads its run's end, a supervisor that
exited, finds the record already there, and the record says why: the run
was not graded, it was reclaimed. `main.reconcile()` reads it for a run that
has no record of its own, pulls what the run left while the machine still
answers, and reports `reclaimed`, which exits 75.

This module is the record's one owner on both sides: its name, which the
cloud-init renders into the watcher (fleet/cloudinit.py), and its reader.
The watcher writes it with the standard library alone, since it cannot
import cassini, and tests/test_fleet_reclaim_watch.py reads what it writes
through `read()` here, so the two cannot drift.

The record is a claim any identity on the machine could write, since the
run roots are world-writable; a forged one can only make a run read
reclaimed and exit 75, "try again", never a pass.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

# In each run root, beside the run directories (model.RUN_ROOT, model.SLICE_ROOT).
RECORD_NAME = ".cassini-reclaimed.json"
# What a record says it is; a record of any other format ends no run.
FORMAT = 2
# Where Linux gives this boot's id, a random UUID each boot (proc(5),
# /proc/sys/kernel/random/boot_id). The watcher records it, and a reader
# takes a record only while the machine still answers with the same one: a
# machine that came back with /srv intact keeps its old record, and that
# record says nothing about any run of the new boot (the review of e5d68ae).
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
# The operation id of the fence the watcher takes on a notice, before it ends
# a run (cassini-2i57.60): the box's `.slots/draining` through cassini's own
# slot script, as the delete gate's and the idle guard's, so admission
# refuses a run placed there inside the notice, the gate and the guard leave
# the box to it, and nothing else removes it (docs/architecture/
# fleet-state.md, "Reclaim watcher"). It never reaches a label or a journal.
FENCE_OP = "reclaim"


@dataclass(frozen=True, slots=True)
class EndedRun:
    """One run the watcher ended: its run id, its worktree id, and its kind
    (labels.Kind's value), from its supervisor's labels. The run id is ""
    for a supervisor that carried none: the watcher records it by worktree
    and kind, since the machine is going either way."""

    run_id: str
    wid: str
    kind: str

    def names(self, wid: str, run_id: str | None, kind: str | None) -> bool:
        """Whether this is the run `run_id` of worktree `wid`, of `kind`. By
        run id when both sides hold one; otherwise by worktree, and only of
        the same kind, so a slice's end never reads as a full run's."""
        if run_id and self.run_id:
            return self.run_id == run_id
        return self.wid == wid and kind is not None and self.kind == kind


@dataclass(frozen=True, slots=True)
class Notice:
    """What the machine recorded: whose notice, its action and the time the
    provider gave for it, when the machine first saw it, the boot it saw it
    in, and the runs it ended."""

    provider: str
    action: str
    at: str
    noticed_at: str
    boot_id: str
    runs: tuple[EndedRun, ...]

    def ended(self, wid: str, run_id: str | None, kind: str | None, boot: Callable[[], str | None]) -> EndedRun | None:
        """The run this reclaim ended that is the run `run_id` of worktree
        `wid`, of `kind`, or None. `boot` reads the machine's current boot
        id, asked only once the record names the run; a record of another
        boot, or one the machine's boot id cannot be read to vouch for, ends
        nothing: never a reclaim on a guess."""
        found = next((run for run in self.runs if run.names(wid, run_id, kind)), None)
        if found is None or boot() != self.boot_id:
            return None
        return found

    def cause(self, machine: str) -> str:
        """The record, said in a sentence, naming the machine it is on."""
        at = f" at {self.at}" if self.at else ""
        return (
            f"its machine {machine} is being reclaimed by its provider ({self.provider}: {self.action}{at}, "
            f"noticed {self.noticed_at}), and the machine's reclaim watcher ended the run"
        )


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def read(payload: object) -> Notice | None:
    """The record a watcher wrote, from its parsed JSON, or None for
    anything else: no record, one of another format, one with no boot id,
    or one with no run in it. Never raises; a record it cannot read ends no
    run."""
    if not isinstance(payload, dict) or payload.get("format") != FORMAT:
        return None
    provider, action = _text(payload.get("provider")), _text(payload.get("action"))
    at, noticed_at = _text(payload.get("at")) or "", _text(payload.get("noticed_at"))
    boot_id, listed = _text(payload.get("boot_id")), payload.get("runs")
    if not (provider and action and noticed_at and boot_id) or not isinstance(listed, list):
        return None
    runs = []
    for entry in listed:
        if not isinstance(entry, dict):
            continue
        run_id, wid, kind = (_text(entry.get(key)) for key in ("run_id", "wid", "kind"))
        if wid:
            runs.append(EndedRun(run_id=run_id or "", wid=wid, kind=kind or ""))
    if not runs:
        return None
    return Notice(provider=provider, action=action, at=at, noticed_at=noticed_at, boot_id=boot_id, runs=tuple(runs))
