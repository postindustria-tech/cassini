"""Every look reads each machine's run slots, reserved and held, from its box (cassini-2i57.25).

From docs/architecture/fleet-state.md's gap "No look reads .slots": the probe
read a machine's runs through `cassini top --once` and never the box's
`/srv/sa-runs/.slots`, so a slot `cassini run` reserved before its sync
counted as free in `cassini fleet status` and `cassini fleet up`, and a
deletion's last reading missed a reservation for a run still syncing. A held
slot named no run. And the box admitted a placed full run against its
machine's limit counting every taken slot, slices included, while placement
counts full runs only (cassini-2i57.22's review): with max_runs 1, a slice on
worker-a-vm bounced a placed full run to a new server.

The look now pipes this branch's cassini/slots.py to `python3 -` on each
machine with its read-only `list` verb (the lead's D1: it works on any box,
whatever cassini it has installed), and the answer is part of the machine's
reading, so the second reading a deletion takes before it acts sees it too
(D4). A listing that fails makes the reading incomplete, never "nothing
reserved" (D2). A supervisor records the run and kind of the slot it holds,
so a held slot names its run and a full run's admission against its
machine's limit counts full runs only; the box's `.cap` still bounds every
supervisor. A slot whose holder recorded nothing (a supervisor whose
slots.py predates feature/fleet's merge to main, built from a source cache
that could not refresh: cassini-2i57.68) reads unknown, and unknown counts
against the limit like a full run (D3).

The CLI tests drive `cassini fleet status`, `reconcile`, `kill` and `cassini
run` against a `CASSINI_FLEET_FAKE` world whose machines have boxes
(`"boxes": true`: the look reads each one's slots through the box script),
and each box is a directory of tests/fleet_box.py's FakeBoxes, where the
real script runs on the boxes' clock. The real probe and the supervisor are
run against a local box under CASSINI_LOCAL=1, where `python3 -` reads the
script exactly as a box does.

    a run still syncing?                         status counts its reserved slot taken and names its run id
    a dead client's reservation?                 taken until its TTL by the box's clock, free after
    an idle server with a live reservation?      reconcile keeps it and says why
    a reservation taken while it is copied?      the reading before the delete sees it, and keeps it
    fleet kill on it?                            refused without --force
    a held slot?                                 named by its run and kind; unknown when its holder recorded none
    a slice on a max_runs-1 machine?             a placed full run reserves and starts beside it
    a holder that recorded nothing?              counts against the limit: the run goes elsewhere
    the slice holds the box's only slot?         the cap still refuses the full run
    a slot file missing?                         reported unusable, neither free nor taken; the reading stands
    one this identity cannot open?               the reading is incomplete, naming the slot, never idle
    a run root that cannot be searched?          the reading is incomplete, never "nothing taken"
    a reservation that cannot be read?           the reading is incomplete, never idle
    a killed slice's record, a new holder?       the holder is unknown, and a full run's take counts it
    a live holder's record naming no run here?   unknown too, and counted
    a box that cannot run the listing?           the machine reads incomplete, never free
    the real probe?                              reads the reservation through python3 -
    and a box it cannot list?                    an incomplete reading
    a supervisor?                                records the run and kind of the slot it holds
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cassini import boxslots, lifecycle, main, model, runtime, slots, supervisor
from cassini.fleet import context, placement
from cassini.fleet.domain import Kind, Machine
from cassini.fleet.probe import CassiniProbe
from tests import capabilities, test_fleet_burst
from tests.fleet_world import code
from tests.fleet_world import top_once as _top_once
from tests.test_fleet_burst import EXAMPLE, FULL, _plain, _spot_pool, _spot_server
from tests.test_fleet_placement import IDLE, _FakeTime
from tests.test_fleet_read_side import _child_printing
from tests.test_fleet_slot_reservations import SPOT_1, _boot, _box, _example_free, _Worktrees

# test_fleet_burst's fixture: a fleet, a fake world, `cassini run`, and boxes.
burst = test_fleet_burst.burst


# --- helpers, small and local --------------------------------------------------


def _boxes_read(burst) -> None:
    """The world's machines have boxes: every look reads each one's run
    slots through the box script (`"boxes": true`)."""
    burst.update(lambda w: w.update(boxes=True))


def _one_idle_server(burst) -> None:
    """worker-a-vm full, and spot-1 idle with one run slot, its box read by
    every look. spot-1 was created on 2026-11-22 and never stamped busy, so
    it is past its two-hour idle timeout."""
    burst.write(EXAMPLE + _spot_pool(max_servers=3), {**FULL, SPOT_1: IDLE}, [_spot_server("101", "spot-1")])
    burst.boxes.default_cap = 1
    _boxes_read(burst)


def _reading(*runs: tuple[str, str, str, str]) -> dict:
    """A machine's `cassini top --once` reading with these runs, each
    (kind, phase, worktree id, run id): top prints the worktree id as `id`
    and the run id beside it (top.as_json)."""
    payload = _top_once(*[(kind, phase, wid) for kind, phase, wid, _ in runs])
    for row, (_, _, _, run_id) in zip(payload["runs"], runs, strict=True):
        row["run_id"] = run_id
    return {"top_once": payload}


def _reserve(host: str, run_id: str, limit: int = 1) -> None:
    """A run placed on `host` reserving its slot there, as `cassini run`
    does before it syncs: the box script, through the transport the boxes
    stand in for, on the boxes' clock, naming the machine."""
    boxslots.reserve(model.run_root(), run_id, host=host, limit=limit, count=lifecycle.DEFAULT_MAX_PARALLEL)


