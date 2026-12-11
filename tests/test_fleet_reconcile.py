"""`cassini fleet reconcile`, `fleet up`, and `fleet kill` (cassini-9rx5.9).

Every test but one drives the real CLI against a configuration file and a
`CASSINI_FLEET_FAKE` world. FakeProvider writes each mutation back to the
world file, so a test reads that file to see which servers a command
created, labelled, or deleted, exactly as a live command would leave them at
the provider.

The owner's rule: a temporary server is deleted its idle timeout after its
latest run finished, 30 minutes by default (cassini-2i57.62); the pool here
sets two hours. A Hetzner server goes only inside the last minutes of its
paid hour, so these tests create theirs so that a look falls there
(fleet_world.paid_hour_ending; tests/test_fleet_idle_paid_hour.py tests the
billing). The safety rules the tests pin:

    a deletion for idleness needs a complete reading, no live
    run of any kind, AND an idle clock older than the timeout     idle / busy
    an unreadable server goes provision_timeout after creation
    when never seen, else unreachable_timeout after seen-at, and
    neither rule can reach a complete reading                     unreadable servers
    a server without cassini.fleet=ephemeral is never touched     foreign server
    a permanent machine is never deleted                          kill permanent
    every mutation is a dry run unless --apply                    dry runs
    kill names its target and refuses a busy server without --force
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from cassini import main
from tests.fleet_world import BUSY, IDLE, WITNESS, WITNESS_READS, code, paid_hour_ending, pool, server, stamp, top_once

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


PERMANENT = """
[[machine]]
name = "worker-a-vm"
max_runs = 3
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _number(name: str) -> int:
    """n of a `burst-<n>` server name."""
    pool, _, n = name.rpartition("-")
    assert pool == "burst" and n.isdigit(), f"{name!r} is not burst-<n>"
    return int(n)


def _created(payload: dict) -> list[str]:
    """The names an `up --json` asked for, each checked to be burst-<n>.
    Which n is the naming's business (tests/test_fleet_server_creation.py):
    it is never one a deleted server had, so it is not 1, 2, 3."""
    names = [s["name"] for s in payload["servers"]]
    for name in names:
        _number(name)
    return names


def _decisions(payload: dict) -> dict[str, dict]:
    return {d["name"]: d for d in payload["decisions"]}


# --- reconcile: the idle clock --------------------------------------------


def test_an_idle_server_past_its_timeout_is_deleted_only_with_apply(world):
    now = _now()
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": IDLE, "fleet-burst-1": IDLE},
        [server("101", "burst-1", created=paid_hour_ending(now), busy_at=now - 3 * HOUR)],
    )

    dry = world.cli("reconcile")
    assert dry.exit_code == 0, dry.output
    assert "burst-1" in dry.stdout and "delete" in dry.stdout
    assert world.deleted() == [] and "burst-1" in world.servers()

    payload = world.json("reconcile")
    decision = _decisions(payload)["burst-1"]
    assert (payload["applied"], decision["verdict"]["action"], decision["verdict"]["rule"], code(decision)) == (
        False,
        "delete",
        "idle",
        None,
    )

    applied = world.cli("reconcile", "--apply")
    assert applied.exit_code == 0, applied.output
    assert world.deleted() == ["101"]
    assert "burst-1" not in world.servers()


def test_an_idle_server_inside_its_timeout_is_kept_and_says_when_it_goes(world):
    now = _now()
    busy_at = now - 30 * MINUTE
    # Created so its two hours pass inside the last minutes of a paid hour:
    # it goes when they pass (tests/test_fleet_idle_paid_hour.py for when not).
    world.make(
        pool(),
        {"fleet-burst-1": IDLE},
        [server("101", "burst-1", created=paid_hour_ending(busy_at + 2 * HOUR), busy_at=busy_at)],
    )
    decision = _decisions(world.json("reconcile", "--apply"))["burst-1"]
    assert (decision["verdict"]["action"], decision["verdict"]["rule"]) == ("keep", "idle")
    due = datetime.fromisoformat(decision["verdict"]["due_at"])
    assert abs((due - (busy_at + 2 * HOUR)).total_seconds()) <= 1
    assert world.deleted() == []


