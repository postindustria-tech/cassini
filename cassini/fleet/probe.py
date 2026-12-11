"""Read a machine through cassini's own single-host observation.

The probe runs `cassini top --once` with `REMOTE_TEST_HOST` set to the
machine's alias, in a child process. A process boundary rather than a call
into `cassini.top`, because the single-host code reads its host from the
process environment (`runtime.host()`): observing several machines in one
process would mean mutating that global per machine, and the fleet must not
reach under the seam the daemon-boundary epic (cassini-ry7g) is rebuilding.
The child also inherits every guarantee the single-host poll already makes,
such as its tri-state `reachable` and `poll_complete` readings.

`top --once` rather than `stats --once`: measured on 2026-11-22 against
worker-a-vm under load, `stats --once` took 163 s and `top --once` 13.9 s.

cassini-2i57.25: a complete reading also holds the machine's run slots, the
ones its box reports reserved or held (with_slots): this branch's
cassini/slots.py, piped to `python3 -` on the box with its read-only `list`
verb, the way `cassini run` reserves a slot (boxslots.reserve), so it
reads any box whatever cassini that box has installed. No child process for
it: the listing names its machine (_run_remote's `host`, cassini-2i57.6)
instead of reading the process's host. Its answer rides inside the
Observation, so the second reading a deletion takes before it acts
(gate.read_again, cassini-2i57.9) reads the slots again too.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace

from cassini import boxslots, model
from cassini.fleet.domain import (
    FULL_RUN_KIND,
    FailedAt,
    Machine,
    Observation,
    ObservedSlot,
    SlotPhase,
    parse_top_once,
)
from cassini.runtime import HOST_ENV  # the variable the child's runtime.host() reads

__all__ = ["DEFAULT_TIMEOUT_S", "CassiniProbe", "parse_top_once", "slot_script_may_have_run", "with_slots"]

DEFAULT_TIMEOUT_S = 120.0


# ssh's own exit status when it could not connect or lost the connection
# (ssh(1), EXIT STATUS: "ssh exits with the exit status of the remote command
# or with 255 if an error occurred").
_SSH_FAILED = 255


def _where_listing_failed(exc: Exception) -> FailedAt:
    """Where a slot listing that raised `exc` failed (cassini-2i57.9): in
    the controller when the transport itself could not run here (a fork
    refused, ssh missing; boxslots.SlotScriptFailed with no exit status)
    or anything but the script's own failure was raised; on the way when
    ssh gave up (255) or did not answer in time; on the machine when the
    box answered with something that is not the script's reply. A negative
    exit status is the transport killed by a signal here, on the controller,
    never the machine's answer (the review of cassini-2i57.9's merge)."""
    if not isinstance(exc, boxslots.SlotScriptFailed):
        return FailedAt.CONTROLLER
    if exc.returncode is None:
        return FailedAt.TRANSPORT if isinstance(exc.__cause__, subprocess.TimeoutExpired) else FailedAt.CONTROLLER
    if exc.returncode < 0:
        return FailedAt.CONTROLLER
    return FailedAt.TRANSPORT if exc.returncode == _SSH_FAILED else FailedAt.MACHINE


# What ssh says when it could not connect, or could not log in, so the
# command never ran on the box (ssh(1); the thin review of cassini-2i57.9).
_NEVER_RAN = (
    "ssh: connect to host",
    "Could not resolve hostname",
    "Permission denied (",
    "Host key verification failed",
)


def slot_script_may_have_run(exc: Exception) -> bool:
    """Whether a call of the slot script that raised `exc` may have run on
    the box all the same: every failure but one the transport made before
    the command was sent (a fork refused or ssh missing here; ssh that
    could not connect or log in). A timeout, a connection lost after it was
    made, and a box that answered with no reply all may have; so may an
    unknown failure. The delete gate reports a fence it could not remove
    only when its take may have made one (fleet/fence.py).

    With no exit status, only an OSError, the process that never started,
    is a call that never ran: a transport that raised after the command
    finished (output it could not decode, say) may have run it. A marker
    counts only on ssh's own 255, never in a line the box printed (the thin
    review of cassini-2i57.9's fix commit)."""
    if not isinstance(exc, boxslots.SlotScriptFailed):
        return True
    if exc.returncode is None:
        return not isinstance(exc.__cause__, OSError)
    return not (exc.returncode == _SSH_FAILED and any(marker in exc.detail for marker in _NEVER_RAN))