def _fleet(*argv: str):
    return CliRunner().invoke(main.app, ["fleet", *argv])


def _machines(result) -> dict[str, dict]:
    assert result.exit_code == 0, result.output
    return {m["name"]: m for m in json.loads(result.stdout)["machines"]}


def _taken(run_id: str | None, slot: int, phase: str, kind: str | None, why: str | None = None) -> dict:
    return {"slot": slot, "phase": phase, "run_id": run_id, "kind": kind, "why": why}


# --- fleet status counts a reserved slot ----------------------------------------


class TestStatusCountsAReservedSlot:
    def test_a_run_still_syncing_holds_its_slot_in_fleet_status_by_its_run_id(self, burst, tmp_path):
        """Status taken while the run syncs: placed and reserved, not live."""
        _one_idle_server(burst)
        trees = _Worktrees(burst)
        a = tmp_path / "a"
        seen = {}
        trees.during_sync[str(a)] = lambda: seen.update(json=_fleet("status", "--json"), text=_fleet("status"))

        result = trees.run_in(a)

        assert result.exit_code == 0, result.output
        run_id = trees.launch_kw[str(a)]["run_id"]
        spot = _machines(seen["json"])["spot-1"]
        assert (spot["state"], spot["full_runs"], spot["free_slots"]) == ("full", 1, 0), spot
        assert spot["slots"] == [_taken(run_id, 0, "reserved", "run")], spot
        assert spot["live_runs"] == [], "a reserved slot is not a live run"
        said = _plain(seen["text"].output)
        assert f"spot-1: slot 0 reserved for run {run_id}" in said, said
        assert "free run slots: 0" in said, said

    def test_a_dead_clients_reservation_counts_until_its_ttl_and_not_after(self, burst, tmp_path):
        _one_idle_server(burst)
        trees = _Worktrees(burst)

        class _Died(BaseException):
            """The client killed between its reservation and its launch."""

        def die() -> None:
            raise _Died

        trees.during_sync[str(tmp_path / "a")] = die
        # Killed hard: the hand-back never reaches the box.
        burst.monkeypatch.setattr(boxslots, "release", lambda base, run_id, *, host: None)
        with pytest.raises(_Died):
            trees.run_in(tmp_path / "a")
        [(_, take)] = [(host, args) for host, args in burst.boxes.calls if args[0] == "take"]
        run_id = take[2]

        burst.boxes.now += 60
        spot = _machines(_fleet("status", "--json"))["spot-1"]
        assert (spot["state"], spot["free_slots"]) == ("full", 0), spot
        assert spot["slots"] == [_taken(run_id, 0, "reserved", "run")], spot

        burst.boxes.now += slots.RESERVATION_TTL_S
        spot = _machines(_fleet("status", "--json"))["spot-1"]
        assert (spot["state"], spot["free_slots"], spot["slots"]) == ("idle", 1, []), spot


