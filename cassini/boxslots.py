"""The run slots on a machine's box, asked through cassini/slots.py piped to it (cassini-2i57.10).

Every question about a box's run slots is slots.py's own command line, run
there: runtime.run_slot_script reads this checkout's cassini/slots.py and
pipes it to `python3 -` on the named machine (a local `bash -c` when that machine is
this process's own and this process is on it). The decision has to be made
under the box's admission lock on its own filesystem, and the box may not
have cassini installed, or may have main's: the script it runs is this
checkout's, whatever the box has. Not a Docker command, so the transport is
not pinned to a daemon (`pin_docker=False`). The script answers in one JSON
line, read back by `slots.parse_reply()` (cassini-2i57.3).

Every verb is handed the machine it asks (`host`), and names it to
`run_slot_script(host=...)`: a reservation reaches the machine placement chose
before the process is pinned there, the fleet's look reads every machine at
once, and the delete gate fences a machine the process never ran on. None
of them may fall back to the process's REMOTE_TEST_HOST, which main's
`_asking` once rewrote around the reservation (the review's LR-02 and PP-08,
and docs/architecture/principles.md, "Hand out a capability").

The verbs:

- `reserve`: a slot for a run that is about to sync, refused against the
  placed machine's own limit (cassini-9rx5.43, cassini-2i57.3)
- `release` and `reap`: a reservation handed back, and the expired ones
  removed
- `listing`: the slots taken there, for the fleet's look (cassini-2i57.25)
- `fence`, `last_reading`, `unfence`, `vacancy`: the delete gate's fence and
  its readings (cassini-2i57.9)

One contract for all of them: the box's answer, or `SlotScriptFailed` when
the box could not be asked or did not answer as the script does. The box's
own refusals that the caller acts on are slots.py's types: `slots.SlotsBusy`
from `reserve` and `fence`, `slots.FenceLost` and `slots.FenceExpired` from
`last_reading`.
"""

from __future__ import annotations

from cassini import runtime, slots

# How long one round trip may take: an ssh connection and a file or two
# written or read.
SCRIPT_TIMEOUT_S = 60.0