def test_a_server_never_seen_busy_counts_idle_from_its_creation(world):
    """No busy-at label at all: the idle clock starts when the server was
    created, so a server nobody ever used still goes away."""
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": IDLE, "fleet-burst-2": IDLE},
        [
            server("101", "burst-1", created=paid_hour_ending(now, hours=3)),
            server("102", "burst-2", created=now - 1 * HOUR),
        ],
    )
    world.cli("reconcile", "--apply")
    assert world.deleted() == ["101"]


def test_busy_at_older_than_creation_does_not_shorten_the_clock(world):
    """A label from before the server existed cannot make it older than it is."""
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": IDLE},
        [server("101", "burst-1", created=now - 1 * HOUR, busy_at=now - 30 * HOUR)],
    )
    world.cli("reconcile", "--apply")
    assert world.deleted() == []


@pytest.mark.parametrize(
    "runs",
    [
        (("run", "testing"),),
        (("run", "building"),),
        (("run", "provisioning"),),
        (("test", "testing"),),
        (("test", "building"), ("run", "failed")),
    ],
    ids=["full-run-testing", "full-run-building", "full-run-provisioning", "slice", "slice-beside-residue"],
)
def test_a_server_busy_now_is_never_deleted_however_old_busy_at_is(world, runs):
    """A live run of any kind holds the server, full run or slice. The
    controller stamps busy-at with the time it saw the run, so the idle
    clock restarts from now."""
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": {"top_once": top_once(*runs)}},
        [server("101", "burst-1", created=now - 40 * 24 * HOUR, busy_at=now - 30 * 24 * HOUR)],
    )
    old_label = world.servers()["burst-1"]["labels"]["cassini.busy-at"]

    dry = _decisions(world.json("reconcile"))["burst-1"]
    assert dry["verdict"]["action"] == "mark-busy"
    assert world.servers()["burst-1"]["labels"]["cassini.busy-at"] == old_label, "a dry run wrote a label"

    result = world.cli("reconcile", "--apply")
    assert result.exit_code == 0, result.output
    assert world.deleted() == []
    labels = world.servers()["burst-1"]["labels"]
    assert abs(int(labels["cassini.busy-at"]) - now.timestamp()) <= 60
    assert (labels["cassini.fleet"], labels["cassini.pool"]) == ("ephemeral", "burst"), "busy-at replaced the labels"


def test_a_finished_runs_residue_does_not_hold_a_server(world):
    """`failed` and `idle` containers are a finished run's leftovers, not a
    run: a server holding only those is idle."""
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": {"top_once": top_once(("run", "failed"), ("run", "idle"))}},
        [server("101", "burst-1", created=paid_hour_ending(now), busy_at=now - 3 * HOUR)],
    )
    world.cli("reconcile", "--apply")
    assert world.deleted() == ["101"]


def test_an_unreadable_busy_at_is_never_timed_out_and_is_restarted(world):
    """A label nobody can parse says nothing about idleness. Deleting on it
    would be deleting on a guess, so the controller restarts the clock."""
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": IDLE},
        [server("101", "burst-1", created=now - 30 * HOUR, busy_at="yesterday")],
    )
    decision = _decisions(world.json("reconcile", "--apply"))["burst-1"]
    assert decision["verdict"]["action"] == "mark-busy"
    assert world.deleted() == []
    assert abs(int(world.servers()["burst-1"]["labels"]["cassini.busy-at"]) - now.timestamp()) <= 60


# --- reconcile: unreadable servers ------------------------------------------


#
# `cassini.seen-at` is the time of the server's last complete reading, and
# reconcile writes it on every one. An unreadable server is timed from it:
# never seen, it goes `provision_timeout` after creation; seen before, it goes
# `unreachable_timeout` after seen-at. Neither rule can reach a server whose
# reading is complete, so neither can delete a reachable busy one.

