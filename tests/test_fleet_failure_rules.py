"""A reading says where it failed, and an incomplete one deletes only what it can vouch for (cassini-2i57.9).

The lead's note on cassini-2i57.9, from the thin review of cassini-2i57.5: a
failure local to the controller (fork EAGAIN under load, a missing ssh
binary, a broken venv) reads every machine incomplete, and the unreachable
rule then deleted a server once its timeout passed since its seen-at. That is
invariant 13 of docs/architecture/fleet-state.md broken. So:

1. A reading says where it failed: in the controller (the probe could not
   run here), on the way (ssh could not reach the machine), or on the
   machine (it answered incomplete). `cassini fleet status` shows it.
2. The rules that delete on an incomplete reading, the unreachable rule and
   the provisioning rule, never delete on a controller-local failure.
3. A look in which every machine reads incomplete deletes nothing by them
   either, and reports the controller as suspect.

And the page's no-copy case 2 ("Delete gate"): a server no look ever read
completely is deleted with no copy only when no launch record names it and
the gate read its box and found its `.slots` holding nothing and its run
root empty. A record can block the shortcut and never enable it; a box the
gate cannot read blocks it too, so a server that never joined the tailnet
takes the snapshot path.

    a probe that cannot run here?                      failed in the controller; never deleted on it
    every machine incomplete, on the way?              nothing deleted; the controller is suspect
    one machine unreachable, the others read?          today's rule: copied, then deleted
    a never-read server, its box unreadable?           the snapshot path, never a deletion with no copy
    its box holding a reservation, or a run root?      copied first
    a launch record naming it?                         copied first
    its box read and empty?                            deleted with no copy, as before
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from cassini import launchstamp, main, runtime
from cassini.fleet.domain import Kind, Machine, Observation
from cassini.fleet.probe import CassiniProbe, with_slots
from tests import test_fleet_burst
from tests.fleet_box import FakeBoxes
from tests.fleet_world import IDLE, code, pool, server, top_once
from tests.test_fleet_look_reads_slots import _reserve
from tests.test_fleet_read_side import _child_printing

burst = test_fleet_burst.burst
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
PERMANENT = '\n[[machine]]\nname = "worker-a-vm"\nmax_runs = 3\n'
RAISES = {"raises": "[Errno 35] Resource temporarily unavailable"}
UNREACHABLE = {"unreachable": "ssh: connect to host fleet-burst-1 port 22: Connection timed out"}
# The box answered, but its daemon did not: the machine's own failure.
DAEMON_DOWN = {"top_once": top_once(reachable="no", poll_complete="unknown")}
_MACHINE = Machine(name="burst-1", kind=Kind.EPHEMERAL, ssh_alias="fleet-burst-1", max_runs=1)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _decisions(payload: dict) -> dict[str, dict]:
    return {d["name"]: d for d in payload["decisions"]}


def _seen_long_ago(now: datetime) -> dict:
    """burst-1, seen two hours ago: past its 60-minute unreachable timeout."""
    return server("101", "burst-1", created=now - 5 * HOUR, busy_at=now - 3 * HOUR, seen_at=now - 2 * HOUR)


# --- a reading says where it failed ---------------------------------------------------


def test_status_says_where_each_reading_failed(world):
    now = _now()
    world.make(
        PERMANENT + pool(),
        {
            "worker-a-vm": RAISES,
            "fleet-burst-1": UNREACHABLE,
            "fleet-burst-2": DAEMON_DOWN,
            "fleet-burst-3": IDLE,
        },
        [server(f"10{i}", f"burst-{i}", created=now - HOUR) for i in (1, 2, 3)],
    )

    machines = {m["name"]: m for m in world.json("status")["machines"]}

    assert {name: m["failed_at"] for name, m in machines.items()} == {
        "worker-a-vm": "controller",
        "burst-1": "transport",
        "burst-2": "machine",
        "burst-3": None,
    }


def test_a_probe_child_that_cannot_start_failed_in_the_controller(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "executable", str(tmp_path / "no-such-python"))

    reading = CassiniProbe(timeout_s=30).observe(_MACHINE)

    assert (reading.complete, getattr(reading, "failed_at", None)) == (False, "controller"), reading


@pytest.mark.parametrize(
    "payload, where",
    [
        (top_once(error="could not reach the box", reachable="unknown", poll_complete="unknown"), "transport"),
        (top_once(reachable="no", poll_complete="unknown"), "machine"),
        (top_once(poll_complete="no"), "machine"),
    ],
    ids=["box-unreachable", "daemon-down", "poll-partial"],
)
def test_the_probe_says_whether_the_way_or_the_machine_failed(tmp_path, monkeypatch, payload, where):
    _child_printing(tmp_path, monkeypatch, json.dumps(payload).encode())

    reading = CassiniProbe(timeout_s=30).observe(_MACHINE)

    assert (reading.complete, getattr(reading, "failed_at", None)) == (False, where), reading


def test_a_slot_listing_says_where_it_failed(tmp_path, monkeypatch):
    """The listing pipes the slot script over ssh: a transport that cannot
    start here is the controller's failure, ssh's 255 is the way's, and any
    other answer that is not the script's is the machine's."""
    complete = Observation(complete=True)
    boxes = FakeBoxes(tmp_path)
    monkeypatch.setattr(runtime, "run_slot_script", boxes.run_slot_script)
    boxes.broken[_MACHINE.ssh_alias] = subprocess.CompletedProcess([], 255, "", "ssh: connect timed out\n")
    on_the_way = with_slots(_MACHINE, complete)
    boxes.broken[_MACHINE.ssh_alias] = subprocess.CompletedProcess([], 127, "", "bash: python3: not found\n")
    on_the_machine = with_slots(_MACHINE, complete)

    def cannot_start(*args, **kwargs):
        raise OSError(35, "Resource temporarily unavailable")

    monkeypatch.setattr(runtime, "run_slot_script", cannot_start)
    in_the_controller = with_slots(_MACHINE, complete)

    assert [getattr(r, "failed_at", None) for r in (in_the_controller, on_the_way, on_the_machine)] == [
        "controller",
        "transport",
        "machine",
    ]
    assert not any(r.complete for r in (in_the_controller, on_the_way, on_the_machine))


def test_a_slot_listing_whose_transport_a_signal_killed_failed_in_the_controller(tmp_path, monkeypatch):
    """A negative exit status is the child killed by a signal here, on the
    controller (the OOM killer, a session that ended): nothing the machine
    said."""
    boxes = FakeBoxes(tmp_path)
    monkeypatch.setattr(runtime, "run_slot_script", boxes.run_slot_script)
    boxes.broken[_MACHINE.ssh_alias] = subprocess.CompletedProcess([], -9, "", "")

    reading = with_slots(_MACHINE, Observation(complete=True))

    assert (reading.complete, reading.failed_at) == (False, "controller"), reading


# --- the rules that delete on an incomplete reading ------------------------------------


def test_every_probe_raising_past_the_unreachable_timeout_deletes_nothing_and_says_why(world):
    """fork EAGAIN under load: every probe raises OSError, longer than the
    server's unreachable timeout. Nothing is copied, snapshotted or
    deleted; the decision and the controller line say why."""
    now = _now()
    world.make(PERMANENT + pool(), {"worker-a-vm": RAISES, "fleet-burst-1": RAISES}, [_seen_long_ago(now)])

    result = world.cli("reconcile", "--apply", "--json")

    payload = json.loads(result.stdout)
    decision = _decisions(payload)["burst-1"]
    assert world.deleted() == [] and world.read().get("events", []) == [], payload
    assert (decision["verdict"]["action"], decision["verdict"]["rule"]) == ("keep", "controller-failed"), decision
    assert "controller" in decision["verdict"]["reason"], decision
    assert "controller" in (payload["controller_suspect"] or ""), payload
    # Refused, not failed: nothing is deleted on an incomplete reading (cassini-2i57.13).
    assert result.exit_code == 2, result.output


def test_a_controller_local_failure_never_deletes_by_the_provisioning_rule(world):
    """A server created half an hour ago that no look ever read, its probe
    failing here while worker-a-vm reads: past the provisioning timeout,
    but its reading says nothing about it."""
    now = _now()
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": IDLE, "fleet-burst-1": RAISES},
        [server("101", "burst-1", created=now - 30 * MINUTE)],
    )

    payload = world.json("reconcile", "--apply")

    decision = _decisions(payload)["burst-1"]
    assert world.deleted() == [], payload
    assert (decision["verdict"]["action"], decision["verdict"]["rule"]) == ("keep", "controller-failed"), decision
    assert payload["controller_suspect"] is None, payload


def test_a_look_where_every_machine_reads_incomplete_on_the_way_deletes_nothing_and_names_the_controller(world):
    """Each reading blames the way, ssh, but every machine's does: the way
    out of this controller is the likelier fault (its tailnet down, say)."""
    now = _now()
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": UNREACHABLE, "fleet-burst-1": UNREACHABLE},
        [_seen_long_ago(now)],
    )

    result = world.cli("reconcile", "--apply", "--json")

    payload = json.loads(result.stdout)
    decision = _decisions(payload)["burst-1"]
    assert world.deleted() == [] and world.read().get("events", []) == [], payload
    assert (decision["verdict"]["action"], decision["verdict"]["rule"]) == ("keep", "controller-suspect"), decision
    assert "every machine" in (payload["controller_suspect"] or ""), payload
    assert result.exit_code == 2, result.output
    printed = world.cli("reconcile")
    assert "controller" in printed.stdout and "suspect" in printed.stdout, printed.stdout


def test_one_machine_unreachable_while_the_others_read_still_follows_todays_rule(world):
    now = _now()
    world.make(PERMANENT + pool(), {"worker-a-vm": IDLE, "fleet-burst-1": UNREACHABLE}, [_seen_long_ago(now)])

    payload = world.json("reconcile", "--apply")

    decision = _decisions(payload)["burst-1"]
    assert (decision["verdict"]["action"], decision["verdict"]["rule"], code(decision)) == (
        "delete",
        "unreachable",
        "done",
    ), decision
    assert world.read()["events"] == ["archive 101", "delete 101"]
    assert payload["controller_suspect"] is None


def test_a_forced_kill_in_a_look_that_suspects_the_controller_warns_and_goes_ahead(world):
    """--force is the operator's explicit call, so the kill still deletes;
    but every machine read incomplete, and the operator is told so. The
    warning says what happened, in the past tense: reconcile's own line
    about the suspect controller ("no server is deleted on an incomplete
    reading") is false of a forced kill (the thin review of d04358f)."""
    now = _now()
    world.make(PERMANENT + pool(), {"worker-a-vm": UNREACHABLE, "fleet-burst-1": UNREACHABLE}, [_seen_long_ago(now)])

    result = world.cli("kill", "burst-1", "--force")

    assert result.exit_code == 0, result.output
    assert world.deleted() == ["101"]
    warned = " ".join(result.stderr.split())
    assert "warning" in warned and "deleted burst-1 although every machine" in warned, result.stderr
    assert "controller itself may be at fault" in warned, result.stderr
    assert "no server is deleted" not in warned, result.stderr


def test_a_forced_kill_that_deletes_nothing_does_not_say_it_deleted(world):
    """Its copy failed, so the forced kill deleted nothing, and the
    past-tense warning would be false: none is printed."""
    now = _now()
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": UNREACHABLE, "fleet-burst-1": UNREACHABLE},
        [_seen_long_ago(now)],
        archive={"fail": {"burst-1": "rsync exited 255: ssh: connect timed out"}},
    )

    result = world.cli("kill", "burst-1", "--force")

    assert result.exit_code == 1, result.output
    assert world.deleted() == []
    assert "warning" not in result.stderr, result.stderr


