"""The fleet never deletes a server on a reading that may be out of date (cassini-9rx5.28, cassini-9rx5.37).

Every test drives the real CLI against a configuration file and a
`CASSINI_FLEET_FAKE` world, as tests/test_fleet_reconcile.py does: `cassini
fleet` for the controller, and `cassini run`, its launch seams faked as
tests/test_fleet_placement.py fakes them, for a placement. The questions an
operator asks, and the tests that answer them:

    the controller lists a server another machine created?   its alias is written before it is read:
                                                               reconcile, status, up, and kill all read it
    a run starts on a server while reconcile copies it?       the server is read again before the delete,
                                                               and kept, stamped at the time of that reading
    cassini run places a run there while the copy runs?       the busy-at its placement stamps keeps it,
                                                               though the run is not live yet
    and the copy fails?                                       the blocked deletion's seen-at write leaves
                                                               that busy-at alone; the next tick keeps it
    a run goes live while an operator's kill copies?          refused after the copy
    cassini run places a run while the kill copies?           refused by the busy-at the placement stamped,
                                                               read at the kill's own fresh clock, eleven
                                                               minutes of copy included; --force deletes,
                                                               after the copy (cassini-2i57.9)
    a kill thirty seconds after a placement?                  refused: the run is not live yet
    kill --force --no-archive?                                still reads the server again before the delete
    an idle deletion is blocked by a failed copy?             seen-at still advances, so the server's own
                                                               idle guard never overtakes the controller
    a server cassini run created and placed a run on?         cassini run stamps it, so one bad reading
                                                               does not delete it uncopied
    and a stamp the provider refuses?                         cassini run says so, and the run goes ahead
    another machine stamped a later clock meanwhile?          no label write moves busy-at or seen-at back
    a clock more than ten minutes ahead of the reader's?      unreadable: restarted, overwritten, never kept;
                                                               up to ten minutes ahead, honoured
    one look reads several servers of a pool?                 their stamps share one listing of it
    a provider that hangs while cassini run stamps?           five seconds at most, one WARN line, the run goes
    a server that never came up?                              still deleted after provision_timeout
    one never stamped, older than its unreachable timeout?    copied, or snapshotted, before it goes
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from cassini import lifecycle, main, profile, runtime
from cassini import sync as sync_mod
from cassini.fleet import fake, inventory, reconcile, service
from cassini.fleet.ports import ProviderError
from tests.fleet_box import FakeBoxes
from tests.fleet_world import (
    BUSY,
    IDLE,
    WITNESS,
    WITNESS_READS,
    busy,
    code,
    paid_hour_ending,
    pool,
    server,
    stamp,
    top_once,
    why,
)
from tests.test_fleet_burst import reached_by_alias
from tests.test_fleet_placement import wait_clock
from tests.test_fleet_reconcile import PERMANENT, _decisions

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
SECOND = timedelta(seconds=1)


class _Run:
    """`cassini run` in the world's worktree, its launch seams faked as
    tests/test_fleet_placement.py fakes them: `seen` maps each faked step
    to the host it was called with, so `launched_on()` is where the run went."""

    def __init__(self, tmp_path) -> None:
        self.seen: dict[str, str] = {}
        self.wid = main.worktree_id(str(tmp_path))

    def __call__(self, *argv: str):
        result = CliRunner().invoke(main.app, ["run", "--detach", *argv])
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception
        return result

    def launched_on(self, result) -> str:
        assert result.exit_code == 0, result.output
        return self.seen["launch"]


@pytest.fixture
def cassini_run(world, tmp_path, monkeypatch) -> _Run:
    # Placement pins REMOTE_TEST_HOST for the process; a copy of the
    # environment keeps that from reaching the next test (test_fleet_placement.py).
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.delenv(runtime.HOST_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(
        main.profile,
        "load",
        lambda root: profile.Profile(
            compose_file="docker-compose.yml", service="tests", run_command=("true",), mem_gb=65.0
        ),
    )
    run = _Run(tmp_path)

    def is_live(*a, **k):
        run.seen["is_live"] = runtime.host()
        return False

    def sync_tree(*a, **k):
        run.seen["sync"] = runtime.host()

    def launch(observer, mutator, **kw):
        run.seen["launch"] = runtime.host()
        return SimpleNamespace(name="sa-sup", run_id="r" * 32)

    def host_stats():
        return lifecycle.top.HostStats(
            cores=40, load1=1.0, load5=1.0, mem_total_gb=196.0, mem_used_gb=49.0, psi_cpu=None
        )

    monkeypatch.setattr(main.state, "is_live", is_live)
    monkeypatch.setattr(sync_mod, "sync_tree", sync_tree)
    monkeypatch.setattr(main.launch_mod, "launch", launch)
    monkeypatch.setattr(lifecycle.top, "host_stats", host_stats)
    # The machines' own filesystems, where `cassini run` reserves its run
    # slot before it syncs (cassini-9rx5.43; tests/fleet_box.py).
    monkeypatch.setattr(runtime, "run_slot_script", FakeBoxes(tmp_path).run_slot_script)
    return run


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _close_to_now(raw: str, now: datetime) -> bool:
    return abs(int(raw) - now.timestamp()) <= 60


def _events(world) -> list[str]:
    return world.read().get("events", [])


# --- the ssh alias is written before any server is read (cassini-9rx5.36) ------


def _reached_by_alias(monkeypatch) -> None:
    """The probe reaches a temporary server only through the alias the
    fleet's ssh file holds, as ssh does: one this machine never wrote reads
    unreachable."""
    ssh_file = service.sshconfig.default_path()
    assert not ssh_file.exists(), "the test starts with no fleet ssh file on this machine"
    reached_by_alias(monkeypatch, ssh_file)


def test_reconcile_reads_a_server_another_machine_created_and_never_deletes_its_live_run(world, monkeypatch):
    """example's cron has never listed this server: a laptop's `cassini run`
    created it, and its seen-at is past the unreachable timeout. Read before
    its alias is written, it reads unreachable and is deleted with its run."""
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": BUSY},
        [server("101", "burst-1", created=now - 5 * HOUR, busy_at=now - 2 * HOUR, seen_at=now - 2 * HOUR)],
    )
    _reached_by_alias(monkeypatch)

    result = world.cli("reconcile", "--apply", "--json")

    assert result.exit_code == 0, result.output
    decision = _decisions(json.loads(result.stdout))["burst-1"]
    assert (decision["state"], decision["verdict"]["action"], decision["verdict"]["rule"]) == (
        "ready",
        "mark-busy",
        "busy",
    ), decision
    assert world.deleted() == []
    assert _close_to_now(world.servers()["burst-1"]["labels"]["cassini.busy-at"], now)


def test_status_reads_a_server_another_machine_created(world, monkeypatch):
    now = _now()
    world.make(pool(), {"fleet-burst-1": IDLE}, [server("101", "burst-1", created=now - HOUR, seen_at=now)])
    _reached_by_alias(monkeypatch)

    machines = {m["name"]: m for m in world.json("status")["machines"]}

    assert machines["burst-1"]["state"] == "idle", machines["burst-1"]


def test_up_counts_the_free_slots_of_a_server_another_machine_created(world, monkeypatch):
    """An idle server has free run slots; read as unreachable it has none,
    and `fleet up` would create a server nobody needs."""
    now = _now()
    world.make(pool(), {"fleet-burst-1": IDLE}, [server("101", "burst-1", created=now - HOUR, seen_at=now)])
    _reached_by_alias(monkeypatch)

    payload = world.json("up", "--apply")

    assert payload["servers"] == [], payload
    assert world.read().get("created") is None


def test_kill_reads_a_server_another_machine_created(world, monkeypatch):
    """Idle, so `fleet kill` deletes it without --force; read as
    unreachable it would refuse for want of a complete reading."""
    now = _now()
    world.make(pool(), {"fleet-burst-1": IDLE}, [server("101", "burst-1", created=now - HOUR, seen_at=now)])
    _reached_by_alias(monkeypatch)

    result = world.cli("kill", "burst-1")

    assert result.exit_code == 0, result.output
    assert world.deleted() == ["101"]


# --- the server is read again just before its delete ---------------------------


def _during_the_copy(monkeypatch, change) -> None:
    """`change(world)` runs while the archive copy runs, the minutes in which
    `cassini run` can place a run on the server being deleted."""
    copy = fake.FakeArchiver.archive

    def archive(self, machine, now):
        where = copy(self, machine, now)
        state = json.loads(self._path.read_text())
        change(state)
        self._path.write_text(json.dumps(state))
        return where

    monkeypatch.setattr(fake.FakeArchiver, "archive", archive)


def _idle_past_its_timeout(world, now: datetime, created: datetime | None = None) -> None:
    created = created or paid_hour_ending(now)
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": IDLE, "fleet-burst-1": IDLE},
        [server("101", "burst-1", created=created, busy_at=now - 3 * HOUR, seen_at=now - 2 * MINUTE)],
    )


def test_a_run_that_starts_during_the_copy_keeps_the_server(world, monkeypatch):
    now = _now()
    _idle_past_its_timeout(world, now)
    _during_the_copy(monkeypatch, lambda w: w["machines"].update({"fleet-burst-1": BUSY}))

    result = world.cli("reconcile", "--apply", "--json")

    assert result.exit_code == 0, result.output
    decision = _decisions(json.loads(result.stdout))["burst-1"]
    assert code(decision) == "kept", decision
    assert "live run" in decision["recheck"], decision
    assert world.deleted() == []
    assert _events(world) == ["archive 101"]
    # The reading that kept it restarts its idle clock, as any busy reading does.
    assert _close_to_now(world.servers()["burst-1"]["labels"]["cassini.busy-at"], now)


def test_a_reading_again_that_keeps_a_server_stamps_the_time_of_that_reading(world, monkeypatch):
    """The first reading was taken seven minutes before the second: other
    servers' copies, or this one's, came between. The clocks the second
    reading restarts say when it was taken, not when the first one was."""
    now = _now()
    # Both readings inside the last minutes of its paid hour, the first
    # seven minutes before this one.
    _idle_past_its_timeout(world, now, paid_hour_ending(now, after=MINUTE))
    first_reading = inventory.status
    monkeypatch.setattr(inventory, "status", lambda *a, **kw: first_reading(*a, **{**kw, "now": _now() - 7 * MINUTE}))
    _during_the_copy(monkeypatch, lambda w: w["machines"].update({"fleet-burst-1": BUSY}))

    result = world.cli("reconcile", "--apply", "--json")

    assert result.exit_code == 0, result.output
    assert code(_decisions(json.loads(result.stdout))["burst-1"]) == "kept"
    labels = world.servers()["burst-1"]["labels"]
    assert _close_to_now(labels["cassini.busy-at"], now) and _close_to_now(labels["cassini.seen-at"], now), labels


def _while_copying(monkeypatch, action) -> None:
    """`action()` runs once, while the first archive copy runs and before it
    ends, whether it completes or fails: the minutes in which `cassini run`
    can place a run on the server being deleted."""
    copy = fake.FakeArchiver.archive
    done: list[bool] = []

    def archive(self, machine, now):
        if not done:
            done.append(True)
            action()
        return copy(self, machine, now)

    monkeypatch.setattr(fake.FakeArchiver, "archive", archive)


# worker-a-vm with all three of its run slots taken, so `cassini run` goes to
# the temporary server.
EXAMPLE_FULL = {"top_once": top_once(("run", "testing"), ("run", "testing"), ("run", "testing"))}


def _idle_past_its_timeout_and_the_only_room(world, now: datetime, **extra) -> None:
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": EXAMPLE_FULL, "fleet-burst-1": IDLE},
        [server("101", "burst-1", created=paid_hour_ending(now), busy_at=now - 3 * HOUR, seen_at=now - 2 * MINUTE)],
        **extra,
    )


def test_a_placement_during_the_copy_keeps_the_server_before_its_run_is_live(world, cassini_run, monkeypatch):
    """`cassini run` places its run on the server while reconcile copies it.
    The run is still syncing, so nothing is live there yet: the busy-at the
    placement stamped, listed again before the delete, keeps the server."""
    now = _now()
    _idle_past_its_timeout_and_the_only_room(world, now)
    runs = []
    _while_copying(monkeypatch, lambda: runs.append(cassini_run()))

    result = world.cli("reconcile", "--apply", "--json")

    [run] = runs
    assert cassini_run.launched_on(run) == "fleet-burst-1"
    assert result.exit_code == 0, result.output
    decision = _decisions(json.loads(result.stdout))["burst-1"]
    assert code(decision) == "kept", decision
    assert world.deleted() == []
    assert _close_to_now(world.servers()["burst-1"]["labels"]["cassini.busy-at"], now)


def test_a_busy_at_stamped_during_a_failing_copy_survives_the_blocked_deletion(world, cassini_run, monkeypatch):
    """The copy fails, so the deletion is blocked and only stamps seen-at.
    `cassini run` placed a run there while it was copying: that seen-at
    write must not put back the busy-at of the first listing, or the next
    tick, its copy working again, deletes the server under the run."""
    now = _now()
    _idle_past_its_timeout_and_the_only_room(world, now, archive={"fail": {"burst-1": "rsync exited 255"}})
    runs = []
    _while_copying(monkeypatch, lambda: runs.append(cassini_run()))

    blocked = world.cli("reconcile", "--apply", "--json")

    [run] = runs
    assert cassini_run.launched_on(run) == "fleet-burst-1"
    assert blocked.exit_code == 1, blocked.output
    assert why(_decisions(json.loads(blocked.stdout))["burst-1"]).startswith("archive failed")
    labels = world.servers()["burst-1"]["labels"]
    assert _close_to_now(labels["cassini.busy-at"], now), f"the blocked deletion put the old busy-at back: {labels}"
    assert _close_to_now(labels["cassini.seen-at"], now), labels

    state = world.read()
    state["archive"] = {}
    world.path.write_text(json.dumps(state))
    next_tick = _decisions(world.json("reconcile", "--apply"))["burst-1"]

    assert (next_tick["verdict"]["action"], next_tick["verdict"]["rule"]) == ("keep", "idle"), next_tick
    assert world.deleted() == []


def test_a_server_that_reads_the_same_after_the_copy_is_deleted(world, monkeypatch):
    now = _now()
    _idle_past_its_timeout(world, now)
    _during_the_copy(monkeypatch, lambda w: None)

    result = world.cli("reconcile", "--apply", "--json")

    assert result.exit_code == 0, result.output
    assert code(_decisions(json.loads(result.stdout))["burst-1"]) == "done"
    assert _events(world) == ["archive 101", "delete 101"]


def test_every_label_is_written_before_any_deletion_copies(world, monkeypatch):
    """burst-1 is deleted, burst-2 is busy. A busy-at written after
    burst-1's copy would land minutes after the reading it came from, over
    whatever a placement wrote meanwhile."""
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": IDLE, "fleet-burst-2": BUSY},
        [
            server("101", "burst-1", created=paid_hour_ending(now), busy_at=now - 3 * HOUR, seen_at=now - 2 * MINUTE),
            server("102", "burst-2", created=paid_hour_ending(now), busy_at=now - 3 * HOUR, seen_at=now - 2 * MINUTE),
        ],
    )
    during: list[str] = []
    _during_the_copy(
        monkeypatch,
        lambda w: during.append({s["name"]: s for s in w["servers"]}["burst-2"]["labels"]["cassini.busy-at"]),
    )

    result = world.cli("reconcile", "--apply")

    assert result.exit_code == 0, result.output
    [busy_at] = during
    assert _close_to_now(busy_at, now), "burst-2's busy-at was still unwritten while burst-1 was being copied"
    assert world.deleted() == ["101"]


def test_kill_refuses_a_server_a_run_started_on_during_the_copy(world, monkeypatch):
    now = _now()
    _idle_past_its_timeout(world, now)
    _during_the_copy(monkeypatch, lambda w: w["machines"].update({"fleet-burst-1": BUSY}))

    result = world.cli("kill", "burst-1")

    assert result.exit_code == 2, result.output
    assert "live run" in result.stderr, result.stderr
    assert world.deleted() == []
    assert _events(world) == ["archive 101"]


# --- a kill during a placement (cassini-2i57.9) ------------------------------------
#
# `cassini run` places its run on the server while the kill copies it. Nothing
# is live there yet: the run is still syncing. Only the busy-at the placement
# stamped says so, and the kill's last reading, at its own fresh clock, reads
# it (the review's TQ-01 and N-01).


def _first_reading_at(monkeypatch, when: datetime) -> None:
    """The command's first look is taken at `when`; every later look, the
    placement's included, at the wall clock: a copy that ran from `when`
    until now."""
    first_reading = inventory.status
    calls: list[bool] = []

    def status(*a, **kw):
        if not calls:
            calls.append(True)
            kw = {**kw, "now": when}
        return first_reading(*a, **kw)

    monkeypatch.setattr(inventory, "status", status)


def test_a_kill_during_a_placement_mid_copy_is_refused_and_names_the_placement_stamp(world, cassini_run, monkeypatch):
    now = _now()
    _idle_past_its_timeout_and_the_only_room(world, now)
    runs = []
    _while_copying(monkeypatch, lambda: runs.append(cassini_run()))

    result = world.cli("kill", "burst-1")

    [run] = runs
    assert cassini_run.launched_on(run) == "fleet-burst-1"
    assert result.exit_code == 2, result.output
    assert world.deleted() == []
    assert _events(world) == ["archive 101"]
    said = " ".join(result.stderr.split())
    assert "cassini.busy-at" in said and "placed run" in said and "--force" in said, said


def test_a_kill_whose_copy_took_eleven_minutes_reads_the_placement_at_its_own_clock(world, cassini_run, monkeypatch):
    """The kill's first reading was taken eleven minutes before the
    placement's stamp. Read at that first reading's clock, the stamp is more
    than ten minutes ahead, so unreadable, and says nothing; read at the
    last reading's own clock, it is a placement a moment old."""
    now = _now()
    _idle_past_its_timeout_and_the_only_room(world, now)
    _first_reading_at(monkeypatch, now - 11 * MINUTE)
    runs = []
    _while_copying(monkeypatch, lambda: runs.append(cassini_run()))

    result = world.cli("kill", "burst-1")

    [run] = runs
    assert cassini_run.launched_on(run) == "fleet-burst-1"
    assert result.exit_code == 2, result.output
    assert world.deleted() == []
    said = " ".join(result.stderr.split())
    assert "placed run" in said and "unreadable" not in said, said