UNREADABLE = [
    {"unreachable": "ssh: connect timed out"},
    {"top_once": top_once(poll_complete="no")},
    {"top_once": top_once(error="could not reach the box", reachable="unknown")},
    None,
]
UNREADABLE_IDS = ["ssh-fails", "partial-poll", "box-unreachable", "never-answered"]


def _unreadable(entry: dict | None) -> dict:
    return {} if entry is None else {"fleet-burst-1": entry}


def _burst_1(done) -> list:
    """burst-1's decision of a reconcile: the tests of a rule that deletes
    on an incomplete reading have a permanent machine that reads beside it
    (fleet_world.WITNESS, cassini-2i57.9)."""
    return [d for d in done.decisions if d.view.machine.name == "burst-1"]


@pytest.mark.parametrize("entry", UNREADABLE, ids=UNREADABLE_IDS)
def test_an_unreachable_reading_never_counts_as_idle(world, entry):
    """Past the idle timeout, but the reading cannot vouch for the run list.
    A partial poll that missed every run is not an empty server: it is kept
    on the unreachable clock, which started at its last complete reading."""
    now = _now()
    world.make(
        pool(),
        _unreadable(entry),
        [
            server(
                "101",
                "burst-1",
                created=now - 10 * HOUR,
                busy_at=now - (2 * HOUR + 30 * MINUTE),
                seen_at=now - 10 * MINUTE,
            )
        ],
    )
    decision = _decisions(world.json("reconcile", "--apply"))["burst-1"]
    assert (decision["state"], decision["verdict"]["action"], decision["verdict"]["rule"]) == (
        "unreachable",
        "keep",
        "unreachable",
    )
    assert world.deleted() == []


@pytest.mark.parametrize("entry", UNREADABLE, ids=UNREADABLE_IDS)
def test_a_server_never_seen_is_deleted_its_provision_timeout_after_creation(world, entry):
    """No complete reading ever, and 16 minutes old: it never booted. It costs
    the provisioning timeout, not the idle timeout plus the unreachable one."""
    now = _now()
    world.make(
        WITNESS + pool(),
        {**WITNESS_READS, **_unreadable(entry)},
        [server("101", "burst-1", created=now - 16 * MINUTE, busy_at=now - 16 * MINUTE)],
    )
    dry = _decisions(world.json("reconcile"))["burst-1"]
    assert (dry["verdict"]["action"], dry["verdict"]["rule"], code(dry)) == ("delete", "provisioning", None)
    assert world.deleted() == [], "a dry run deleted a server"

    applied = _decisions(world.json("reconcile", "--apply"))["burst-1"]
    assert (applied["verdict"]["action"], applied["verdict"]["rule"], code(applied)) == (
        "delete",
        "provisioning",
        "done",
    )
    assert world.deleted() == ["101"]


def test_a_server_never_seen_is_kept_until_its_provision_timeout_and_says_when(world):
    from cassini.fleet import reconcile

    created = datetime(2026, 11, 22, 10, 0, tzinfo=timezone.utc)
    world.make(WITNESS + pool(), WITNESS_READS, [server("101", "burst-1", created=created, busy_at=created)])
    early = reconcile.reconcile(apply=True, now=created + 15 * MINUTE - timedelta(seconds=1))
    [decision] = _burst_1(early)
    assert (decision.verdict.action.value, decision.verdict.rule.value) == ("keep", "provisioning")
    assert decision.verdict.due_at == created + 15 * MINUTE
    assert world.deleted() == []

    due = reconcile.reconcile(apply=True, now=created + 15 * MINUTE)
    assert [d.verdict.action.value for d in _burst_1(due)] == ["delete"]
    assert world.deleted() == ["101"]


