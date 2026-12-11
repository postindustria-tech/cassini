"""A configured fleet worker refuses stale/unknown admission instead of queuing.

The 9 December incident reserved at 15:22 but reached its supervisor at
15:43, after the fifteen-minute reservation expired. Another run held the
single slot, so the late supervisor queued and fleet status counted 2/1.
These use the real slot filesystem/admission, not an acquire stub.
"""

from __future__ import annotations

import subprocess

import pytest

from cassini import labels, manifest, slots, supervisor
from tests import capabilities, test_fleet_burst
from tests.test_fleet_pinned_runs import _Runs
from tests.test_fleet_slot_reservations import (
    SPOT_1,
    _boot,
    _one_server_one_slot,
    _pinned_hosts_have_memory,
    _Worktrees,
)

burst = test_fleet_burst.burst


def test_automatic_placement_never_launches_on_a_box_with_unknown_admission(burst, tmp_path):
    _one_server_one_slot(burst)
    burst.boxes.broken[SPOT_1] = subprocess.CompletedProcess([], 127, "", "python3: command not found")
    trees = _Worktrees(burst)
    # The next ordinary look finds the newly created machine ready.
    burst.monkeypatch.setattr(
        test_fleet_burst.placement,
        "time",
        test_fleet_burst._FakeTime(on_sleep=lambda _: _boot(burst)),
    )
    result = trees.run_in(tmp_path / "automatic")
    assert result.exit_code == 0, result.output
    assert trees.launched[str(tmp_path / "automatic")] != SPOT_1
    assert not any(host == SPOT_1 for host, _, _ in burst.boxes.started)
    assert burst.boxes.reservations(SPOT_1) == {}


def test_pinned_fleet_host_refuses_unknown_admission_before_sync(burst, tmp_path):
    _one_server_one_slot(burst)
    burst.boxes.broken[SPOT_1] = subprocess.CompletedProcess([], 127, "", "python3: command not found")
    _pinned_hosts_have_memory(burst)
    runs = _Runs(burst)
    result = runs.pinned(tmp_path / "pinned", SPOT_1)
    assert result.exit_code == 2, result.output
    assert runs.synced == [] and runs.launched == {}
    assert "python3: command not found" in result.output


@pytest.mark.parametrize("expired_reservation", [False, True])
def test_late_fleet_supervisor_refuses_busy_machine_without_waiting(tmp_path, monkeypatch, capsys, expired_reservation):
    box = str(tmp_path / "box")
    workdir = str(tmp_path / "late")
    (tmp_path / "late").mkdir()
    slots.provision(box, count=5)
    if expired_reservation:
        slots.reserve(box, "late", count=5, limit=1, now=0)
    waits = []

    def no_queue(seconds):
        waits.append(seconds)
        raise AssertionError("a configured fleet supervisor must never queue")

    monkeypatch.setattr(slots.time, "sleep", no_queue)
    with slots.acquire(box, count=5, wait=False, reservation="owner", kind=labels.Kind.RUN.value, limit=1):
        before = slots.listing(box)
        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="late",
            wid="late-wid",
            base=box,
            workdir=workdir,
            suites=("unit",),
            command=["bash", "-c", "touch SHOULD_NOT_RUN"],
            max_parallel=5,
            machine_max_runs=1,
        )
        after = slots.listing(box)
        assert before == after, "the refused run must not disturb the owner's slot"
    record = manifest.read_unchecked(workdir)
    assert code != 0
    assert waits == [], "the supervisor entered a queue before recording refusal"
    assert record is not None and record.exit_code != 0
    assert "SlotsBusy" in record.provisioning_error
    assert "not queued" in capsys.readouterr().out
    assert not (tmp_path / "late" / "SHOULD_NOT_RUN").exists()


def test_fleet_supervisor_still_adopts_its_live_reservation(tmp_path, capsys):
    box = str(tmp_path / "box")
    workdir = tmp_path / "run"
    workdir.mkdir()
    slots.provision(box, count=5)
    reservation = slots.reserve(box, "mine", count=5, limit=1)
    code = supervisor.run(
        observer=capabilities.observer(),
        mutator=capabilities.mutator(),
        run_id="mine",
        wid="mine-wid",
        base=box,
        workdir=str(workdir),
        suites=("unit",),
        command=["bash", "-c", "mkdir -p test-results/my-report"],
        max_parallel=5,
        machine_max_runs=1,
    )
    assert code == 0
    assert f"slot {reservation.slot} adopted" in capsys.readouterr().out
    assert slots.read_reservation(box, reservation.slot) is None
    assert manifest.read_unchecked(str(workdir)).exit_code == 0