def test_a_forced_kill_during_a_placement_deletes_the_server_after_its_copy(world, cassini_run, monkeypatch):
    """--force is the operator's explicit call: it overrides the placement,
    and the copy still comes first."""
    now = _now()
    _idle_past_its_timeout_and_the_only_room(world, now)
    runs = []
    _while_copying(monkeypatch, lambda: runs.append(cassini_run()))

    result = world.cli("kill", "burst-1", "--force")

    assert result.exit_code == 0, result.output
    assert world.deleted() == ["101"]
    assert _events(world) == ["archive 101", "delete 101"]


def test_a_kill_thirty_seconds_after_a_placement_is_refused_before_the_run_is_live(world):
    """The placement stamped busy-at half a minute ago; the run is still
    syncing, so the machine reads idle and nothing holds a slot yet."""
    now = _now()
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": IDLE, "fleet-burst-1": IDLE},
        [server("101", "burst-1", created=now - 5 * HOUR, busy_at=now - 30 * SECOND, seen_at=now - 30 * SECOND)],
    )

    result = world.cli("kill", "burst-1")

    assert result.exit_code == 2, result.output
    assert world.deleted() == [] and _events(world) == []
    said = " ".join(result.stderr.split())
    assert "cassini.busy-at" in said and "--force" in said, said