@pytest.mark.parametrize("entry", UNREADABLE, ids=UNREADABLE_IDS)
def test_a_server_seen_then_unreadable_is_deleted_its_unreachable_timeout_after_seen_at(world, entry):
    """Seen 61 minutes ago and unreadable since: it goes one hour after its
    last complete reading, whatever busy-at says."""
    now = _now()
    world.make(
        WITNESS + pool(),
        {**WITNESS_READS, **_unreadable(entry)},
        [server("101", "burst-1", created=now - 5 * HOUR, busy_at=now - 61 * MINUTE, seen_at=now - 61 * MINUTE)],
    )
    dry = _decisions(world.json("reconcile"))["burst-1"]
    assert (dry["verdict"]["action"], dry["verdict"]["rule"]) == ("delete", "unreachable")
    assert world.deleted() == [], "a dry run deleted a server"

    applied = _decisions(world.json("reconcile", "--apply"))["burst-1"]
    assert (applied["verdict"]["action"], applied["verdict"]["rule"], code(applied)) == (
        "delete",
        "unreachable",
        "done",
    )
    assert world.deleted() == ["101"]


def test_the_unreachable_boundary_follows_seen_at_on_an_injected_clock(world):
    from cassini.fleet import reconcile

    seen = datetime(2026, 11, 22, 10, 0, tzinfo=timezone.utc)
    world.make(
        WITNESS + pool(),
        {**WITNESS_READS, "fleet-burst-1": {"unreachable": "ssh: connect timed out"}},
        [server("101", "burst-1", created=seen - 3 * HOUR, busy_at=seen - 2 * HOUR, seen_at=seen)],
    )
    early = reconcile.reconcile(apply=True, now=seen + HOUR - timedelta(seconds=1))
    [decision] = _burst_1(early)
    assert (decision.verdict.action.value, decision.verdict.rule.value) == ("keep", "unreachable")
    assert decision.verdict.due_at == seen + HOUR
    assert world.deleted() == []
    assert world.servers()["burst-1"]["labels"]["cassini.seen-at"] == stamp(seen), "an unreadable reading moved seen-at"

    due = reconcile.reconcile(apply=True, now=seen + HOUR)
    assert [d.verdict.action.value for d in _burst_1(due)] == ["delete"]
    assert world.deleted() == ["101"]


def test_seen_at_older_than_creation_does_not_shorten_the_unreachable_clock(world):
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": {"unreachable": "ssh: connect timed out"}},
        [server("101", "burst-1", created=now - 30 * MINUTE, busy_at=now - 30 * MINUTE, seen_at=now - 30 * HOUR)],
    )
    decision = _decisions(world.json("reconcile", "--apply"))["burst-1"]
    assert (decision["verdict"]["action"], decision["verdict"]["rule"]) == ("keep", "unreachable")
    assert world.deleted() == []


def test_an_unparseable_seen_at_is_never_timed_out_and_is_restarted(world):
    """A seen-at nobody can parse says nothing about when the server was last
    read. Deleting on it would be deleting on a guess, so the clock restarts."""
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": {"unreachable": "ssh: connect timed out"}},
        [server("101", "burst-1", created=now - 30 * HOUR, busy_at=now - 30 * HOUR, seen_at="last tuesday")],
    )
    decision = _decisions(world.json("reconcile", "--apply"))["burst-1"]
    assert (decision["verdict"]["action"], decision["verdict"]["rule"]) == ("keep", "seen-at-unreadable")
    assert world.deleted() == []
    assert abs(int(world.servers()["burst-1"]["labels"]["cassini.seen-at"]) - now.timestamp()) <= 60


def test_a_provisioning_server_is_kept(world):
    now = _now()
    world.make(pool(), {}, [server("101", "burst-1", created=now - 2 * MINUTE, busy_at=now - 2 * MINUTE)])
    decision = _decisions(world.json("reconcile", "--apply"))["burst-1"]
    assert (decision["state"], decision["verdict"]["action"], decision["verdict"]["rule"]) == (
        "provisioning",
        "keep",
        "provisioning",
    )
    assert world.deleted() == []


# --- reconcile: seen-at is written on every complete reading ---------------


