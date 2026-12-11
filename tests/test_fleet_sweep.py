"""Reconcile sweeps the builders a killed bake left behind (cassini-9rx5.23).

`cassini fleet bake` deletes its builder on every exit path but SIGKILL, and
the next bake sweeps one left that way. Bakes are rare, so a builder could
bill for days before the next one. Reconcile runs every two minutes from
cron, so it sweeps them too: every server labelled cassini.fleet=builder for
a configured pool past its own cassini.deadline, or, without one it can
read, older than the longest budget any bake can have (cassini-2i57.27), as
bake.plan() judges one stale. Nothing else.

The tests drive the real CLI against a `CASSINI_FLEET_FAKE` world, with
tests/fleet_world.py's World and builders, as tests/test_fleet_reconcile.py
does.

    a stale builder?                          deleted with --apply, listed without
    a builder still inside the bake budget?   kept: its bake may be running
    a builder whose deadline cannot be read?  kept until the longest bake's 610 minutes
    another pool's, or not a builder?         never touched by the sweep
    a pool whose servers cannot be listed?    not swept, and the run fails as it did
    a bake owns it again before the delete?   the sweep only lists; reconcile deletes through the gate,
                                              which lists the builders again at its own clock and
                                              keeps it (cassini-2i57.9)
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from cassini.fleet import fake
from tests.fleet_world import IDLE, code, pool, server, why
from tests.test_fleet_reconcile import HOUR, PERMANENT, _now

MINUTE = timedelta(minutes=1)
# The longest any bake can own its builder (cassini-2i57.27): twice the
# 300-minute ceiling of --timeout-minutes plus ten minutes. A builder with
# no deadline label it can read is judged by it.
LONGEST_BAKE = timedelta(minutes=2 * 300 + 10)
# Older than that.
PAST_ANY_BAKE = 11 * HOUR


def _builder(id_: str, name: str, created: datetime, *, fleet: str = "builder", pool: str = "burst") -> dict:
    return {
        "id": id_,
        "name": name,
        "server_type": "cpx62",
        "location": "hel1",
        "status": "running",
        "created_at": created.isoformat(),
        "labels": {"cassini.fleet": fleet, "cassini.pool": pool},
    }


def _servers(now: datetime) -> list[dict]:
    return [
        # No deadline label, and past the longest budget any bake can have:
        # its bake was killed (cassini-2i57.27; five hours old before, past
        # the default bake's budget).
        _builder("201", "bake-burst-1", now - PAST_ANY_BAKE),
        # Inside the budget: a bake may still be waiting on it.
        _builder("202", "bake-burst-2", now - 80 * MINUTE),
        # A pool the configuration does not declare.
        _builder("203", "bake-other-1", now - PAST_ANY_BAKE, pool="other"),
        # A temporary server, busy and young: reconcile's own rules keep it.
        server("204", "burst-1", created=now - 5 * HOUR, busy_at=now - 5 * MINUTE),
    ]


def test_a_stale_builder_is_deleted_by_reconcile_with_apply_and_only_then(world):
    now = _now()
    world.make(PERMANENT + pool(), {"worker-a-vm": IDLE, "fleet-burst-1": IDLE}, _servers(now))

    dry = world.json("reconcile")
    assert [(b["server_id"], b["pool"], code(b)) for b in dry["stale_builders"]] == [("201", "burst", None)]
    assert world.deleted() == []
    printed = world.cli("reconcile")
    assert printed.exit_code == 0, printed.output
    assert "bake-burst-1" in printed.stdout and "builder" in printed.stdout

    applied = world.cli("reconcile", "--apply")

    assert applied.exit_code == 0, applied.output
    assert "bake-burst-1" in applied.stdout
    assert world.deleted() == ["201"]
    assert set(world.servers()) == {"bake-burst-2", "bake-other-1", "burst-1"}


def test_the_applied_json_says_the_builder_was_deleted(world):
    now = _now()
    world.make(PERMANENT + pool(), {"worker-a-vm": IDLE, "fleet-burst-1": IDLE}, _servers(now))

    payload = world.json("reconcile", "--apply")

    [builder] = payload["stale_builders"]
    assert (builder["server_id"], builder["name"], code(builder)) == ("201", "bake-burst-1", "done")
    assert payload["builder_errors"] == {}


def test_no_builder_is_swept_from_a_pool_that_cannot_be_listed(world):
    """The pool's provider is failing: reconcile already reports it and
    fails; the sweep adds no deletion and no second error for it."""
    now = _now()
    world.make(PERMANENT + pool(), {"worker-a-vm": IDLE}, _servers(now), list_errors="hetzner is down")

    applied = world.cli("reconcile", "--apply")

    assert applied.exit_code == 1
    assert world.deleted() == []
    payload = world.json("reconcile")
    assert payload["stale_builders"] == [] and payload["builder_errors"] == {}


def test_a_fleet_with_no_pool_sweeps_nothing(world):
    world.make(PERMANENT, {"worker-a-vm": IDLE}, [_builder("201", "bake-burst-1", _now() - 5 * HOUR)])

    applied = world.cli("reconcile", "--apply")

    assert applied.exit_code == 0, applied.output
    assert world.deleted() == []


# --- the builder's own deadline (cassini-9rx5.39) ---------------------------------------------


def _with_deadline(raw: dict, deadline: datetime) -> dict:
    raw["labels"]["cassini.deadline"] = str(int(deadline.timestamp()))
    return raw


def test_a_builder_inside_its_labelled_deadline_is_kept_and_one_past_it_is_swept(world):
    """A bake labels its builder with its own deadline, created plus twice
    its --timeout-minutes. A builder of a bake given longer than the default
    is kept past the default budget until that deadline; one whose deadline
    has passed is swept even when the default budget would keep it. One
    with no label is judged by the longest bake's budget (cassini-2i57.27)."""
    now = _now()
    servers = [
        # Five hours old, but its bake allowed three hours a wait.
        _with_deadline(_builder("211", "bake-burst-long", now - 5 * HOUR), now + HOUR),
        # Twenty minutes old, from a bake given five minutes a wait.
        _with_deadline(_builder("212", "bake-burst-short", now - 20 * MINUTE), now - 10 * MINUTE),
        # No label: the longest bake's budget (cassini-2i57.27).
        _builder("213", "bake-burst-old", now - PAST_ANY_BAKE),
        _builder("214", "bake-burst-young", now - 80 * MINUTE),
    ]
    world.make(PERMANENT + pool(), {"worker-a-vm": IDLE}, servers)

    applied = world.json("reconcile", "--apply")

    assert sorted(b["server_id"] for b in applied["stale_builders"]) == ["212", "213"]
    assert sorted(world.deleted()) == ["212", "213"]
    assert set(world.servers()) == {"bake-burst-long", "bake-burst-young"}


