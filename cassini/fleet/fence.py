"""The deletion fence on a machine's box, through cassini/slots.py piped to it (cassini-2i57.9).

The delete gate (fleet/gate.py) fences a machine it read completely before it
copies and deletes it (docs/architecture/fleet-state.md, "Delete gate"):
`.slots/draining` under the box's admission lock, holding the operation's id
and its expiry by the box's clock. While it is live, the box admits no
reservation and no acquire. At its last step the gate reads, under the same
lock, that the fence still holds its id and which slots are held or
reserved; and every keep removes its own fence, which only its owner may.

It also reads what a box holds for the page's no-copy case 2 (`vacancy`): a
server no look ever read completely goes with no copy only when its box was
read and holds no slot taken and no run directory; a box it cannot read
leaves the copy, or the snapshot, to come first.

This adapter is ports.MachineFence over the slot script's `fence`, `last`,
`unfence` and `vacancy` verbs, piped to `python3 -` on the machine the way the look's
listing is (probe.with_slots, boxslots.listing): it names its machine
(_run_remote's `host`) rather than the process's pinned host, and needs no
cassini on the box. Never raises: every answer says why it failed.

Mixed versions: a supervisor built from a source cache that could not
refresh can predate the fence and ignore it (slots.py, "The deletion
fence"); the last reading keeps a server such a supervisor holds a slot on.
"""

from __future__ import annotations

from cassini import boxslots, model, slots
from cassini.fleet.domain import FULL_RUN_KIND, Machine, ObservedSlot, SlotPhase
from cassini.fleet.ports import FenceReading, FenceRefused
from cassini.fleet.probe import slot_script_may_have_run


class SlotFence:
    """`ports.MachineFence` over the box's slot script."""

    def take(self, machine: Machine, op: str, ttl_s: int) -> FenceRefused | None:
        try:
            boxslots.fence(model.run_root(), op, ttl_s, host=machine.ssh_alias)
        except slots.SlotsBusy as exc:
            return FenceRefused(f"another operation holds its fence: {exc}")
        except Exception as exc:  # noqa: BLE001 -- the answer that names it is the report
            return FenceRefused(f"its fence could not be taken: {exc}", may_hold=slot_script_may_have_run(exc))
        return None

    def last_reading(self, machine: Machine, op: str) -> FenceReading:
        try:
            listed = boxslots.last_reading(model.run_root(), op, host=machine.ssh_alias)
        except slots.FenceLost as exc:
            return FenceReading(lost=str(exc))
        except slots.FenceExpired as exc:
            return FenceReading(expired=str(exc))
        except Exception as exc:  # noqa: BLE001 -- the answer that names it is the report
            return FenceReading(error=f"its slots could not be read under its fence: {exc}")
        taken = [ObservedSlot(r.slot, SlotPhase.RESERVED, r.run_id, FULL_RUN_KIND) for r in listed.reserved]
        taken += [ObservedSlot(h.slot, SlotPhase.HELD, h.run_id, h.kind) for h in listed.held]
        return FenceReading(taken=tuple(sorted(taken, key=lambda s: (s.slot, s.phase.value))))

    def vacancy(self, machine: Machine) -> str | None:
        try:
            found = boxslots.vacancy(model.run_root(), host=machine.ssh_alias)
        except Exception as exc:  # noqa: BLE001 -- the answer that names it is the report
            return f"its box could not be read, so nothing vouches that it holds nothing: {exc}"
        if found.empty:
            return None
        parts = [
            f"{count} {what}"
            for count, what in (
                (len(found.listed.held), "run slot(s) held"),
                (len(found.listed.reserved), "run slot(s) reserved"),
                (len(found.runs), "run directory(ies)"),
            )
            if count
        ]
        return "its box holds " + " and ".join(parts)

    def release(self, machine: Machine, op: str) -> str | None:
        try:
            boxslots.unfence(model.run_root(), op, host=machine.ssh_alias)
        except Exception as exc:  # noqa: BLE001 -- the answer that names it is the report
            return f"its fence could not be removed: {exc}; it expires by itself"
        return None