# --- a deletion keeps a server whose box holds a live reservation --------------


def _reserved_during_the_copy(burst, host: str, run_id: str) -> None:
    """Every context a command builds copies through an archive that, once
    the copy is done, lets `run_id` reserve its slot on `host`: a run placed
    there while the server was being copied, before the deletion's second
    reading."""
    built = context.build

    def build(*args, **kwargs):
        ctx = built(*args, **kwargs)

        def archiver(root: str):
            inner = ctx.archiver(root)

            class _ThenReserved:
                """The archive as it is, its copy followed by the reservation."""

                def archive(self, machine, now):
                    where = inner.archive(machine, now)
                    # A copy that outlasts the deletion's fence on the box
                    # (cassini-2i57.9): past its expiry, admission ignores it.
                    burst.boxes.now += 24 * 3600
                    _reserve(host, run_id)
                    return where

                def __getattr__(self, name: str):
                    return getattr(inner, name)

            return _ThenReserved()

        return replace(ctx, archiver=archiver)

    burst.monkeypatch.setattr(context, "build", build)


def _decision(result, name: str) -> dict:
    assert result.exit_code == 0, result.output
    [found] = [d for d in json.loads(result.stdout)["decisions"] if d["name"] == name]
    return found


class TestADeletionKeepsAServerWithALiveReservation:
    def test_reconcile_keeps_an_idle_server_whose_box_holds_a_live_reservation(self, burst):
        _one_idle_server(burst)
        _reserve(SPOT_1, "syncing-run")

        decision = _decision(_fleet("reconcile", "--apply", "--json"), "spot-1")

        assert burst.world().get("deleted", []) == [], decision
        assert (decision["verdict"]["action"], decision["verdict"]["rule"]) == ("mark-busy", "busy"), decision
        assert "1 run slot(s) reserved" in decision["verdict"]["reason"], decision

    def test_a_reservation_taken_while_the_server_is_copied_keeps_it(self, burst):
        """The first reading finds spot-1 idle and the deletion copies it;
        the reading before the delete (gate.read_again) finds the reservation.
        The deletion's fence refuses a reservation while it is live
        (tests/test_fleet_fence.py); this copy outlasts it, so the box
        admits the run and only the reading again can keep the server."""
        _one_idle_server(burst)
        _reserved_during_the_copy(burst, SPOT_1, "placed-during-the-copy")

        decision = _decision(_fleet("reconcile", "--apply", "--json"), "spot-1")

        assert burst.world().get("deleted", []) == [], decision
        assert decision["verdict"]["action"] == "delete" and code(decision) == "kept", decision
        assert "1 run slot(s) reserved" in decision["recheck"], decision

    def test_fleet_kill_refuses_a_server_whose_box_holds_a_live_reservation(self, burst):
        _one_idle_server(burst)
        _reserve(SPOT_1, "syncing-run")

        result = _fleet("kill", "spot-1")

        assert result.exit_code == 2, result.output
        assert burst.world().get("deleted", []) == [], result.output
        said = _plain(result.output)
        assert "not deleted: spot-1 has 1 run slot(s) reserved" in said and "--force" in said, said


# --- a held slot names its run ---------------------------------------------------


class TestAHeldSlotNamesItsRun:
    def test_status_names_the_run_and_kind_of_each_held_slot_and_unknown_for_one_unrecorded(self, burst):
        """Two full runs live on worker-a-vm: one whose supervisor recorded
        its slot, as this branch's does, and one whose supervisor recorded
        nothing, as main's, which every live box runs until feature/fleet
        merges to main. The recorded run is counted once, not twice."""
        burst.write(
            EXAMPLE,
            {
                "worker-a-vm": _reading(
                    ("run", "testing", "sa-held", "held-run"), ("run", "testing", "sa-old", "old-run")
                )
            },
        )
        _boxes_read(burst)
        burst.boxes.caps["worker-a-vm"] = 5
        burst.boxes.start_supervisor("worker-a-vm", "held-run", kind="run")
        burst.boxes.start_supervisor("worker-a-vm", "old-run")

        example = _machines(_fleet("status", "--json"))["worker-a-vm"]

        assert example["slots"] == [_taken("held-run", 0, "held", "run"), _taken(None, 1, "held", None)], example
        assert (example["state"], example["full_runs"], example["free_slots"]) == ("full", 2, 0), example
        said = _plain(_fleet("status").output)
        assert "worker-a-vm: slot 0 held by run held-run (full run)" in said, said
        assert "worker-a-vm: slot 1 held by a run its supervisor does not name" in said, said