def test_a_forced_kill_without_a_copy_still_reads_the_server_again(world, monkeypatch):
    """--force --no-archive skipped the second reading. An operator takes
    the server out of the fleet between the kill's first reading and its
    delete: read again, it is no longer the fleet's, and it is kept."""
    now = _now()
    _idle_past_its_timeout(world, now)
    observe = fake.FakeProbe.observe
    relabelled: list[bool] = []

    def observe_then_relabel(self, machine):
        reading = observe(self, machine)
        if machine.name == "burst-1" and not relabelled:
            relabelled.append(True)
            state = world.read()
            [raw] = [s for s in state["servers"] if s["name"] == "burst-1"]
            raw["labels"]["cassini.fleet"] = "kept-by-hand"
            world.path.write_text(json.dumps(state))
        return reading

    monkeypatch.setattr(fake.FakeProbe, "observe", observe_then_relabel)

    result = world.cli("kill", "burst-1", "--force", "--no-archive")

    assert result.exit_code == 2, result.output
    assert world.deleted() == []
    assert "no longer listed" in " ".join(result.stderr.split()), result.stderr


# --- a blocked idle deletion still stamps seen-at ------------------------------


def test_a_blocked_idle_deletion_still_advances_seen_at(world):
    """The server's own idle guard deletes it once busy-at and seen-at are
    both older than idle_timeout + 30m. A copy that keeps failing blocks the
    controller's deletion; seen-at must still say the controller reads it,
    or the guard deletes it with no copy and no snapshot."""
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": IDLE},
        [server("101", "burst-1", created=paid_hour_ending(now), busy_at=now - 3 * HOUR, seen_at=now - 2 * HOUR)],
        archive={"fail": {"burst-1": "rsync exited 255: ssh: timed out"}},
    )

    result = world.cli("reconcile", "--apply", "--json")

    assert result.exit_code == 1, result.output
    decision = _decisions(json.loads(result.stdout))["burst-1"]
    assert code(decision) == "blocked" and why(decision).startswith("archive failed"), decision
    assert world.deleted() == []
    labels = world.servers()["burst-1"]["labels"]
    assert _close_to_now(labels["cassini.seen-at"], now), labels
    assert labels["cassini.busy-at"] == stamp(now - 3 * HOUR), "a blocked deletion restarted the idle clock"


