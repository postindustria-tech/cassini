"""The delete gate fences a machine before it copies and deletes it (cassini-2i57.9).

docs/architecture/fleet-state.md, "Delete gate" and "The fence has one owner".
On a machine its first reading read completely, the gate takes the fence
first: `.slots/draining` on the box, created exclusively under the box's
admission lock, holding the operation's id and its expiry by the box's
clock. While it is live the box admits no reservation and no acquire, so a
run cannot be placed on a server being copied for its deletion. At its last
step the gate reads the box under the same lock: the fence must still hold
its id, and a held slot or a live reservation keeps the server. Every keep
removes the gate's own fence, and only the fence's owner removes it.

The tests drive the slot script through the transport the boxes stand in
for (tests/fleet_box.py: the real cassini/slots.py, run in-process on the
boxes' clock), and `cassini fleet reconcile` and `kill` against a fake world
whose machines have boxes (`"boxes": true`), as
tests/test_fleet_look_reads_slots.py does.

    a live fence?                               refuses a reservation and an acquire
    an expired one?                             admission ignores it, and the next fence replaces it
    another operation's live fence?             refuses a second fence; the gate keeps the server and
                                                copies, deletes, and writes nothing
    only the owner removes it?                  another operation's unfence leaves it
    a reservation tried while it is copied?     refused by the fence: the server goes
    a supervisor that ignores the fence?        one older than the fence: the last reading, under
                                                the lock, finds its held slot and keeps the server
    and kill --force?                           overrides that keep, after the copy
    the fence replaced during the copy?         the last step finds it is not its own: kept, and the
                                                other operation's fence stays
    a copy that fails?                          the fence was there during it, and the gate removes it
    a take whose answer was lost?               the fence the box made is removed by its operation's id
    a fence the gate could not remove?          reconcile and kill say so
    its own fence expired by the last step?     kept, and removed: admission reopened during the copy,
                                                so the reading cannot vouch for the gap; a run that
                                                reserved in the gap and left keeps it too
    a holder adopting between two reads?        reservations are read before held slots: one sees it
"""

from __future__ import annotations

import fcntl
import json
import os
from dataclasses import replace

import pytest

from cassini import boxslots, model, slots
from cassini.fleet import context, fake
from tests import test_fleet_burst
from tests.fleet_world import code
from tests.test_fleet_look_reads_slots import _decision, _fleet, _one_idle_server, _reserve
from tests.test_fleet_slot_reservations import SPOT_1

burst = test_fleet_burst.burst
HOUR_S = 3600.0


def _fence(host: str, op: str, ttl_s: float = HOUR_S) -> slots.Fence:
    """Fence `host`'s box for the operation `op`, through the slot script
    piped to it, as the gate does."""
    return boxslots.fence(model.run_root(), op, ttl_s, host=host)


def _during_the_copy(burst, action) -> None:
    """Every context a command builds copies through an archive that runs
    `action()` once the copy is done: the minutes in which a run could be
    placed on the server being deleted."""
    built = context.build

    def build(*args, **kwargs):
        ctx = built(*args, **kwargs)

        def archiver(root: str):
            inner = ctx.archiver(root)

            class _ThenAction:
                def archive(self, machine, now):
                    where = inner.archive(machine, now)
                    action()
                    return where

                def __getattr__(self, name: str):
                    return getattr(inner, name)

            return _ThenAction()

        return replace(ctx, archiver=archiver)

    burst.monkeypatch.setattr(context, "build", build)


def _deleted(burst) -> list[str]:
    return burst.world().get("deleted", [])


# --- the fence on the box, through the slot script --------------------------------