# --- a slice does not count against a full run's limit ---------------------------


def _slice_on_example(burst, *, recorded: bool, cap: int = 5) -> None:
    """worker-a-vm takes one full run (max_runs 1; `.cap` 5 unless given)
    and runs a slice, whose supervisor holds slot 0: recorded as a slice by
    this branch's supervisor, or not at all, as by main's."""
    _example_free(burst, max_runs=1)
    burst.boxes.caps["worker-a-vm"] = cap
    slice_ = _reading(("test", "testing", "sa-slice", "slice-run"))
    burst.update(lambda w: w["machines"].update({"worker-a-vm": slice_}))
    _boxes_read(burst)
    burst.boxes.start_supervisor("worker-a-vm", "slice-run", kind="test" if recorded else None)


class TestASliceDoesNotCountAgainstAFullRunsLimit:
    def test_a_placed_full_run_reserves_and_starts_beside_a_slice_on_a_one_run_machine(self, burst, tmp_path):
        _slice_on_example(burst, recorded=True)
        # A faked clock, so a run sent elsewhere fails here at once rather
        # than wait out --fleet-wait for a server to boot.
        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=lambda polls: _boot(burst)))
        trees = _Worktrees(burst)
        a = tmp_path / "a"

        result = trees.run_in(a)

        assert result.exit_code == 0, result.output
        assert trees.launched == {str(a): "worker-a-vm"}, _plain(result.output)
        assert burst.created() == [], "a run bought a server beside a free slot"
        run_id = trees.launch_kw[str(a)]["run_id"]
        assert burst.boxes.started == [("worker-a-vm", "slice-run", 0), ("worker-a-vm", run_id, 1)]
        assert burst.boxes.waited == [], burst.boxes.waited

    def test_a_holder_that_recorded_nothing_still_counts_so_the_run_is_placed_elsewhere(self, burst, tmp_path):
        """The degrade for a supervisor older than the holder record: the
        box cannot tell its slice from a full run, and unknown is never
        free, so the run is placed again."""
        _slice_on_example(burst, recorded=False)
        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=lambda polls: _boot(burst)))
        trees = _Worktrees(burst)
        a = tmp_path / "a"

        result = trees.run_in(a)

        assert result.exit_code == 0, result.output
        [made] = burst.created()
        assert trees.launched == {str(a): f"fleet-{made}"}, trees.launched
        said = _plain(result.output)
        assert "worker-a-vm has no free run slot after all" in said and "limit of 1 run" in said, said

    def test_the_box_cap_still_bounds_every_supervisor(self, burst, tmp_path):
        """A slice in the box's only slot file (`.cap` 1): the full run is
        refused there for want of a slot, whatever its machine's limit."""
        _slice_on_example(burst, recorded=True, cap=1)
        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=lambda polls: _boot(burst)))
        trees = _Worktrees(burst)
        a = tmp_path / "a"

        result = trees.run_in(a)

        assert result.exit_code == 0, result.output
        [made] = burst.created()
        assert trees.launched == {str(a): f"fleet-{made}"}, trees.launched
        said = _plain(result.output)
        assert "worker-a-vm has no free run slot after all" in said and "all 1 run slot(s) taken" in said, said


# --- an unusable slot is reported, counted neither free nor taken ---------------


def _not_as_root() -> None:
    """Mode 000 stops no root process, so these cases cannot be built as root."""
    if os.geteuid() == 0:
        pytest.skip("mode 000 does not stop root from opening a file; this case needs a normal user")