# --- no label write moves a clock back -------------------------------------------


def _stamped_meanwhile(world, monkeypatch, names: set[str], labels: dict[str, str]) -> None:
    """Between the listing and the first probe, another writer puts `labels`
    on each named server at the provider: another machine's placement or
    controller, whose clock may run minutes ahead of this one's. Once, and
    under a lock: the probe reads machines in parallel."""
    observe = fake.FakeProbe.observe
    lock = threading.Lock()
    pending = [True]

    def observe_after_the_write(self, machine):
        with lock:
            if pending:
                pending.clear()
                state = world.read()
                for raw in state["servers"]:
                    if raw["name"] in names:
                        raw["labels"].update(labels)
                world.path.write_text(json.dumps(state))
        return observe(self, machine)

    monkeypatch.setattr(fake.FakeProbe, "observe", observe_after_the_write)


def test_no_controller_label_write_moves_a_clock_back_or_drops_a_label(world, monkeypatch):
    """burst-1 is busy (busy-at and seen-at written), burst-2 idle inside
    its timeout (seen-at written). Each write starts from the server's
    labels as listed when it is made, and keeps the later of each clock."""
    now = _now()
    ahead = stamp(now + 5 * MINUTE)
    world.make(
        pool(),
        {"fleet-burst-1": BUSY, "fleet-burst-2": IDLE},
        [
            server("101", "burst-1", created=now - 5 * HOUR, busy_at=now - HOUR, seen_at=now - 2 * MINUTE),
            server("102", "burst-2", created=now - 5 * HOUR, busy_at=now - 30 * MINUTE, seen_at=now - 2 * MINUTE),
        ],
    )
    written = {"cassini.busy-at": ahead, "cassini.seen-at": ahead, "note": "written meanwhile"}
    _stamped_meanwhile(world, monkeypatch, {"burst-1", "burst-2"}, written)

    result = world.cli("reconcile", "--apply")

    assert result.exit_code == 0, result.output
    for name, listed in world.servers().items():
        assert {k: listed["labels"].get(k) for k in written} == written, (name, listed["labels"])