def with_slots(machine: Machine, observation: Observation) -> Observation:
    """`observation` with the run slots `machine`'s box reports not free
    (cassini-2i57.25), or made incomplete, naming why, when they cannot be
    listed: a listing that did not come back is never one with nothing
    taken. An incomplete `observation` comes back as it is, and its box is
    not asked: nothing on it can be placed or called idle either way.

    A reservation is a full run's, since only `cassini run`, placing a full
    run, takes one. A held slot names the run and kind its supervisor
    recorded; a supervisor older than the holder record records none
    (cassini-2i57.68), and that slot reads unknown. A
    slot whose file is missing is unusable, reported with why, and counted
    neither free nor taken; one this identity cannot open, a reservation it
    cannot read, or a run root it cannot search fails the listing, so the
    reading is incomplete. It says where the listing failed (cassini-2i57.9):
    _where_listing_failed()."""
    if not observation.complete:
        return observation
    try:
        listed = boxslots.listing(model.run_root(), host=machine.ssh_alias)
    except Exception as exc:  # noqa: BLE001 -- the reading that names it is the report
        why = f"its run slots could not be listed: {exc}"
        return replace(
            observation,
            complete=False,
            error=f"{observation.error}; {why}" if observation.error else why,
            failed_at=_where_listing_failed(exc),
        )
    found = [ObservedSlot(r.slot, SlotPhase.RESERVED, r.run_id, FULL_RUN_KIND) for r in listed.reserved]
    found += [ObservedSlot(h.slot, SlotPhase.HELD, h.run_id, h.kind) for h in listed.held]
    found += [ObservedSlot(u.slot, SlotPhase.UNUSABLE, None, None, u.why) for u in listed.unusable]
    return replace(observation, slots=tuple(sorted(found, key=lambda s: (s.slot, s.phase.value))))


class CassiniProbe:
    """`MachineProbe` backed by `cassini top --once` in a child process.

    Never raises (ports.MachineProbe, cassini-2i57.5): a child that cannot
    start (a fork refused with EAGAIN, a descriptor table full), one that
    does not answer in time, exits non-zero, or prints anything but a
    reading, UTF-8 JSON that parse_top_once can use, is an incomplete
    reading naming why. So is one whose box's run slots cannot be listed
    (with_slots, cassini-2i57.25).

    Each says where it failed (cassini-2i57.9). A child that cannot start,
    exits non-zero, or prints no reading failed here, in the controller: its
    own cassini, its venv or its process table. One that does not answer in
    time failed on the way, the likelier of the two for a poll over ssh;
    a controller too loaded to answer in time reads every machine late, and
    a look of nothing but incomplete readings deletes nothing on them
    (reconcile). The reading itself says the rest (parse_top_once).
    """

    def __init__(self, timeout_s: float = DEFAULT_TIMEOUT_S) -> None:
        self._timeout_s = timeout_s

    def bounded(self, timeout_s: float) -> CassiniProbe:
        """This probe with no `top --once` child allowed to outlast
        `timeout_s` (cassini-2i57.67): a wait whose line promises the next
        look by a time of its own hands its probes' readings that much
        instead of this probe's own timeout, whichever ends first — a
        child `top --once` started just before the wait's deadline is
        killed at the deadline, not at its own 120 s. The slot listing a
        complete reading then takes (with_slots) keeps its own,
        minute-long bound, not this one."""
        return CassiniProbe(timeout_s=min(self._timeout_s, timeout_s))

    def observe(self, machine: Machine) -> Observation:
        env = {**os.environ, HOST_ENV: machine.ssh_alias}
        argv = [sys.executable, "-m", "cassini.main", "top", "--once"]
        try:
            done = subprocess.run(argv, env=env, capture_output=True, timeout=self._timeout_s, check=False)
        except subprocess.TimeoutExpired:
            return Observation(
                complete=False, error=f"no reading within {self._timeout_s:.0f}s", failed_at=FailedAt.TRANSPORT
            )
        except (OSError, ValueError) as exc:
            return Observation(
                complete=False,
                error=f"cassini top --once did not start: {type(exc).__name__}: {exc}",
                failed_at=FailedAt.CONTROLLER,
            )
        if done.returncode != 0:
            stderr = done.stderr.decode("utf-8", errors="replace")
            tail = (stderr.strip().splitlines() or ["no output"])[-1]
            return Observation(
                complete=False,
                error=f"cassini top --once exited {done.returncode}: {tail}",
                failed_at=FailedAt.CONTROLLER,
            )
        try:
            payload = done.stdout.decode("utf-8")
        except UnicodeDecodeError as exc:
            return Observation(complete=False, error=f"the reading is not UTF-8: {exc}", failed_at=FailedAt.CONTROLLER)
        return with_slots(machine, parse_top_once(payload))