def test_a_live_fence_refuses_a_reservation_and_an_acquire(burst):
    _fence(SPOT_1, "op-a")

    with pytest.raises(slots.SlotsBusy, match="fenced"):
        _reserve(SPOT_1, "run-1")
    burst.boxes.start_supervisor(SPOT_1, "run-2", machine_max_runs=1)

    assert burst.boxes.waited == []
    [(host, run_id, why)] = burst.boxes.refused
    assert (host, run_id) == (SPOT_1, "run-2") and "fenced" in why and "op-a" in why, why
    assert burst.boxes.reservations(SPOT_1) == {}


def test_an_expired_fence_is_ignored_by_admission_and_replaced_by_the_next_fence(burst):
    _fence(SPOT_1, "op-a", ttl_s=60)
    burst.boxes.now += 61

    _reserve(SPOT_1, "run-1")
    replaced = _fence(SPOT_1, "op-b")

    assert burst.boxes.reservations(SPOT_1) == {0: "run-1"}
    assert burst.boxes.fence(SPOT_1) == replaced and replaced.op == "op-b"
    assert replaced.until == burst.boxes.now + HOUR_S


def test_another_operations_live_fence_refuses_a_second_fence(burst):
    first = _fence(SPOT_1, "op-a")

    with pytest.raises(slots.SlotsBusy, match="op-a"):
        _fence(SPOT_1, "op-b")

    assert burst.boxes.fence(SPOT_1) == first


def test_only_the_fences_owner_removes_it(burst):
    first = _fence(SPOT_1, "op-a")

    assert boxslots.unfence(model.run_root(), "op-b", host=SPOT_1) is False
    assert burst.boxes.fence(SPOT_1) == first
    assert boxslots.unfence(model.run_root(), "op-a", host=SPOT_1) is True
    assert burst.boxes.fence(SPOT_1) is None
    _reserve(SPOT_1, "run-1")
    assert burst.boxes.reservations(SPOT_1) == {0: "run-1"}


# --- the gate takes the fence before the copy -------------------------------------


def test_a_reservation_tried_while_the_server_is_copied_is_refused_by_the_fence_and_the_server_goes(burst):
    """The run that `cassini run` would have placed on spot-1 during its
    copy is refused at its reservation, so it goes elsewhere, and nothing
    stops the deletion."""
    _one_idle_server(burst)
    refused: list[str] = []

    def place() -> None:
        try:
            _reserve(SPOT_1, "placed-during-the-copy")
        except slots.SlotsBusy as exc:
            refused.append(str(exc))

    _during_the_copy(burst, place)

    decision = _decision(_fleet("reconcile", "--apply", "--json"), "spot-1")

    assert code(decision) == "done", decision
    assert _deleted(burst) == ["101"]
    [why] = refused
    assert "fenced" in why, why
    assert burst.boxes.reservations(SPOT_1) == {}


def test_another_operations_live_fence_keeps_the_server_and_nothing_is_copied_deleted_or_written(burst):
    _one_idle_server(burst)
    theirs = _fence(SPOT_1, "someone-else")
    labels = {s["name"]: s["labels"] for s in burst.world()["servers"]}["spot-1"]

    decision = _decision(_fleet("reconcile", "--apply", "--json"), "spot-1")

    assert code(decision) == "kept", decision
    assert "someone-else" in decision["recheck"], decision
    world = burst.world()
    assert world.get("deleted", []) == [] and world.get("events", []) == [] and world.get("archived", []) == []
    assert {s["name"]: s["labels"] for s in world["servers"]}["spot-1"] == labels
    assert burst.boxes.fence(SPOT_1) == theirs


def test_a_copy_that_fails_was_fenced_and_the_gate_removes_its_own_fence(burst):
    _one_idle_server(burst)
    burst.update(lambda w: w.update(archive={"fail": {"spot-1": "rsync exited 255"}}))
    seen: list[slots.Fence | None] = []
    fail = fake.FakeArchiver.archive

    def archive(self, machine, now):
        seen.append(burst.boxes.fence(SPOT_1))
        return fail(self, machine, now)

    burst.monkeypatch.setattr(fake.FakeArchiver, "archive", archive)

    result = _fleet("reconcile", "--apply", "--json")

    assert result.exit_code == 1, result.output
    assert _deleted(burst) == []
    [during] = seen
    assert during is not None, "no fence was taken before the copy"
    assert burst.boxes.fence(SPOT_1) is None
    _reserve(SPOT_1, "run-after-the-keep")
    assert burst.boxes.reservations(SPOT_1) == {0: "run-after-the-keep"}