def test_a_server_taken_out_of_the_fleet_meanwhile_is_not_written_at_all(world, monkeypatch):
    """An operator relabels a server between the listing and the write. It
    is no longer the fleet's, so nothing is written to it: a write from the
    first listing would even make it the fleet's again."""
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": BUSY},
        [server("101", "burst-1", created=now - 5 * HOUR, busy_at=now - HOUR, seen_at=now - 2 * MINUTE)],
    )
    _stamped_meanwhile(world, monkeypatch, {"burst-1"}, {"cassini.fleet": "kept-by-hand"})
    relabelled = {**world.servers()["burst-1"]["labels"], "cassini.fleet": "kept-by-hand"}

    result = world.cli("reconcile", "--apply", "--json")

    assert world.servers()["burst-1"]["labels"] == relabelled
    assert world.deleted() == []
    outcome = why(_decisions(json.loads(result.stdout))["burst-1"])
    assert "no longer listed as pool burst's" in outcome, outcome


def test_cassini_run_never_moves_a_clock_back(world, cassini_run, monkeypatch):
    now = _now()
    ahead = stamp(now + 5 * MINUTE)
    _created_by_a_run(world, now)
    _stamped_meanwhile(world, monkeypatch, {"burst-1"}, {"cassini.busy-at": ahead, "cassini.seen-at": ahead})

    run = cassini_run()

    assert cassini_run.launched_on(run) == "fleet-burst-1"
    labels = world.servers()["burst-1"]["labels"]
    assert (labels["cassini.busy-at"], labels["cassini.seen-at"]) == (ahead, ahead), labels


# --- a server cassini run created --------------------------------------------------


def _created_by_a_run(world, now: datetime) -> None:
    """Twenty minutes old, made by `cassini run` (busy-at from its creation,
    no seen-at) and holding nothing yet: the controller has never read it."""
    world.make(
        pool(),
        {"fleet-burst-1": IDLE},
        [server("101", "burst-1", created=now - 20 * MINUTE, busy_at=now - 20 * MINUTE)],
    )


def test_a_server_cassini_run_placed_on_is_not_deleted_uncopied_on_one_bad_reading(world, cassini_run):
    """`cassini run` reads the server and places its run there; the stamp it
    writes is what tells the controller the server came up. One reading
    fails at the controller: kept on the unreachable clock, never deleted
    uncopied by the provisioning rule."""
    now = _now()
    _created_by_a_run(world, now)

    run = cassini_run()

    assert cassini_run.launched_on(run) == "fleet-burst-1"
    labels = world.servers()["burst-1"]["labels"]
    assert _close_to_now(labels["cassini.seen-at"], now) and _close_to_now(labels["cassini.busy-at"], now), labels
    state = world.read()
    state["machines"]["fleet-burst-1"] = {"unreachable": "ssh: connect timed out"}
    world.path.write_text(json.dumps(state))
    decision = _decisions(world.json("reconcile", "--apply"))["burst-1"]
    assert (decision["verdict"]["action"], decision["verdict"]["rule"]) == ("keep", "unreachable"), decision
    assert world.deleted() == []


def test_cassini_run_says_which_stamp_failed_and_goes_ahead(world, cassini_run, monkeypatch):
    """A refused label write costs the controller a clock, not the run: the
    run still launches, and the operator reads which server went unstamped."""
    now = _now()
    _created_by_a_run(world, now)

    def refused(self, server_id, labels):
        raise ProviderError(f"set labels on server {server_id}: HTTP 503")

    monkeypatch.setattr(fake.FakeProvider, "set_labels", refused)

    run = cassini_run()

    assert cassini_run.launched_on(run) == "fleet-burst-1"
    assert "burst-1 in pool burst (hetzner): labels not written" in run.output, run.output
    assert "HTTP 503" in run.output, run.output


def _holding_this_worktrees_run(world, now: datetime, wid: str) -> None:
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": IDLE, "fleet-burst-1": {"top_once": top_once(("run", "testing", wid))}},
        [server("101", "burst-1", created=now - 5 * HOUR, busy_at=now - 3 * HOUR, seen_at=now - 2 * HOUR)],
    )


def test_attach_if_running_stamps_the_server_its_run_is_in_flight_on(world, cassini_run):
    now = _now()
    _holding_this_worktrees_run(world, now, cassini_run.wid)

    run = cassini_run("--attach-if-running")

    assert "placed on burst-1" in run.output, run.output
    labels = world.servers()["burst-1"]["labels"]
    assert _close_to_now(labels["cassini.seen-at"], now) and _close_to_now(labels["cassini.busy-at"], now), labels