@pytest.mark.parametrize(
    "entry, busy_at",
    [(IDLE, 30 * MINUTE), (BUSY, 30 * 24 * HOUR), ({"top_once": top_once(("test", "testing"))}, 30 * 24 * HOUR)],
    ids=["idle-kept", "full-run", "slice"],
)
def test_every_complete_reading_stamps_seen_at_and_only_with_apply(world, entry, busy_at):
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": entry},
        [server("101", "burst-1", created=now - 40 * 24 * HOUR, busy_at=now - busy_at, seen_at=now - 50 * MINUTE)],
    )
    old = world.servers()["burst-1"]["labels"]["cassini.seen-at"]
    dry = _decisions(world.json("reconcile"))["burst-1"]
    assert dry["verdict"]["mark_seen"] is True
    assert world.servers()["burst-1"]["labels"]["cassini.seen-at"] == old, "a dry run wrote a label"

    result = world.cli("reconcile", "--apply")
    assert result.exit_code == 0, result.output
    labels = world.servers()["burst-1"]["labels"]
    assert abs(int(labels["cassini.seen-at"]) - now.timestamp()) <= 60
    assert (labels["cassini.fleet"], labels["cassini.pool"]) == ("ephemeral", "burst"), "seen-at replaced the labels"
    assert world.deleted() == []


@pytest.mark.parametrize("seen_at", [None, 30 * 24 * HOUR], ids=["never-seen", "seen-a-month-ago"])
def test_a_reachable_busy_server_is_never_deleted_by_the_provision_or_unreachable_rule(world, seen_at):
    """A month old, never seen or seen a month ago, busy-at a month old: a
    complete reading with a live run holds it, and both clocks restart."""
    now = _now()
    listed = server(
        "101",
        "burst-1",
        created=now - 31 * 24 * HOUR,
        busy_at=now - 30 * 24 * HOUR,
        seen_at=None if seen_at is None else now - seen_at,
    )
    world.make(pool(), {"fleet-burst-1": BUSY}, [listed])
    decision = _decisions(world.json("reconcile", "--apply"))["burst-1"]
    assert (decision["verdict"]["action"], decision["verdict"]["rule"]) == ("mark-busy", "busy")
    assert world.deleted() == []
    labels = world.servers()["burst-1"]["labels"]
    assert abs(int(labels["cassini.busy-at"]) - now.timestamp()) <= 60
    assert abs(int(labels["cassini.seen-at"]) - now.timestamp()) <= 60


def test_status_shows_seen_at_and_the_unreachable_deadline(world):
    now = _now()
    seen = now - 20 * MINUTE
    world.make(
        pool(),
        {"fleet-burst-1": {"unreachable": "ssh: connect timed out"}},
        [server("101", "burst-1", created=now - 5 * HOUR, busy_at=now - HOUR, seen_at=seen)],
    )
    burst = {m["name"]: m for m in world.json("status")["machines"]}["burst-1"]
    assert abs(datetime.fromisoformat(burst["seen_at"]).timestamp() - seen.timestamp()) <= 1
    due = datetime.fromisoformat(burst["verdict"]["due_at"])
    assert abs((due - (seen + HOUR)).total_seconds()) <= 1


# --- reconcile: what the fleet does not own ---------------------------------


def test_a_server_without_the_fleet_label_is_never_touched(world):
    """Same pool label, same naming, idle for a month: without
    cassini.fleet=ephemeral it is not the fleet's, whoever made it."""
    now = _now()
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": IDLE, "fleet-dolt-backup": IDLE, "fleet-burst-9": IDLE},
        [
            server("102", "dolt-backup", created=now - 30 * 24 * HOUR, busy_at=now - 30 * 24 * HOUR, fleet="none"),
            server("103", "burst-9", created=now - 30 * 24 * HOUR, busy_at=now - 30 * 24 * HOUR, fleet="manual"),
        ],
    )
    assert world.cli("reconcile", "--apply").exit_code == 0
    for name in ("dolt-backup", "burst-9"):
        assert world.cli("kill", name, "--force").exit_code == 2
    assert world.deleted() == []
    assert set(world.servers()) == {"dolt-backup", "burst-9"}
    labels = world.servers()["dolt-backup"]["labels"]
    assert labels["cassini.busy-at"] == stamp(now - 30 * 24 * HOUR), "a foreign server was relabelled"
    assert not any("cassini.seen-at" in s["labels"] for s in world.servers().values()), "a foreign server was stamped"