# --- the last step, under the admission lock --------------------------------------


def test_a_slot_a_supervisor_that_ignores_the_fence_takes_keeps_the_server_at_the_last_step(burst):
    """A supervisor older than the fence (built from a source cache that
    could not refresh, cassini-2i57.68) takes no admission lock and reads no
    fence. It takes a slot after the gate read the server again and before
    its call: the last reading, under the lock, finds it."""
    _one_idle_server(burst)
    burst.boxes.before["last"] = burst.boxes.hold_like_old_supervisor

    decision = _decision(_fleet("reconcile", "--apply", "--json"), "spot-1")

    assert _deleted(burst) == [], decision
    assert code(decision) == "kept" and "held by a supervisor" in decision["recheck"], decision
    assert burst.boxes.fence(SPOT_1) is None


def test_kill_refuses_on_that_last_reading_and_force_overrides_it_after_the_copy(burst):
    _one_idle_server(burst)
    burst.boxes.before["last"] = burst.boxes.hold_like_old_supervisor

    refused = _fleet("kill", "spot-1")

    assert refused.exit_code == 2, refused.output
    assert "held by a supervisor" in " ".join(refused.output.split()), refused.output
    assert _deleted(burst) == []

    forced = _fleet("kill", "spot-1", "--force")

    assert forced.exit_code == 0, forced.output
    assert _deleted(burst) == ["101"]
    assert [e for e in burst.world()["events"] if e.endswith("101")][-2:] == ["archive 101", "delete 101"]


def test_a_fence_replaced_during_the_copy_keeps_the_server_and_the_other_fence_stays(burst):
    """The copy outlasted the gate's fence, and another operation fenced
    the machine since. The last step finds the fence is not its own: it
    keeps the server and never removes the other's fence."""
    _one_idle_server(burst)
    taken: list[slots.Fence] = []

    def replaced() -> None:
        mine = burst.boxes.fence(SPOT_1)
        assert mine is not None
        box = burst.boxes.dir(SPOT_1)
        taken.append(slots.fence(box, "someone-else", ttl_s=HOUR_S, now=mine.until + 1))

    _during_the_copy(burst, replaced)

    decision = _decision(_fleet("reconcile", "--apply", "--json"), "spot-1")

    assert _deleted(burst) == [], decision
    assert code(decision) == "kept" and "someone-else" in decision["recheck"], decision
    assert burst.boxes.fence(SPOT_1) == taken[0]


# --- the fence's leftovers and its expiry (the review of cassini-2i57.9's merge) ------


def test_a_fence_whose_take_lost_its_answer_is_released_by_its_operation(burst):
    """The box made the fence, and ssh lost the answer on the way back: the
    gate keeps the server, and removes the fence by its operation's id
    anyway, or the box admits nothing until the fence expires."""
    _one_idle_server(burst)
    # The script ran on the box; ssh lost the connection on the way back.
    burst.boxes.answer_lost["fence"] = "Connection to fleet-spot-1 closed by remote host."

    decision = _decision(_fleet("reconcile", "--apply", "--json"), "spot-1")

    assert code(decision) == "kept" and "not fenced" in decision["recheck"], decision
    assert _deleted(burst) == [] and burst.world().get("events", []) == []
    assert burst.boxes.fence(SPOT_1) is None, "the fence the box made was left behind"
    _reserve(SPOT_1, "run-after-the-keep")
    assert burst.boxes.reservations(SPOT_1) == {0: "run-after-the-keep"}