def test_attach_if_running_with_nothing_in_flight_stamps_only_what_it_read(world, cassini_run):
    """Nothing is launched, so nothing restarts an idle clock: the servers
    it read completely get seen-at, and busy-at stays as it was."""
    now = _now()
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": EXAMPLE_FULL, "fleet-burst-1": IDLE},
        [server("101", "burst-1", created=now - 5 * HOUR, busy_at=now - 30 * MINUTE, seen_at=now - 2 * HOUR)],
    )

    run = cassini_run("--attach-if-running")

    assert run.exit_code == 1, run.output
    assert cassini_run.seen.get("launch") is None
    labels = world.servers()["burst-1"]["labels"]
    assert _close_to_now(labels["cassini.seen-at"], now), labels
    assert labels["cassini.busy-at"] == stamp(now - 30 * MINUTE), "attaching to nothing restarted the idle clock"


def test_without_the_placement_stamp_one_bad_reading_deletes_it_uncopied(world):
    """The same server, never stamped: the controller cannot tell it from
    one that never came up. This is what cassini run's stamp prevents. It
    goes with no copy if its box reads empty (cassini-2i57.9): the world
    has no box to hold anything, so it does. A permanent machine reads
    beside it, so the controller is not suspect."""
    now = _now()
    world.make(
        WITNESS + pool(),
        {**WITNESS_READS, "fleet-burst-1": {"unreachable": "ssh: connect timed out"}},
        [server("101", "burst-1", created=now - 20 * MINUTE, busy_at=now - 20 * MINUTE)],
    )

    decision = _decisions(world.json("reconcile", "--apply"))["burst-1"]

    assert (decision["verdict"]["action"], decision["verdict"]["rule"], decision["verdict"]["no_copy_if_empty"]) == (
        "delete",
        "provisioning",
        True,
    )
    assert _events(world) == ["delete 101"]


def test_placement_stamps_only_the_fleets_servers_it_read_and_says_why_one_failed(world):
    """A permanent machine and an unreadable server get nothing; a server
    the provider no longer knows is a failure the caller can say."""
    now = _now()
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": IDLE, "fleet-burst-1": IDLE, "fleet-burst-3": IDLE},
        [
            server("101", "burst-1", created=now - HOUR, seen_at=now - HOUR),
            server("102", "burst-2", created=now - HOUR, seen_at=now - HOUR),
            server("103", "burst-3", created=now - HOUR, seen_at=now - HOUR),
        ],
    )
    placement = service.place(mem_gb=None)
    state = world.read()
    state["servers"] = [s for s in state["servers"] if s["id"] != "103"]
    world.path.write_text(json.dumps(state))

    failures = reconcile.stamp_placement(placement)

    assert len(failures) == 1 and failures[0].startswith("burst-3 in pool burst (hetzner): labels not written"), (
        failures
    )
    servers = world.servers()
    assert _close_to_now(servers["burst-1"]["labels"]["cassini.seen-at"], now)
    assert servers["burst-2"]["labels"]["cassini.seen-at"] == stamp(now - HOUR), "an unreadable server was stamped"


def test_a_server_that_never_came_up_is_still_deleted_after_its_provision_timeout(world):
    now = _now()
    world.make(WITNESS + pool(), WITNESS_READS, [server("101", "burst-1", created=now - 16 * MINUTE)])

    decision = _decisions(world.json("reconcile", "--apply"))["burst-1"]

    assert (decision["verdict"]["action"], decision["verdict"]["rule"], code(decision)) == (
        "delete",
        "provisioning",
        "done",
    )
    assert _events(world) == ["delete 101"]


def test_an_unstamped_server_older_than_its_unreachable_timeout_is_copied_before_it_goes(world):
    """Two hours old and never stamped: it may have run something the fleet
    never recorded (placement's stamp failed, or it predates the stamp). Past
    its pool's unreachable timeout it goes as an unreachable server does,
    copied first."""
    now = _now()
    world.make(WITNESS + pool(), WITNESS_READS, [server("101", "burst-1", created=now - 2 * HOUR)])

    decision = _decisions(world.json("reconcile", "--apply"))["burst-1"]

    assert (decision["verdict"]["action"], decision["verdict"]["rule"], code(decision)) == (
        "delete",
        "unreachable",
        "done",
    ), decision
    assert _events(world) == ["archive 101", "delete 101"]


def test_an_unstamped_old_server_whose_copy_fails_is_snapshotted_once(world):
    """Its copy fails, so its disk is snapshotted; the next tick waits for
    that snapshot rather than taking a second one."""
    now = _now()
    world.make(
        WITNESS + pool(),
        WITNESS_READS,
        [server("101", "burst-1", created=now - 2 * HOUR)],
        archive={"fail": {"burst-1": "rsync exited 255: ssh: timed out"}},
        snapshot_ready=False,
    )

    first = _decisions(world.json("reconcile", "--apply"))["burst-1"]
    second = _decisions(world.json("reconcile", "--apply"))["burst-1"]

    assert (code(first), code(second)) == ("snapshotting", "snapshotting"), (first, second)
    assert _events(world) == ["snapshot 101"]
    assert world.deleted() == []


# --- a clock stamped far ahead of the reader's (cassini-9rx5.40) ------------------


def _stamped_ahead(
    world, now: datetime, ahead: timedelta, label: str = "busy_at", reading: dict = IDLE, due: datetime | None = None
) -> str:
    """burst-1, about five hours old, read as `reading`, its `label` clock
    stamped `ahead` of `now`: a clock that runs fast, or a value written by
    hand. Its other clock is an ordinary one. Returns the stamp ahead. Its
    paid hour ends just after `due`, two hours from `now` unless given, so an
    idle timeout that passes then deletes it (fleet_world.paid_hour_ending)."""
    ahead_by = stamp(now + ahead)
    clocks: dict = {"busy_at": now - 3 * HOUR, "seen_at": now - 2 * MINUTE, label: ahead_by}
    created = paid_hour_ending(due or now + 2 * HOUR, hours=7)
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": EXAMPLE_FULL, "fleet-burst-1": reading},
        [server("101", "burst-1", created=created, **clocks)],
    )
    return ahead_by


