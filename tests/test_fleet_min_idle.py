"""A pool's `min_idle_servers` keeps that many warm idle servers while the pool is busy (cassini-9rx5.22).

A warm server takes a full run in about 22 minutes where a cold one takes 34
(bd memory cassini-fleet-optimizes-for-fastest-execution), so a pool may keep
a few idle servers past their own idle timeout while the pool as a whole
has been busy within it. Once no server of the pool has been busy for the idle
timeout, nothing is kept, and the default of 0 keeps nothing ever.

Every test drives the real `cassini fleet reconcile --apply` against a
configuration file and a `CASSINI_FLEET_FAKE` world (tests/fleet_world.py's
World), and reads which servers the fake provider deleted.
"""

from __future__ import annotations

from datetime import datetime, timezone

from tests.fleet_world import BUSY, IDLE, World, paid_hour_ending, pool, server
from tests.test_fleet_reconcile import HOUR, MINUTE, _decisions


def _warm_pool(min_idle: int | None) -> str:
    line = "" if min_idle is None else f"min_idle_servers = {min_idle}\n"
    return pool() + line


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _burst_tail(world: World, min_idle: int | None) -> None:
    """The tail of a burst: two servers finished three hours ago, past the
    two-hour idle timeout, and a third still runs a full run."""
    now = _now()
    world.make(
        _warm_pool(min_idle),
        {"fleet-burst-1": IDLE, "fleet-burst-2": IDLE, "fleet-burst-3": BUSY},
        [
            server("101", "burst-1", created=paid_hour_ending(now), busy_at=now - 3 * HOUR),
            server("102", "burst-2", created=paid_hour_ending(now), busy_at=now - 3 * HOUR - MINUTE),
            server("103", "burst-3", created=paid_hour_ending(now), busy_at=now - 3 * HOUR),
        ],
    )


def test_min_idle_one_keeps_one_idle_server_while_the_pool_is_busy(world):
    _burst_tail(world, 1)
    payload = world.json("reconcile", "--apply")
    # The most recently busy idle server stays warm; the other goes.
    assert world.deleted() == ["102"]
    kept = _decisions(payload)["burst-1"]
    assert (kept["verdict"]["action"], kept["verdict"]["rule"]) == ("keep", "min-idle"), kept
    assert "min_idle_servers" in kept["verdict"]["reason"], kept
    assert kept["verdict"]["due_at"] is not None, kept


def test_without_min_idle_every_idle_server_past_its_timeout_goes(world):
    _burst_tail(world, None)
    world.cli("reconcile", "--apply")
    assert sorted(world.deleted()) == ["101", "102"]


def test_none_is_kept_once_the_pool_has_been_idle_for_its_idle_timeout(world):
    now = _now()
    world.make(
        _warm_pool(1),
        {"fleet-burst-1": IDLE, "fleet-burst-2": IDLE},
        [
            server("101", "burst-1", created=paid_hour_ending(now), busy_at=now - 2 * HOUR - MINUTE),
            server("102", "burst-2", created=paid_hour_ending(now), busy_at=now - 3 * HOUR),
        ],
    )
    world.cli("reconcile", "--apply")
    assert sorted(world.deleted()) == ["101", "102"]


def test_an_idle_server_inside_its_own_timeout_is_the_warm_one(world):
    """It is already kept by its own clock, so it counts toward the minimum,
    and an older idle server is not kept beside it."""
    now = _now()
    world.make(
        _warm_pool(1),
        {"fleet-burst-1": IDLE, "fleet-burst-2": IDLE},
        [
            server("101", "burst-1", created=paid_hour_ending(now), busy_at=now - 3 * HOUR),
            server("102", "burst-2", created=paid_hour_ending(now), busy_at=now - 30 * MINUTE),
        ],
    )
    world.cli("reconcile", "--apply")
    assert world.deleted() == ["101"]


def test_an_unreachable_server_is_never_kept_as_a_warm_one(world):
    """Only a server with a complete reading showing nothing live counts as
    idle; the unreachable rule deletes as before."""
    now = _now()
    world.make(
        _warm_pool(1),
        {"fleet-burst-1": {"unreachable": "ssh: timed out"}, "fleet-burst-2": BUSY},
        [
            server("101", "burst-1", created=now - 5 * HOUR, busy_at=now - 3 * HOUR, seen_at=now - 2 * HOUR),
            server("102", "burst-2", created=now - 5 * HOUR, busy_at=now - 3 * HOUR),
        ],
    )
    payload = world.json("reconcile")
    assert _decisions(payload)["burst-1"]["verdict"]["rule"] == "unreachable"


def test_min_idle_above_max_servers_is_refused(world):
    world.make(pool(max_servers=2) + "min_idle_servers = 3\n", {}, [])
    result = world.cli("status")
    assert result.exit_code == 2, result.output
    assert "min_idle_servers" in result.output and "max_servers" in result.output, result.output
    assert "unknown key" not in result.output, result.output


def test_min_idle_must_be_a_whole_number(world):
    world.make(pool() + "min_idle_servers = -1\n", {}, [])
    result = world.cli("status")
    assert result.exit_code == 2, result.output
    assert "min_idle_servers" in result.output and "unknown key" not in result.output, result.output