def test_renewal_extends_only_its_live_reservation(tmp_path):
    box = str(tmp_path)
    slots.provision(box, count=2)
    first = slots.reserve(box, "mine", count=2, limit=2, now=100)
    other = slots.reserve(box, "other", count=2, limit=2, now=100)
    extended = slots.renew(box, "mine", now=900)
    assert extended == slots.Reservation(first.slot, "mine", 900)
    assert slots.read_reservation(box, other.slot) == other
    with pytest.raises(slots.SlotsBusy):
        slots.reserve(box, "new", count=2, limit=2, now=999)
    # The other original lease expired, while this one's renewal still holds.
    assert slots.reserve(box, "new", count=2, limit=2, now=1101).slot == other.slot


@pytest.mark.parametrize("state", ["expired", "reassigned", "adopted", "fenced"])
def test_renewal_never_resurrects_or_steals_a_lease(tmp_path, state):
    from contextlib import ExitStack

    box = str(tmp_path)
    slots.provision(box, count=1)
    own = slots.reserve(box, "mine", count=1, limit=1, now=100)
    with ExitStack() as held:
        when = 200
        if state == "expired":
            when = 100 + slots.RESERVATION_TTL_S + 1
        elif state == "reassigned":
            slots.release(box, "mine")
            slots.reserve(box, "replacement", count=1, limit=1, now=200)
        elif state == "adopted":
            held.enter_context(slots.acquire(box, count=1, wait=False, reservation="mine", now=lambda: 200))
        else:
            slots.fence(box, "delete", ttl_s=100, now=200)
        before = slots.read_reservation(box, own.slot)
        with pytest.raises(slots.SlotsBusy):
            slots.renew(box, "mine", now=when)
        assert slots.read_reservation(box, own.slot) == before


def test_slot_script_renews_on_the_box_clock_without_minting_a_new_lease(tmp_path):
    import json
    import sys
    from pathlib import Path

    box = str(tmp_path)
    slots.reserve(box, "mine", count=1, limit=1, now=100)
    command = [sys.executable, str(Path(slots.__file__)), "renew", box, "mine", "--now", "800"]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)["reserved"] == {"slot": 0, "run_id": "mine", "taken_at": 800}
    result = subprocess.run([*command[:-1], "1801"], capture_output=True, text=True)
    assert result.returncode == slots.BUSY_EXIT
    assert "no live preparation reservation" in json.loads(result.stdout)["refused"]
    assert slots.read_reservation(box, 0).taken_at == 800


def test_preparation_renews_beyond_original_ttl_and_stops_at_handoff(tmp_path, monkeypatch):
    import threading

    from cassini.fleet import placement

    box = str(tmp_path)
    observed = threading.Event()
    renewals = []

    class NativeSlots:
        def reserve(self, base, run_id, **kw):
            return slots.reserve(base, run_id, count=kw["count"], limit=kw["limit"], now=100)

        def renew(self, base, run_id, **kw):
            when = 100 + (len(renewals) + 1) * 600
            value = slots.renew(base, run_id, until=kw["until"], now=when)
            renewals.append(value)
            if len(renewals) == 2:
                observed.set()
            return value

        def release(self, base, run_id, **kw):
            slots.release(base, run_id)

    monkeypatch.setattr(placement, "RESERVATION_RENEW_INTERVAL_S", 0.01)
    session = placement.Session(NativeSlots())
    with session.hold("mine") as held:
        assert session._take(box, "mine", "host", "machine", 1, 1) == 0
        assert observed.wait(5), "the live preparation did not renew"
        held.adopted()  # Stop/join before the preparation scope returns.
        last = renewals[-1]
        assert last.taken_at > 100 + slots.RESERVATION_TTL_S
        with pytest.raises(slots.SlotsBusy):
            slots.reserve(box, "other", count=1, limit=1, now=last.taken_at + 1)
    assert session._renew_worker is None
    assert slots.read_reservation(box, 0) == last
    assert slots.reserve(box, "other", count=1, limit=1, now=last.taken_at + slots.RESERVATION_TTL_S + 1)