# --- the no-copy case 2: a server no look ever read ---------------------------------------


def _never_read(burst, reading: dict) -> None:
    """worker-a-vm full, and burst-1 created half an hour ago, never read
    completely and never stamped: past its 15-minute provisioning timeout,
    under its 60-minute unreachable timeout. Its machine has a box."""
    now = _now()
    burst.write(
        test_fleet_burst.EXAMPLE + pool(table="[[pool]]"),
        {**test_fleet_burst.FULL, "fleet-burst-1": reading},
        [server("101", "burst-1", created=now - 30 * MINUTE)],
        boxes=True,
    )


def _reconciled(burst) -> dict:
    result = CliRunner().invoke(main.app, ["fleet", "reconcile", "--apply", "--json"])
    payload = json.loads(result.stdout)
    return _decisions(payload)["burst-1"]


def test_a_never_read_server_whose_box_reads_empty_is_deleted_without_a_copy(burst):
    _never_read(burst, DAEMON_DOWN)

    decision = _reconciled(burst)

    assert (decision["verdict"]["rule"], code(decision)) == ("provisioning", "done"), decision
    assert burst.world()["events"] == ["delete 101"]


def test_a_never_read_server_whose_box_cannot_be_read_takes_the_snapshot_path(burst):
    """It never joined the tailnet: no ssh reaches it, so nothing vouches
    that it holds nothing, and its copy fails as any copy of it would."""
    _never_read(burst, UNREACHABLE)
    burst.boxes.broken["fleet-burst-1"] = subprocess.CompletedProcess([], 255, "", "ssh: connect timed out\n")
    burst.update(lambda w: w.update(archive={"fail": {"burst-1": "rsync exited 255: ssh: connect timed out"}}))

    decision = _reconciled(burst)

    assert decision["verdict"]["rule"] == "provisioning", decision
    assert burst.world()["events"] == ["snapshot 101", "delete 101"], decision


@pytest.mark.parametrize("what", ["a reservation", "a run directory", "a launch record"])
def test_anything_found_or_recorded_on_a_never_read_server_has_it_copied_first(burst, what):
    _never_read(burst, DAEMON_DOWN)
    if what == "a reservation":
        _reserve("fleet-burst-1", "syncing-run")
    elif what == "a run directory":
        os.makedirs(os.path.join(burst.boxes.dir("fleet-burst-1"), "sa-abcd1234"))
    else:
        launchstamp.record("sa-abcd1234", "fleet-burst-1", run_id="r" * 32, full_run=True)

    decision = _reconciled(burst)

    assert decision["verdict"]["rule"] == "provisioning", decision
    assert burst.world()["events"] == ["archive 101", "delete 101"], decision