def test_reconcile_never_deletes_a_permanent_machine(world):
    world.make(PERMANENT + pool(), {"worker-a-vm": IDLE}, [])
    decision = _decisions(world.json("reconcile", "--apply"))["worker-a-vm"]
    assert (decision["kind"], decision["verdict"]["action"], decision["verdict"]["rule"]) == (
        "permanent",
        "keep",
        "permanent",
    )
    assert world.deleted() == []


def test_an_unlisted_pool_changes_nothing(world):
    """When the provider cannot be listed, the fleet does not know which
    servers exist. Reconcile reports that and decides nothing."""
    world.make(PERMANENT + pool(), {"worker-a-vm": IDLE}, [])
    raw = world.read()
    raw["servers"] = "not a list"
    world.path.write_text(json.dumps(raw))
    result = world.cli("reconcile", "--apply")
    assert result.exit_code == 1
    assert "not listed" in result.output
    assert world.read().get("deleted") is None


def test_the_idle_boundary_follows_an_injected_clock(world):
    """Every clock is injectable: the same world, judged one second before
    and exactly at the idle timeout, which passes inside the last minutes of
    the server's paid hour."""
    from cassini.fleet import reconcile

    busy_at = datetime(2026, 11, 22, 10, 0, tzinfo=timezone.utc)
    world.make(
        pool(),
        {"fleet-burst-1": IDLE},
        [server("101", "burst-1", created=paid_hour_ending(busy_at + 2 * HOUR, hours=3), busy_at=busy_at)],
    )
    early = reconcile.reconcile(apply=True, now=busy_at + 2 * HOUR - timedelta(seconds=1))
    assert [d.verdict.action.value for d in early.decisions] == ["keep"]
    assert world.deleted() == []
    due = reconcile.reconcile(apply=True, now=busy_at + 2 * HOUR)
    assert [d.verdict.action.value for d in due.decisions] == ["delete"]
    assert world.deleted() == ["101"]


def test_status_shows_busy_at_and_when_each_server_goes(world):
    now = _now()
    busy_at = now - 30 * MINUTE
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": IDLE, "fleet-burst-1": IDLE},
        [server("101", "burst-1", created=now - 5 * HOUR, busy_at=busy_at)],
    )
    machines = {m["name"]: m for m in world.json("status")["machines"]}
    burst = machines["burst-1"]
    assert abs(datetime.fromisoformat(burst["busy_at"]).timestamp() - busy_at.timestamp()) <= 1
    assert (burst["verdict"]["action"], burst["verdict"]["rule"]) == ("keep", "idle")
    assert burst["verdict"]["due_at"] is not None
    assert machines["worker-a-vm"]["busy_at"] is None
    assert machines["worker-a-vm"]["verdict"]["rule"] == "permanent"


# --- kill -------------------------------------------------------------------


def test_kill_deletes_a_named_idle_server_at_once(world):
    """kill names its target, so it needs no --apply, and an operator's kill
    does not wait for the idle timeout. It does wait out the 15 minutes a
    placed run may take to go live, which a busy-at younger than that may
    be (cassini-2i57.9): this one was busy 20 minutes ago, five before."""
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": IDLE, "fleet-burst-2": IDLE},
        [
            server("101", "burst-1", created=now - HOUR, busy_at=now - 20 * MINUTE),
            server("102", "burst-2", created=now - HOUR, busy_at=now - 20 * MINUTE),
        ],
    )
    result = world.cli("kill", "burst-2")
    assert result.exit_code == 0, result.output
    assert "burst-2" in result.stdout
    assert world.deleted() == ["102"]


def test_kill_refuses_a_permanent_machine_even_with_force(world):
    world.make(PERMANENT + pool(), {"worker-a-vm": IDLE}, [])
    for args in (("kill", "worker-a-vm"), ("kill", "worker-a-vm", "--force")):
        result = world.cli(*args)
        assert result.exit_code == 2
        assert "permanent" in result.output
    assert world.deleted() == []