def _blocked_and_unfence_lost(burst) -> str:
    """spot-1's copy fails, so the gate keeps it and removes its fence, and
    the answer of that removal is lost on the way back."""
    _one_idle_server(burst)
    burst.update(lambda w: w.update(archive={"fail": {"spot-1": "rsync exited 255"}}))
    why = "ssh: connect to host fleet-spot-1 port 22: Connection reset by peer"
    burst.boxes.answer_lost["unfence"] = why
    return why


def test_a_fence_reconcile_could_not_remove_is_reported(burst):
    why = _blocked_and_unfence_lost(burst)

    result = _fleet("reconcile", "--apply", "--json")

    [decision] = [d for d in json.loads(result.stdout)["decisions"] if d["name"] == "spot-1"]
    assert why in (decision["fence_left"] or ""), decision
    burst.boxes.answer_lost["unfence"] = why
    printed = _fleet("reconcile", "--apply")
    assert "fence" in printed.stdout and why in " ".join(printed.stdout.split()), printed.stdout


def test_a_fence_kill_could_not_remove_is_reported(burst):
    why = _blocked_and_unfence_lost(burst)

    result = _fleet("kill", "spot-1")

    assert result.exit_code == 1, result.output
    said = " ".join(result.output.split())
    assert "fence" in said and why in said, said


def _past_the_fence_during_the_copy(burst, then=None) -> None:
    """The copy outlasts the gate's own fence: the boxes' clock moves past
    its expiry, and admission on the box opens again. `then()` runs in that
    gap."""

    def outlasted() -> None:
        mine = burst.boxes.fence(SPOT_1)
        assert mine is not None, "no fence was taken before the copy"
        burst.boxes.now = mine.until + 1
        if then is not None:
            then()

    _during_the_copy(burst, outlasted)


def test_the_gates_own_fence_expired_at_its_last_step_keeps_the_server_and_is_removed(burst):
    """Admission reopened while the copy ran, so the last reading cannot
    vouch for the gap: a run may have come and gone, its results not in the
    copy."""
    _one_idle_server(burst)
    _past_the_fence_during_the_copy(burst)

    decision = _decision(_fleet("reconcile", "--apply", "--json"), "spot-1")

    assert _deleted(burst) == [], decision
    assert code(decision) == "kept" and "expired" in decision["recheck"], decision
    assert burst.boxes.fence(SPOT_1) is None


def test_a_run_reserved_in_the_gap_and_gone_by_the_last_step_still_keeps_the_server(burst):
    """The fence expires during the copy; a run reserves its slot in the
    gap and hands it back before the delete. Nothing is left on the box to
    read, which is why the expired fence alone keeps the server."""
    _one_idle_server(burst)
    handed_back: list[str | None] = []

    def came_and_went() -> None:
        _reserve(SPOT_1, "placed-in-the-gap")
        assert burst.boxes.reservations(SPOT_1) == {0: "placed-in-the-gap"}
        handed_back.append(boxslots.release(model.run_root(), "placed-in-the-gap", host=SPOT_1))

    _past_the_fence_during_the_copy(burst, came_and_went)

    decision = _decision(_fleet("reconcile", "--apply", "--json"), "spot-1")

    assert handed_back == [None] and burst.boxes.reservations(SPOT_1) == {}
    assert _deleted(burst) == [], decision
    assert code(decision) == "kept" and "expired" in decision["recheck"], decision


def test_a_forced_kill_past_its_own_expired_fence_deletes_and_says_a_gaps_results_may_be_missing(burst):
    """--force overrides the expired fence's keep (the coordinator's
    decision), but the last reading never looked at the box: the operator
    is told that a run admitted in the gap may have results the copy lacks."""
    _one_idle_server(burst)
    _past_the_fence_during_the_copy(burst)

    result = _fleet("kill", "spot-1", "--force")

    assert result.exit_code == 0, result.output
    assert _deleted(burst) == ["101"]
    said = " ".join(result.output.split())
    assert "warning" in said and "expired" in said and "results" in said and "missing" in said, said