def _example_with_box(burst, cap: int) -> Path:
    """worker-a-vm idle, takes two full runs, its box read by every look and
    its `.cap` `cap`; its box's run root, before any slot file is made."""
    burst.write(EXAMPLE, {"worker-a-vm": IDLE})
    _boxes_read(burst)
    burst.boxes.caps["worker-a-vm"] = cap
    return Path(burst.boxes.dir("worker-a-vm"))


class TestASlotTheLookCannotVouchFor:
    def test_a_missing_slot_file_is_reported_unusable_and_the_machine_still_reads(self, burst):
        """docs/architecture/fleet-state.md, "Run slot": a slot whose file is
        missing is `unusable`, counted neither free nor taken, and reported.
        Nothing can hold a file that does not exist, so the reading stands."""
        box = _example_with_box(burst, cap=3)
        slots.provision(str(box), count=2)  # slots 0 and 1; the cap names a third

        example = _machines(_fleet("status", "--json"))["worker-a-vm"]
        said = _plain(_fleet("status").output)

        assert example["slots"] == [_taken(None, 2, "unusable", None, why="no slot file")], example
        assert (example["state"], example["full_runs"], example["free_slots"]) == ("idle", 0, 2), example
        assert "worker-a-vm: slot 2 unusable: no slot file" in said, said

    def test_a_slot_file_this_identity_cannot_open_makes_the_reading_incomplete_never_idle(self, burst):
        """Another identity's supervisor may hold a slot this reader cannot
        open, and no flock test can say it is free: the machine reads
        incomplete, naming the slot, so it is never idle and never deleted
        for idleness (the coordinator's review of cassini-2i57.25)."""
        _not_as_root()
        box = _example_with_box(burst, cap=2)
        slots.provision(str(box), count=2)
        locked = box / slots.SLOTS_DIR / f"{slots.SLOT_PREFIX}1"
        locked.chmod(0)
        try:
            example = _machines(_fleet("status", "--json"))["worker-a-vm"]
        finally:
            locked.chmod(slots.SLOT_MODE)

        assert (example["state"], example["free_slots"]) == ("unreachable", 0), example
        assert "run slots" in example["error"] and "slot 1" in example["error"], example

    def test_a_slots_directory_whose_parent_cannot_be_searched_makes_the_reading_incomplete(self, burst):
        """os.path.lexists answers False for any error, so an unsearchable
        run root read as a box with nothing taken. Only a `.slots` that is
        not there is no slot taken."""
        _not_as_root()
        box = _example_with_box(burst, cap=1)
        slots.provision(str(box), count=1)
        box.chmod(0o600)  # readable, not searchable
        try:
            example = _machines(_fleet("status", "--json"))["worker-a-vm"]
        finally:
            box.chmod(0o700)

        assert (example["state"], example["free_slots"]) == ("unreachable", 0), example
        assert "run slots" in example["error"], example

    def test_a_reservation_file_this_identity_cannot_read_makes_the_reading_incomplete(self, burst):
        """The same for a reservation: one that exists but cannot be read may
        be a run still syncing, so the reading is incomplete, never idle."""
        _not_as_root()
        box = _example_with_box(burst, cap=2)
        _reserve("worker-a-vm", "syncing-run", limit=2)
        unreadable = Path(slots.reservation_path(str(box), 0))
        unreadable.chmod(0)
        try:
            example = _machines(_fleet("status", "--json"))["worker-a-vm"]
        finally:
            unreadable.chmod(slots.SLOT_MODE)

        assert (example["state"], example["free_slots"]) == ("unreachable", 0), example
        assert "run slots" in example["error"] and "reservation" in example["error"], example


# --- a listing that fails is never "nothing reserved" ---------------------------


class TestASlotListingThatFailsIsNeverNoReservations:
    def test_a_box_that_cannot_run_the_listing_reads_the_machine_incomplete(self, burst):
        burst.write(EXAMPLE, {"worker-a-vm": IDLE})
        _boxes_read(burst)
        burst.boxes.broken["worker-a-vm"] = subprocess.CompletedProcess(
            [], 127, "", "bash: line 1: python3: command not found\n"
        )

        example = _machines(_fleet("status", "--json"))["worker-a-vm"]

        assert (example["state"], example["free_slots"]) == ("unreachable", 0), example
        assert "run slots" in example["error"] and "python3: command not found" in example["error"], example