def test_kill_refuses_a_name_a_permanent_machine_shares_with_a_server(world):
    """A configured machine and a provider server with the same name: the
    name means the permanent machine, so kill refuses rather than guess."""
    now = _now()
    world.make(
        '[[machine]]\nname = "burst-1"\nmax_runs = 1\n' + pool(),
        {"burst-1": IDLE, "fleet-burst-1": IDLE},
        [server("101", "burst-1", created=now - 5 * HOUR, busy_at=now - 3 * HOUR)],
    )
    result = world.cli("kill", "burst-1", "--force")
    assert result.exit_code == 2
    assert "permanent" in result.output
    assert world.deleted() == []


@pytest.mark.parametrize(
    "entry, complaint",
    [
        (BUSY, "live run"),
        ({"top_once": top_once(("test", "testing"))}, "live run"),
        ({"unreachable": "ssh: connect timed out"}, "--force"),
    ],
    ids=["full-run", "slice", "unreachable"],
)
def test_kill_refuses_a_busy_or_unreadable_server_without_force(world, entry, complaint):
    now = _now()
    world.make(pool(), {"fleet-burst-1": entry}, [server("101", "burst-1", created=now - 5 * HOUR, busy_at=now)])
    refused = world.cli("kill", "burst-1")
    assert refused.exit_code == 2
    assert complaint in refused.output
    assert world.deleted() == []

    forced = world.cli("kill", "burst-1", "--force")
    assert forced.exit_code == 0, forced.output
    assert world.deleted() == ["101"]


def test_kill_an_unknown_name_says_what_exists(world):
    now = _now()
    world.make(pool(), {"fleet-burst-1": IDLE}, [server("101", "burst-1", created=now - HOUR)])
    result = world.cli("kill", "burst-7")
    assert result.exit_code == 2
    assert "burst-7" in result.output and "burst-1" in result.output
    assert world.deleted() == []


# --- up ---------------------------------------------------------------------


def test_up_is_a_dry_run_without_apply(world):
    world.make(pool(), {}, [])
    result = world.cli("up", "--count", "2")
    assert result.exit_code == 0, result.output
    assert len(re.findall(r"would create burst-[0-9]+ ", result.stdout)) == 2
    assert world.servers() == {}


def test_up_names_servers_uniquely_and_labels_them_for_the_fleet(world):
    """Names are `<pool>-<n>`, past every number the pool already uses
    (and every one it ever used, tests/test_fleet_server_creation.py), and
    every new server carries the fleet, pool, and busy-at labels: the labels
    are the only record that it is the fleet's to delete."""
    now = _now()
    world.make(
        pool(max_servers=4),
        {"fleet-burst-1": IDLE, "fleet-burst-3": IDLE},
        [
            server("101", "burst-1", created=now - HOUR, busy_at=now),
            server("103", "burst-3", created=now - HOUR, busy_at=now),
        ],
    )
    payload = world.json("up", "--count", "2", "--apply")
    names = _created(payload)
    assert [_number(n) - _number(names[0]) for n in names] == [0, 1] and _number(names[0]) > 3
    assert [code(s) for s in payload["servers"]] == ["done", "done"]
    servers = world.servers()
    for name in names:
        labels = servers[name]["labels"]
        assert (labels["cassini.fleet"], labels["cassini.pool"]) == ("ephemeral", "burst")
        assert abs(int(labels["cassini.busy-at"]) - now.timestamp()) <= 60
        assert (servers[name]["server_type"], servers[name]["image"]) == ("ccx63", "cassini-box")


def test_up_respects_max_servers(world):
    now = _now()
    world.make(pool(max_servers=2), {"fleet-burst-1": BUSY}, [server("101", "burst-1", created=now - HOUR)])
    payload = world.json("up", "--count", "3", "--apply")
    [made] = _created(payload)
    assert "max_servers" in payload["reason"]
    assert set(world.servers()) == {"burst-1", made}

    full = world.json("up", "--count", "2", "--apply")
    assert full["servers"] == [] and "max_servers" in full["reason"]
    assert set(world.servers()) == {"burst-1", made}