def test_a_fence_whose_take_never_reached_the_box_is_reported_unconfirmed_not_left(burst):
    """ssh could not connect for the take, nor for the removal: the box
    most likely never made the fence, so the gate does not warn of a fence
    left on it; it says the fence's state could not be confirmed."""
    _one_idle_server(burst)
    refused = "ssh: connect to host fleet-spot-1 port 22: Connection refused"
    burst.boxes.cannot_connect["fence"] = refused
    burst.boxes.cannot_connect["unfence"] = refused

    result = _fleet("reconcile", "--apply", "--json")

    [decision] = [d for d in json.loads(result.stdout)["decisions"] if d["name"] == "spot-1"]
    assert code(decision) == "kept" and decision["fence_left"] is None, decision
    assert refused in (decision["fence_unconfirmed"] or ""), decision
    assert burst.boxes.fence(SPOT_1) is None


def test_a_take_lost_after_it_reached_the_box_and_a_failed_removal_report_the_fence_left(burst):
    """The other side of the line above: the box made the fence, its answer
    was lost, and the removal could not connect. The fence is on the box,
    and the gate says so."""
    _one_idle_server(burst)
    burst.boxes.answer_lost["fence"] = "Connection to fleet-spot-1 closed by remote host."
    refused = "ssh: connect to host fleet-spot-1 port 22: Connection refused"
    burst.boxes.cannot_connect["unfence"] = refused

    result = _fleet("reconcile", "--apply", "--json")

    [decision] = [d for d in json.loads(result.stdout)["decisions"] if d["name"] == "spot-1"]
    assert refused in (decision["fence_left"] or "") and decision["fence_unconfirmed"] is None, decision
    assert burst.boxes.fence(SPOT_1) is not None


def test_a_take_whose_transport_raised_after_the_box_made_the_fence_reports_the_fence_left(burst):
    """A transport that fails with no exit status after the command ran
    (output it could not decode) may have made the fence: only a process
    that never started counts as a take that never reached the box."""
    _one_idle_server(burst)
    burst.boxes.raise_after["fence"] = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
    refused = "ssh: connect to host fleet-spot-1 port 22: Connection refused"
    burst.boxes.cannot_connect["unfence"] = refused

    result = _fleet("reconcile", "--apply", "--json")

    [decision] = [d for d in json.loads(result.stdout)["decisions"] if d["name"] == "spot-1"]
    assert refused in (decision["fence_left"] or "") and decision["fence_unconfirmed"] is None, decision
    assert burst.boxes.fence(SPOT_1) is not None


# --- the box's reading under its lock ----------------------------------------------


def test_a_holder_that_takes_its_slot_and_drops_its_reservation_between_the_two_reads_is_seen(tmp_path, monkeypatch):
    """A run's supervisor adopts its reservation: it locks the slot, then
    removes the reservation file. The reading reads reservations before held
    slots, so whichever moment the adoption falls in, one of the two reads
    sees the run."""
    box = str(tmp_path)
    slots.provision(box, count=1)
    slots.reserve(box, "adopting-run", count=1, limit=1, now=1_800_000_000.0)
    read = slots._listed_reservation
    adopted: list[int] = []

    def adopt_then_read(base, index):
        if not adopted:
            fd = os.open(os.path.join(box, slots.SLOTS_DIR, f"{slots.SLOT_PREFIX}0"), os.O_RDWR)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            adopted.append(fd)
            os.unlink(slots.reservation_path(box, 0))
        return read(base, index)

    monkeypatch.setattr(slots, "_listed_reservation", adopt_then_read)
    try:
        listed = slots.listing(box, now=1_800_000_001.0)
    finally:
        for fd in adopted:
            os.close(fd)

    assert adopted, "the adoption never ran"
    assert [h.slot for h in listed.held] + [r.slot for r in listed.reserved] == [0], listed