# --- the real probe reads the box ------------------------------------------------

_EXAMPLE = Machine(name="worker-a-vm", kind=Kind.PERMANENT, ssh_alias="worker-a-vm", max_runs=1)


def _local_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """worker-a-vm is this machine (CASSINI_LOCAL=1), and its run root a
    directory of the test's, provisioned with one slot file."""
    box = _box(tmp_path, cap=1)
    monkeypatch.setenv("CASSINI_LOCAL", "1")
    monkeypatch.setenv(runtime.HOST_ENV, "worker-a-vm")
    monkeypatch.setenv(model.BASE_ENV, str(box))
    return box


class TestTheRealProbeReadsTheBox:
    def test_cassini_probe_reads_a_reservation_through_the_script_piped_to_python3(self, tmp_path, monkeypatch):
        box = _local_box(tmp_path, monkeypatch)
        boxslots.reserve(str(box), "syncing-run", host="worker-a-vm", limit=1, count=lifecycle.DEFAULT_MAX_PARALLEL)
        _child_printing(tmp_path, monkeypatch, json.dumps(_top_once()).encode())

        reading = CassiniProbe(timeout_s=30).observe(_EXAMPLE)

        assert reading.complete, reading
        taken = [(s.slot, s.phase.value, s.run_id, s.kind) for s in reading.slots]
        assert taken == [(0, "reserved", "syncing-run", "run")], reading

    def test_a_listing_the_box_cannot_answer_is_an_incomplete_reading(self, tmp_path, monkeypatch):
        """`.slots` is a file, not a directory: the script cannot list it."""
        box = _local_box(tmp_path, monkeypatch)
        for path in (box / slots.SLOTS_DIR).iterdir():
            path.unlink()
        (box / slots.SLOTS_DIR).rmdir()
        (box / slots.SLOTS_DIR).write_text("not a directory\n")
        _child_printing(tmp_path, monkeypatch, json.dumps(_top_once()).encode())

        reading = CassiniProbe(timeout_s=30).observe(_EXAMPLE)

        assert not reading.complete, reading
        assert reading.error is not None and "run slots" in reading.error, reading


# --- the supervisor records its slot ---------------------------------------------


class TestTheSupervisorRecordsItsSlot:
    def test_a_supervisor_names_its_run_and_kind_for_the_slot_it_holds(self, tmp_path, monkeypatch, capsys):
        """While the run holds its slot, the box's listing, through the
        script `cassini run` sends, names the run and its kind there."""
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        box = _box(tmp_path, cap=2)
        workdir = tmp_path / "work"
        workdir.mkdir()
        seen = tmp_path / "seen"
        listing = f"python3 - list {box} < {Path(slots.__file__)} > {seen}; mkdir -p test-results/innet_231126_1200"

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="my-run",
            wid="sa-aaa",
            base=str(box),
            workdir=str(workdir),
            suites=("unit",),
            command=["bash", "-c", listing],
            max_parallel=5,
        )

        out = capsys.readouterr().out
        assert code == 0, out
        listed = slots.parse_reply(seen.read_text()).listed
        assert listed is not None, seen.read_text()
        assert listed.held == (slots.Held(0, "my-run", "run"),), listed
        # Its run over, the slot is free again and names nobody.
        after = subprocess.run(
            ["python3", str(Path(slots.__file__)), "list", str(box)], check=True, capture_output=True, text=True
        ).stdout
        assert slots.parse_reply(after).listed == slots.Listing((), ()), after


# --- a holder record no live holder vouches for is never trusted -----------------
#
# Each holder below is a real process of its own, as a supervisor is: the
# flock is a process's, and only its death frees it. The box is a directory
# of the test's, and every take and listing is the script itself, run by a
# Python of its own (`slots.py take|list`).

_SCRIPT = str(Path(slots.__file__))

# A supervisor of this branch holding a slot as a slice: slots.acquire with
# its run id and kind, so its holder record is written and locked.
_SLICE_SUPERVISOR = """
import sys, time
from cassini import slots
with slots.acquire(sys.argv[1], count=2, wait=False, reservation="slice-run", kind="test"):
    print("held", flush=True)
    time.sleep(600)
"""