def test_an_unreachable_server_still_counts_toward_max_servers(world):
    now = _now()
    world.make(
        pool(max_servers=1),
        {"fleet-burst-1": {"unreachable": "timed out"}},
        [server("101", "burst-1", created=now - 5 * HOUR)],
    )
    payload = world.json("up", "--count", "1", "--apply")
    assert payload["servers"] == []
    assert set(world.servers()) == {"burst-1"}


def test_up_counts_a_provisioning_server_toward_the_request(world):
    """A server on its way is capacity already asked for: one more request
    for one server waits for it instead of creating a second."""
    now = _now()
    world.make(pool(), {}, [server("101", "burst-1", created=now - 2 * MINUTE, busy_at=now - 2 * MINUTE)])
    one = world.json("up", "--apply")
    assert one["servers"] == [] and "burst-1" in one["reason"] and "provisioning" in one["reason"]
    assert set(world.servers()) == {"burst-1"}

    two = world.json("up", "--count", "2", "--apply")
    assert len(_created(two)) == 1


def test_up_without_count_asks_for_a_server_only_when_no_machine_has_a_free_slot(world):
    world.make(PERMANENT + pool(), {"worker-a-vm": BUSY}, [])
    room = world.json("up", "--apply")
    assert room["servers"] == [] and "free" in room["reason"]
    assert world.servers() == {}

    full = {"top_once": top_once(("run", "testing"), ("run", "testing"), ("run", "building"))}
    world.make(PERMANENT + pool(), {"worker-a-vm": full}, [])
    payload = world.json("up", "--apply")
    [made] = _created(payload)
    assert set(world.servers()) == {made}


def test_up_with_an_unreachable_permanent_machine_counts_no_slot_there(world):
    """An unreadable machine offers no capacity, so it cannot be the reason
    to wait."""
    world.make(PERMANENT + pool(), {"worker-a-vm": {"unreachable": "timed out"}}, [])
    payload = world.json("up", "--apply")
    assert len(_created(payload)) == 1


def test_out_of_capacity_is_reported_not_raised(world):
    pairs = [[t, loc] for t in ("ccx63", "ccx53") for loc in ("hel1", "fsn1")]
    world.make(pool(), {}, [], out_of_stock=pairs)
    result = world.cli("up", "--apply")
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), "OutOfCapacity escaped as a traceback"
    assert "out of capacity" in result.output.lower()
    assert world.servers() == {}

    payload = world.json("up", "--apply")
    assert len(_created(payload)) == 1
    assert [(code(s), s["outcome"]["reason"]) for s in payload["servers"]] == [("failed", "out-of-capacity")]


def test_up_falls_back_through_the_preferred_types_and_locations(world):
    world.make(pool(), {}, [], out_of_stock=[["ccx63", "hel1"], ["ccx63", "fsn1"]])
    payload = world.json("up", "--apply")
    assert len(_created(payload)) == 1
    assert [(s["server_type"], s["location"]) for s in payload["servers"]] == [("ccx53", "hel1")]


# --- configuration ----------------------------------------------------------


@pytest.mark.parametrize("args", [("reconcile",), ("up",), ("kill", "burst-1")])
def test_every_command_refuses_without_a_configuration(tmp_path, monkeypatch, args):
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(tmp_path / "nope.toml"))
    result = CliRunner().invoke(main.app, ["fleet", *args])
    assert result.exit_code == 2
    assert "nope.toml" in result.stderr


def test_without_a_pool_reconcile_has_nothing_to_do_and_up_refuses(world):
    world.make(PERMANENT, {"worker-a-vm": IDLE}, [])
    result = world.cli("reconcile", "--apply")
    assert result.exit_code == 0, result.output
    up = world.cli("up", "--apply")
    assert up.exit_code == 2
    assert "pool" in up.output