def test_stuck_preparation_cannot_renew_forever(tmp_path, monkeypatch):
    import threading
    from types import SimpleNamespace

    from cassini.fleet import placement

    clock = [0.0]
    ended = threading.Event()
    notes = []
    renewals = []

    class NativeSlots:
        def reserve(self, base, run_id, **kw):
            return slots.reserve(base, run_id, count=kw["count"], limit=kw["limit"], now=0)

        def renew(self, base, run_id, **kw):
            value = slots.renew(base, run_id, until=kw["until"], now=clock[0])
            renewals.append(value)
            clock[0] += 300
            return value

        def release(self, base, run_id, **kw):
            slots.release(base, run_id)

    def notified(note):
        notes.append(note)
        ended.set()

    monkeypatch.setattr(placement, "RESERVATION_RENEW_INTERVAL_S", 0.001)
    monkeypatch.setattr(placement, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    session = placement.Session(NativeSlots(), notify=notified)
    with session.hold("mine") as held:
        assert session._take(str(tmp_path), "mine", "host", "machine", 1, 1) == 0
        assert ended.wait(5)
        held.adopted()
        assert len(notes) == 1 and isinstance(notes[0], placement.RenewalStopped)
        assert renewals[-1].taken_at < placement.PREPARATION_RENEWAL_MAX_S
        # At thirty minutes plus one TTL, even a stuck living client loses its lease.
        after_bound = placement.PREPARATION_RENEWAL_MAX_S + slots.RESERVATION_TTL_S + 1
        assert slots.reserve(str(tmp_path), "next", count=1, limit=1, now=after_bound)
    assert session._renew_worker is None


def test_renewal_refuses_a_slot_flocked_by_another_process(tmp_path):
    import sys

    box = str(tmp_path)
    slots.reserve(box, "mine", count=1, limit=1, now=100)
    child_code = (
        "import fcntl,sys; "
        "f=open(sys.argv[1],'r+'); fcntl.flock(f,fcntl.LOCK_EX); "
        "print('held',flush=True); sys.stdin.readline()"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", child_code, slots.slot_paths(box, 1)[0]],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "held"
        before = slots.read_reservation(box, 0)
        with pytest.raises(slots.SlotsBusy, match="held"):
            slots.renew(box, "mine", now=200)
        assert slots.read_reservation(box, 0) == before
    finally:
        child.communicate("stop\n", timeout=5)
    assert child.returncode == 0


def test_standalone_supervisor_keeps_its_local_queue_policy(tmp_path, monkeypatch, capsys):
    box = str(tmp_path / "box")
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    slots.provision(box, count=1)
    owner = slots.acquire(box, count=1)
    owner.__enter__()
    waits = []

    def finish_owner(seconds):
        waits.append(seconds)
        owner.__exit__(None, None, None)

    monkeypatch.setattr(slots.time, "sleep", finish_owner)
    code = supervisor.run(
        observer=capabilities.observer(),
        mutator=capabilities.mutator(),
        run_id="standalone",
        wid="local-wid",
        base=box,
        workdir=str(workdir),
        suites=("unit",),
        command=["bash", "-c", "mkdir -p test-results/my-report"],
        max_parallel=1,
    )
    assert code == 0
    assert waits == [5]
    assert "queued" in capsys.readouterr().out


def test_delayed_heartbeat_cannot_extend_past_the_box_deadline(tmp_path):
    box = str(tmp_path)
    slots.reserve(box, "mine", count=1, limit=1, now=0)
    slots.renew(box, "mine", until=1800, now=800)
    slots.renew(box, "mine", until=1800, now=1600)
    before = slots.read_reservation(box, 0)
    with pytest.raises(slots.SlotsBusy, match="deadline"):
        slots.renew(box, "mine", until=1800, now=1800)
    assert slots.read_reservation(box, 0) == before


def test_failed_heartbeat_is_reported_once_and_does_not_reacquire(tmp_path, monkeypatch):
    import threading

    from cassini.fleet import placement

    ended = threading.Event()
    notes = []
    calls = []

    class NativeSlots:
        def reserve(self, base, run_id, **kw):
            calls.append("reserve")
            return slots.reserve(base, run_id, count=kw["count"], limit=kw["limit"], now=100)

        def renew(self, base, run_id, **kw):
            calls.append("renew")
            raise RuntimeError("SSH connection lost")

        def release(self, base, run_id, **kw):
            slots.release(base, run_id)

    def notified(note):
        notes.append(note)
        ended.set()

    monkeypatch.setattr(placement, "RESERVATION_RENEW_INTERVAL_S", 0.001)
    session = placement.Session(NativeSlots(), notify=notified)
    with session.hold("mine") as held:
        assert session._take(str(tmp_path), "mine", "host", "machine", 1, 1) == 0
        assert ended.wait(5)
        held.adopted()
        assert len(notes) == 1 and "SSH connection lost" in notes[0].why
        assert calls == ["reserve", "renew"]
        assert slots.read_reservation(str(tmp_path), 0).taken_at == 100
    assert session._renew_worker is None