class SlotScriptFailed(RuntimeError):
    """The box could not be asked to run cassini/slots.py, or did not answer
    the way its main() does. The caller says why; unknown admission never
    authorizes a run. A failed hand-back is left to the reservation's TTL.

    `returncode` is the transport's exit status, or None when the transport
    itself raised before it ran (a fork refused, ssh missing), so the fleet
    can tell a failure in the controller from one on the way, ssh's 255, or
    on the machine (cassini-2i57.9)."""

    def __init__(self, message: str, returncode: int | None = None, detail: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        # The last line the transport printed, ssh's own complaint above all.
        self.detail = detail


def _ask(*args: str, host: str) -> slots.Reply:
    """slots.main(args), run on the box of the machine `host`, its one reply
    line read back. Raises SlotScriptFailed for anything else: a transport
    that fails, or a reply that is not the script's (a traceback, python3
    missing)."""
    try:
        result = runtime.run_slot_script(args, host=host, timeout=SCRIPT_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 -- the transport's own failure, reported by the caller
        raise SlotScriptFailed(f"{type(exc).__name__}: {exc}") from exc
    out, err = result.stdout or "", result.stderr or ""
    try:
        return slots.parse_reply(out)
    except ValueError:
        detail = (err.strip() or out.strip()).splitlines()
        last = detail[-1] if detail else ""
        raise SlotScriptFailed(f"exit {result.returncode}: {last or 'no output'}", result.returncode, last) from None


def _refused(reply: slots.Reply) -> SlotScriptFailed:
    """The box answered, and refused: its admission lock stayed held. Its own
    failure, not the way's, so it carries the script's busy exit."""
    return SlotScriptFailed(f"the box refused: {reply.refused}", slots.BUSY_EXIT)


def reserve(base: str, run_id: str, *, host: str, limit: int, count: int) -> slots.Reservation:
    """Reserve one of `host`'s run slots for `run_id` (slots.reserve, on its
    box, by its clock), refused once `limit` of them are taken: the placed
    machine's own limit (its max_runs; a temporary server's is its pool's
    runs_per_server), never the box's cap (cassini-2i57.3). `count` only
    provisions a box that records no cap, as the supervisor would.

    Raises slots.SlotsBusy, naming what takes each slot, when the box
    refuses."""
    reply = _ask("take", base, run_id, str(count), str(limit), host=host)
    if reply.refused is not None:
        raise slots.SlotsBusy(reply.refused)
    if reply.reserved is None:
        raise SlotScriptFailed(f"the box answered a take with {reply}", 0)
    return reply.reserved


def renew(base: str, run_id: str, *, host: str, until: float) -> slots.Reservation:
    """Renew this exact run's live preparation reservation on the named box."""
    reply = _ask("renew", base, run_id, "--until", str(until), host=host)
    if reply.refused is not None:
        raise slots.SlotsBusy(reply.refused)
    if reply.reserved is None:
        raise SlotScriptFailed("the box did not confirm the reservation renewal", 0)
    return reply.reserved


def release(base: str, run_id: str, *, host: str) -> None:
    """Hand `run_id`'s reservation on `host` back, for a run that will not
    start. A reservation not handed back frees its slot at its TTL anyway."""
    reply = _ask("release", base, run_id, host=host)
    if reply.refused is not None:
        raise _refused(reply)


def reap(base: str, *, host: str) -> list[slots.Reservation]:
    """Remove `host`'s reservations past their TTL, by its box's clock, and
    return the ones that went."""
    reply = _ask("reap", base, host=host)
    if reply.refused is not None:
        raise _refused(reply)
    return list(reply.reaped)


def listing(base: str, *, host: str) -> slots.Listing:
    """The run slots taken on `host` (slots.listing, on its box, by its
    clock): every slot a supervisor holds, named by its holder's record or
    unknown, and every live reservation (cassini-2i57.25).

    A refusal is a SlotScriptFailed too: a listing that did not come back is
    never one with nothing taken."""
    reply = _ask("list", base, host=host)
    if reply.refused is not None:
        raise _refused(reply)
    if reply.listed is None:
        raise SlotScriptFailed(f"the box answered a listing with {reply}", 0)
    return reply.listed


def fence(base: str, op: str, ttl_s: float, *, host: str) -> slots.Fence:
    """Fence `host`'s box for the fleet's deletion `op` (slots.fence, on its
    box, by its clock, cassini-2i57.9): no reservation and no acquire is
    admitted there for `ttl_s` seconds, or until `op` removes it.

    Raises slots.SlotsBusy when another operation's live fence holds the
    box."""
    reply = _ask("fence", base, op, str(ttl_s), host=host)
    if reply.refused is not None:
        raise slots.SlotsBusy(reply.refused)
    if reply.fenced is None:
        raise SlotScriptFailed(f"the box answered a fence with {reply}", 0)
    return reply.fenced


def last_reading(base: str, op: str, *, host: str) -> slots.Listing:
    """The deletion `op`'s last reading of `host`'s box (slots.last_reading),
    under its admission lock: the held slots and live reservations.

    Raises slots.FenceLost when the box's fence no longer holds `op`, and
    slots.FenceExpired when it does but expired by the box's clock."""
    reply = _ask("last", base, op, host=host)
    if reply.lost is not None:
        raise slots.FenceLost(reply.lost)
    if reply.expired is not None:
        raise slots.FenceExpired(reply.expired)
    if reply.refused is not None:
        raise SlotScriptFailed(f"the box refused: {reply.refused}", slots.BUSY_EXIT)
    if reply.last is None:
        raise SlotScriptFailed(f"the box answered a last reading with {reply}", 0)
    return reply.last


def unfence(base: str, op: str, *, host: str) -> bool:
    """Remove `host`'s fence if the deletion `op` holds it (slots.unfence),
    and say whether it did."""
    reply = _ask("unfence", base, op, host=host)
    if reply.unfenced is None:
        raise SlotScriptFailed(f"the box answered an unfence with {reply}", 0)
    return reply.unfenced


def vacancy(base: str, *, host: str) -> slots.Vacancy:
    """What `host`'s box holds (slots.vacancy, on its box, by its clock): its
    slots that are not free and the run directories in `base`, for the
    fleet's deletion with no copy (cassini-2i57.9)."""
    reply = _ask("vacancy", base, host=host)
    if reply.refused is not None:
        raise _refused(reply)
    if reply.vacancy is None:
        raise SlotScriptFailed(f"the box answered a vacancy with {reply}", 0)
    return reply.vacancy