def test_a_builder_whose_deadline_cannot_be_read_is_swept_only_past_the_longest_bakes_budget(world):
    """cassini-2i57.27: the sweep fell back to the default bake's budget,
    160 minutes, so it deleted the builder of a bake given a longer
    --timeout-minutes whose label it could not read while that bake still
    ran. Now the fallback is the longest budget any bake can have: a missing
    label and one that is not a time alike."""
    now = _now()
    servers = [
        _builder("221", "bake-burst-a", now - LONGEST_BAKE + MINUTE),
        _builder("222", "bake-burst-b", now - LONGEST_BAKE - MINUTE),
        _builder("223", "bake-burst-c", now - LONGEST_BAKE + MINUTE),
        _builder("224", "bake-burst-d", now - LONGEST_BAKE - MINUTE),
    ]
    for raw in servers[2:]:
        raw["labels"]["cassini.deadline"] = "soon"
    world.make(PERMANENT + pool(), {"worker-a-vm": IDLE}, servers)

    applied = world.json("reconcile", "--apply")

    assert sorted(b["server_id"] for b in applied["stale_builders"]) == ["222", "224"]
    assert sorted(world.deleted()) == ["222", "224"]


def test_a_deadline_label_past_the_longest_bake_holds_a_builder_only_that_long(world):
    """cassini-2i57.27 review: a deadline that reads as a time was honoured
    however far ahead it lay, so a builder labelled with one a month away
    was never swept. No bake owns a builder longer than the longest budget
    any bake can have, so that is the most a label can hold it."""
    now = _now()
    month = now + 30 * 24 * HOUR
    servers = [
        _with_deadline(_builder("231", "bake-burst-a", now - LONGEST_BAKE + MINUTE), month),
        _with_deadline(_builder("232", "bake-burst-b", now - LONGEST_BAKE - MINUTE), month),
    ]
    world.make(PERMANENT + pool(), {"worker-a-vm": IDLE}, servers)

    applied = world.json("reconcile", "--apply")

    assert [b["server_id"] for b in applied["stale_builders"]] == ["232"]
    assert world.deleted() == ["232"]


# --- the sweep deletes through the gate (cassini-2i57.9) -------------------------


def _builder_listings_then(world, monkeypatch, change) -> None:
    """`change(state)` runs on the world once the first builder listing has
    answered: what happens between the sweep's listing and its delete."""
    listed = fake.FakeProvider.list_servers
    done: list[bool] = []

    def list_servers(self, label_selector):
        servers = listed(self, label_selector)
        if "cassini.fleet=builder" in label_selector and not done:
            done.append(True)
            state = world.read()
            change(state)
            world.path.write_text(json.dumps(state))
        return servers

    monkeypatch.setattr(fake.FakeProvider, "list_servers", list_servers)


def test_a_stale_builder_is_read_again_before_its_delete_and_kept_when_a_bake_owns_it_now(world, monkeypatch):
    """The sweep lists a stale builder; before reconcile deletes it, the
    builder's labels say a bake owns it until an hour from now. The gate
    lists the builders again at its own clock, and keeps it. Builder 201
    is younger than the longest bake (cassini-2i57.27 caps any deadline
    there) and stale only by its deadline label, which the bake renews."""
    now = _now()
    servers = _servers(now)
    servers[0] = _with_deadline(_builder("201", "bake-burst-1", now - 5 * HOUR), now - MINUTE)
    world.make(PERMANENT + pool(), {"worker-a-vm": IDLE, "fleet-burst-1": IDLE}, servers)

    def owned_again(state: dict) -> None:
        [raw] = [s for s in state["servers"] if s["id"] == "201"]
        raw["labels"]["cassini.deadline"] = str(int((now + HOUR).timestamp()))

    _builder_listings_then(world, monkeypatch, owned_again)

    payload = world.json("reconcile", "--apply")

    assert world.deleted() == [], payload
    [builder] = payload["stale_builders"]
    assert (builder["server_id"], code(builder)) == ("201", "kept"), builder
    assert "read again" in (why(builder) or ""), builder