def _burst_1(done: reconcile.Reconciled) -> reconcile.Decision:
    [decision] = [d for d in done.decisions if d.view.machine.name == "burst-1"]
    return decision


def test_a_busy_at_eleven_minutes_ahead_is_unreadable_and_the_next_reconcile_restarts_it(world):
    """More than ten minutes ahead of the controller's clock, a busy-at names
    a time that has not come: read as it is, it can never be lowered (each
    write keeps the later clock) and keeps an idle server past its timeout.
    It reads as unreadable, so the idle clock restarts now, and the server
    goes its idle timeout after that."""
    now = _now()
    _stamped_ahead(world, now, 11 * MINUTE)

    decision = _decisions(world.json("reconcile", "--apply"))["burst-1"]

    assert (decision["verdict"]["action"], decision["verdict"]["rule"], code(decision)) == (
        "mark-busy",
        "busy-at-unreadable",
        "done",
    )
    written = world.servers()["burst-1"]["labels"]["cassini.busy-at"]
    assert _close_to_now(written, now), f"the stamp ahead was kept: {written}"
    restarted = datetime.fromtimestamp(int(written), timezone.utc)
    kept = _burst_1(reconcile.reconcile(apply=True, now=restarted + 2 * HOUR - timedelta(seconds=1)))
    assert (kept.verdict.action.value, kept.verdict.rule.value) == ("keep", "idle"), kept.verdict
    due = _burst_1(reconcile.reconcile(apply=True, now=restarted + 2 * HOUR))
    assert (due.verdict.action.value, due.outcome and due.outcome.code.value) == ("delete", "done"), due
    assert world.deleted() == ["101"]


def test_a_busy_at_nine_minutes_ahead_is_honoured(world):
    """Within ten minutes, a clock ahead is a clock: the idle timeout runs
    from it, and the controller's own stamp does not lower it."""
    now = _now()
    stamp = _stamped_ahead(world, now, 9 * MINUTE, due=now + 9 * MINUTE + 2 * HOUR)

    decision = _decisions(world.json("reconcile", "--apply"))["burst-1"]

    assert (decision["verdict"]["action"], decision["verdict"]["rule"]) == ("keep", "idle"), decision
    due_at = datetime.fromisoformat(decision["verdict"]["due_at"])
    assert due_at.timestamp() == int(stamp) + 2 * HOUR.total_seconds(), decision
    assert world.servers()["burst-1"]["labels"]["cassini.busy-at"] == stamp


@pytest.mark.parametrize("ahead_s, rule", [(600, "idle"), (601, "busy-at-unreadable")], ids=["10m", "10m1s"])
def test_ten_minutes_ahead_of_the_readers_clock_is_the_last_readable_stamp(world, ahead_s, rule):
    now = datetime(2026, 11, 22, 10, 0, tzinfo=timezone.utc)
    _stamped_ahead(world, now, timedelta(seconds=ahead_s))

    burst = _burst_1(reconcile.reconcile(now=now))

    assert burst.verdict.rule.value == rule, burst.verdict


@pytest.mark.parametrize("ahead, kept", [(11 * MINUTE, False), (9 * MINUTE, True)], ids=["11m-ahead", "9m-ahead"])
def test_cassini_runs_stamp_overwrites_a_busy_at_far_ahead_and_keeps_one_near(world, cassini_run, ahead, kept):
    """The placement's busy-at keeps the later clock, but a clock more than
    ten minutes ahead is no clock: it gives way, as an absent one does."""
    now = _now()
    stamp = _stamped_ahead(world, now, ahead)

    run = cassini_run()

    assert cassini_run.launched_on(run) == "fleet-burst-1"
    busy_at = world.servers()["burst-1"]["labels"]["cassini.busy-at"]
    assert busy_at == stamp if kept else _close_to_now(busy_at, now), (busy_at, stamp)


def test_a_seen_at_eleven_minutes_ahead_does_not_hold_off_the_unreachable_rule(world):
    """An unreadable server whose seen-at is far ahead would never reach its
    unreachable timeout. That seen-at reads as unreadable: restarted now,
    and the server goes the unreachable timeout after that, copied first."""
    now = _now()
    _stamped_ahead(world, now, 11 * MINUTE, "seen_at", {"unreachable": "ssh: connect timed out"})

    decision = _decisions(world.json("reconcile", "--apply"))["burst-1"]

    assert (decision["verdict"]["action"], decision["verdict"]["rule"]) == ("keep", "seen-at-unreadable"), decision
    written = world.servers()["burst-1"]["labels"]["cassini.seen-at"]
    assert _close_to_now(written, now), f"the stamp ahead was kept: {written}"
    due = _burst_1(reconcile.reconcile(apply=True, now=datetime.fromtimestamp(int(written), timezone.utc) + HOUR))
    assert (due.verdict.action.value, due.verdict.rule.value) == ("delete", "unreachable"), due.verdict
    assert _events(world) == ["archive 101", "delete 101"]


# --- what stamping costs cassini run (cassini-9rx5.40) -----------------------------


def test_one_look_lists_each_pool_once_for_all_its_stamps(world, cassini_run, monkeypatch):
    """Three servers of one pool, all read completely: the look lists the
    pool once to read the fleet and once for the stamps of all three, not
    once per server, one after another, before the run launches."""
    now = _now()
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": EXAMPLE_FULL, **{f"fleet-burst-{n}": IDLE for n in (1, 2, 3)}},
        [server(f"10{n}", f"burst-{n}", created=now - HOUR, seen_at=now - HOUR) for n in (1, 2, 3)],
    )
    listed = fake.FakeProvider.list_servers
    selectors: list[str] = []

    def counted(self, label_selector):
        selectors.append(label_selector)
        return listed(self, label_selector)

    monkeypatch.setattr(fake.FakeProvider, "list_servers", counted)

    run = cassini_run()

    assert cassini_run.launched_on(run).startswith("fleet-burst-")
    servers = world.servers()
    assert all(_close_to_now(s["labels"]["cassini.seen-at"], now) for s in servers.values()), servers
    assert selectors == ["cassini.fleet=ephemeral,cassini.pool=burst"] * 2, selectors