# A holder that takes the flock of each path it is given and records
# nothing, as a supervisor older than the holder record takes its slot.
_FLOCKER = """
import fcntl, os, sys, time
fds = [os.open(path, os.O_RDWR) for path in sys.argv[1:]]
for fd in fds:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
print("held", flush=True)
time.sleep(600)
"""


class _Holders:
    """Holder processes, each waited for until it holds, all killed at the end."""

    def __init__(self) -> None:
        self._procs: list[subprocess.Popen] = []

    def start(self, code: str, *args: str) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-c", code, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        self._procs.append(proc)
        assert proc.stdout is not None and proc.stderr is not None
        line = proc.stdout.readline()
        assert line.strip() == "held", f"the holder did not take its slot: {line!r} {proc.stderr.read()}"
        return proc

    def stop(self) -> None:
        for proc in self._procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=30)


@pytest.fixture
def holders():
    made = _Holders()
    yield made
    made.stop()


def _take(box: Path, run_id: str, limit: int) -> subprocess.CompletedProcess:
    """A placed full run's take on the box, as `cassini run` sends it."""
    return subprocess.run(
        [sys.executable, _SCRIPT, "take", str(box), run_id, "5", str(limit)], capture_output=True, text=True, timeout=60
    )


def _listed(box: Path) -> slots.Listing:
    done = subprocess.run([sys.executable, _SCRIPT, "list", str(box)], capture_output=True, text=True, timeout=60)
    listed = slots.parse_reply(done.stdout).listed
    assert listed is not None, done
    return listed


class TestAHolderRecordNoLiveHolderVouchesForIsNotTrusted:
    def test_a_killed_slices_record_does_not_make_the_next_holder_a_slice(self, tmp_path, holders):
        """A slice's supervisor is SIGKILLed: the kernel frees its slot and
        its record stays, unlocked. A holder that records nothing (main's
        supervisor) takes the slot. On a machine that takes one full run, a
        full run's take must count that slot: its holder is unknown, not the
        dead slice the record names."""
        box = _box(tmp_path, cap=2)
        slots.provision(str(box), count=2)
        slice_ = holders.start(_SLICE_SUPERVISOR, str(box))
        assert _listed(box).held == (slots.Held(0, "slice-run", "test"),)
        slice_.send_signal(signal.SIGKILL)
        slice_.wait(timeout=30)
        record = Path(slots.holder_path(str(box), 0))
        assert json.loads(record.read_text())["kind"] == "test", "the killed slice left its record"
        holders.start(_FLOCKER, slots.slot_paths(str(box), 2)[0])

        taken = _take(box, "full-run", limit=1)

        assert _listed(box).held == (slots.Held(0, None, None),)
        assert taken.returncode == slots.BUSY_EXIT, taken
        refused = slots.parse_reply(taken.stdout).refused
        assert refused is not None and "limit of 1 run(s) is reached" in refused, taken.stdout
        assert "slot 0: in use by a run" in refused, refused

    @pytest.mark.parametrize(
        "record",
        [
            b"\x00not a record\n",
            json.dumps({"slot": 0, "run_id": "", "kind": "test"}).encode(),
            json.dumps({"slot": 1, "run_id": "slice-run", "kind": "test"}).encode(),
        ],
        ids=["not-json", "no-run-id", "another-slot"],
    )
    def test_a_live_holders_record_that_does_not_name_this_slots_run_counts_as_unknown(self, tmp_path, holders, record):
        """A live holder keeps a record locked that is no record of this
        slot's run: not JSON, naming no run, or naming another slot. It reads
        unknown, and a full run's take on a one-run machine counts it."""
        box = _box(tmp_path, cap=2)
        slots.provision(str(box), count=2)
        path = Path(slots.holder_path(str(box), 0))
        path.write_bytes(record)
        holders.start(_FLOCKER, slots.slot_paths(str(box), 2)[0], str(path))

        taken = _take(box, "full-run", limit=1)

        assert _listed(box).held == (slots.Held(0, None, None),)
        assert taken.returncode == slots.BUSY_EXIT, taken
        refused = slots.parse_reply(taken.stdout).refused
        assert refused is not None and "slot 0: in use by a run" in refused, taken.stdout