def test_a_provider_that_hangs_while_stamping_delays_the_run_a_few_seconds_at_most(world, cassini_run, monkeypatch):
    """A stamp is the controller's clock, never the run's: a provider API
    that stops answering mid-write costs the run the stamping deadline,
    then one WARN line, and the run launches."""
    now = _now()
    _created_by_a_run(world, now)
    released = threading.Event()

    def hangs(self, server_id, labels):
        released.wait(30)
        raise ProviderError(f"set labels on server {server_id}: read timed out")

    monkeypatch.setattr(fake.FakeProvider, "set_labels", hangs)
    try:
        started = time.monotonic()
        run = cassini_run()
        took = time.monotonic() - started
    finally:
        released.set()

    assert cassini_run.launched_on(run) == "fleet-burst-1"
    assert took < 10, f"cassini run waited {took:.1f}s on a hanging provider"
    warned = [line for line in run.output.splitlines() if "clocks not stamped" in line]
    assert len(warned) == 1 and "the run goes ahead" in warned[0], run.output


def test_a_look_lists_its_pool_again_before_a_write_once_its_listing_has_aged(world, cassini_run, monkeypatch):
    """From the review of cassini-9rx5.40: a provider slow to answer one write
    must not let the next start from labels another writer replaced since. A
    listing older than LISTING_REUSE_S is taken again before the next write
    (here every listing is too old, so each of the three writes lists)."""
    now = _now()
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": EXAMPLE_FULL, **{f"fleet-burst-{n}": IDLE for n in (1, 2, 3)}},
        [server(f"10{n}", f"burst-{n}", created=now - HOUR, seen_at=now - HOUR) for n in (1, 2, 3)],
    )
    monkeypatch.setattr(reconcile, "LISTING_REUSE_S", -1.0)
    listed = fake.FakeProvider.list_servers
    selectors: list[str] = []

    def counted(self, label_selector):
        selectors.append(label_selector)
        return listed(self, label_selector)

    monkeypatch.setattr(fake.FakeProvider, "list_servers", counted)

    run = cassini_run()

    assert cassini_run.launched_on(run).startswith("fleet-burst-")
    assert selectors == ["cassini.fleet=ephemeral,cassini.pool=burst"] * 4, selectors


def test_a_look_stamps_nothing_while_an_earlier_look_of_the_run_is_still_stamping(world, cassini_run, monkeypatch):
    """From the review of cassini-9rx5.40: a stamping thread that missed its
    deadline is still out. The run's next look starts no second one, so the
    late write of the first can never land after the second's and put an
    older clock back; it says so once, and the wait goes on. burst-1 is full
    and its pool at max_servers, so the first look finds no room, creates
    nothing, and the run looks again once its wait has passed."""
    now = _now()
    world.make(
        pool(max_servers=1),
        {"fleet-burst-1": busy(2)},
        [server("101", "burst-1", created=now - HOUR, seen_at=now - HOUR)],
    )
    released = threading.Event()
    writes: list[str] = []

    def hangs(self, server_id, labels):
        writes.append(server_id)
        released.wait(30)
        raise ProviderError(f"set labels on server {server_id}: read timed out")

    monkeypatch.setattr(fake.FakeProvider, "set_labels", hangs)
    clock = wait_clock(monkeypatch)
    try:
        run = cassini_run("--fleet-wait", "60")
    finally:
        released.set()

    assert run.exit_code == 2, run.output
    assert len(clock.sleeps) == 1, f"the run did not look twice: {clock.sleeps}"
    assert len(writes) == 1, f"a second look stamped while the first's stamping was still out: {writes}"
    skipped = [line for line in run.output.splitlines() if "an earlier look's stamping has not finished" in line]
    assert len(skipped) == 1, run.output


def test_the_next_cassini_run_in_the_process_stamps_its_own_look(world, cassini_run, monkeypatch):
    """cassini-2i57.11 (the review's RA-01): the stamping thread is the run's
    own placement's, not the process's. A run whose stamping missed its
    deadline leaves nothing behind that stops the next `cassini run` in the
    same process from stamping its own look, and nothing needs resetting
    between them. Only the first write hangs."""
    now = _now()
    _created_by_a_run(world, now)
    released = threading.Event()
    writes: list[str] = []
    write = fake.FakeProvider.set_labels

    def first_hangs(self, server_id, labels):
        writes.append(server_id)
        if len(writes) == 1:
            released.wait(30)
            raise ProviderError(f"set labels on server {server_id}: read timed out")
        return write(self, server_id, labels)

    monkeypatch.setattr(fake.FakeProvider, "set_labels", first_hangs)
    try:
        first = cassini_run()
        # The first run pinned its host for the process; the second looks anew.
        for pinned in (runtime.HOST_ENV, main.HOST_ORIGIN_ENV):
            os.environ.pop(pinned, None)
        later = _now()
        second = cassini_run()
    finally:
        released.set()

    assert cassini_run.launched_on(first) == "fleet-burst-1"
    assert cassini_run.launched_on(second) == "fleet-burst-1"
    assert len(writes) == 2, f"the second run did not stamp its own look: {writes}"
    assert "an earlier look's stamping has not finished" not in second.output, second.output
    labels = world.servers()["burst-1"]["labels"]
    assert _close_to_now(labels["cassini.seen-at"], later), labels
